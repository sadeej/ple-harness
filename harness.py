# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Pi coding agent harness (`@earendil-works/pi-coding-agent`).

Runs one headless Pi session per task. Pi runs in the serve container while the
task's files live in the task container. `task-tools.ts` replaces Pi's built-in
`read`, `write`, `edit`, and `bash` tools with versions that operate on the task
container through `taskbridge.Relay`, and the task's MCP servers are proxied
through the same relay. Pi's agent loop handles model calls, tool execution,
retries, and conversation compaction, returning its last response as the final
message.

The model is configured from the environment variables set by the evaluator in
`models.json` for each task. Claude and Gemini models use their native APIs
under Pi's built-in provider names (`anthropic` and `google`) so Pi's catalog
supplies their limits, thinking support, and image input capabilities. Any other
model uses the OpenAI-compatible `MODEL_BASE_URL` and `MODEL_API_KEY` under a
custom `model` provider with `UNKNOWN_MODEL` limits.
"""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import shutil
import subprocess
import tempfile
from typing import Any

import taskbridge

HERE = pathlib.Path(__file__).resolve().parent
# npm ci, from package-lock.json
PI = shutil.which("pi") or str(HERE / "node_modules" / ".bin" / "pi")
# pi's --thinking level: off, minimal, low, medium, high, xhigh or max
THINKING = "max"
# stop pi this long before the deadline (less on short tasks) so its answer
# arrives
STOP_BEFORE_SEC = 90
# Recovery: if the agent stops before it has finished (no final answer, or a
# model error), start it again while this much time is left, up to this many
# runs per task. The task's files carry the state from run to run.
MAX_RUNS = 6
RESUME_MIN_LEFT_SEC = 20 * 60
MAX_FAILS = 10  # runs where every model call failed (quota, overload)
FAIL_WAIT_MAX_SEC = 300
# After a clean finish with this much time left, run one checking pass that
# compares every deliverable with every requirement of the instruction.
# Set HARNESS_VERIFY=0 in the environment to turn it off (cost tests).
VERIFY_MIN_LEFT_SEC = 45 * 60
VERIFY_PASS = os.environ.get("HARNESS_VERIFY", "1") != "0"
CATALOG_TIMEOUT_SEC = 30
# Request features the Google Cloud route for Claude refuses. pi leaves them
# out, and the Anthropic API works without them too.
COMPAT = {
    "supportsStrictTools": False,
    "supportsMidConvoEffort": False,
    "supportsMidConvoSystemMessages": False,
    "supportsMidConvoToolChanges": False,
}
# A model pi's catalog does not know gets these limits; tune them for yours.
UNKNOWN_MODEL = {"input": ["text"], "contextWindow": 128000, "maxTokens": 16384}
NOTE = (
    "You are working on an engineering task. Your tools act on the task's Linux"
    " container, whose working directory is {workdir}; it has no internet"
    " access. Read the whole instruction and the files it points to, then list"
    " every deliverable (file name, location, format) and every numbered or"
    " stated rule, limit and check in it. Write a first complete version of"
    " every deliverable early, at the exact path and format asked, so that"
    " something valid always exists; then improve it. If the instruction states"
    " rules or numeric limits, write a small script that tests your deliverable"
    " against each of them and run it before you finish. Never stop with a"
    " deliverable missing, and never ask the user a question: decide and note"
    " your assumption in the deliverable. If the task ships a checker or"
    " verification script, treat it as read-only: never edit, replace or"
    " weaken it; copy it elsewhere if you need a variant. If the instruction"
    " says that failing a gate (a clash, a schema or connectivity rule, a"
    " hard limit) gives zero, passing every gate matters more than any"
    " optimisation: when a gate still fails, simplify the design until it"
    " passes instead of finishing. Before you finish, run the original"
    " checker unchanged and report its real output. Never claim a check"
    " passed unless you saw it pass. When you are done, reply with a short"
    " summary of what you delivered, where, and which checks you ran."
)
RESUME_NOTE = (
    "\n\n[Harness note] An earlier working session on this task ended before"
    " it finished. Its files are in {workdir}; the listing is below. Look at"
    " them first and do not redo finished work. Make sure every deliverable the"
    " instruction asks for exists at the exact path and format, finish what is"
    " missing, test the result against every stated rule, and then reply with"
    " a short summary.\n\nCurrent files:\n{listing}"
)
VERIFY_NOTE = (
    "\n\n[Harness note] Your work on this task is finished and its files are"
    " in {workdir}. Do a final check: re-read the instruction above, list each"
    " requirement (deliverable names, paths, formats, numbers, rules, units),"
    " and verify each one against the actual files by opening or running them."
    " Run any checker the task ships exactly as provided (restore it from its"
    " original content if you changed it) and make every pass/fail gate pass."
    " Fix any gap or error you find. If everything is correct, change nothing."
    " Then reply with a short summary.\n\nCurrent files:\n{listing}"
)


def provider() -> tuple[str, dict[str, Any]]:
  """Returns the Pi provider name and its `models.json` entry.

  Returns:
    A tuple of `(provider_name, provider_config)`.
  """
  if os.environ.get("ANTHROPIC_BASE_URL"):
    return "anthropic", {
        "baseUrl": os.environ["ANTHROPIC_BASE_URL"],
        "api": "anthropic-messages",
        "apiKey": "$ANTHROPIC_API_KEY",
        "compat": COMPAT,
    }
  if os.environ.get("GOOGLE_GEMINI_BASE_URL"):
    return "google", {
        "baseUrl": os.environ["GOOGLE_GEMINI_BASE_URL"] + "/v1beta",
        "api": "google-generative-ai",
        "apiKey": "$GEMINI_API_KEY",
    }
  return "model", {
      "baseUrl": os.environ["MODEL_BASE_URL"],
      "api": "openai-completions",
      "apiKey": "$MODEL_API_KEY",
  }


def in_catalog(name: str, model: str, env: dict[str, str]) -> bool:
  """Checks whether Pi's built-in model catalog recognizes `model`.

  If the probe hangs beyond `CATALOG_TIMEOUT_SEC` or fails, returns `False` so
  the model is configured explicitly with `UNKNOWN_MODEL` limits.

  Args:
    name: Provider name (`anthropic`, `google`, or `model`).
    model: Model identifier string.
    env: Subprocess environment variables for the Pi CLI probe.

  Returns:
    `True` if `(name, model)` appears in `pi --list-models`, else `False`.
  """
  try:
    out = subprocess.run(
        [PI, "--offline", "--list-models", model],
        env=env,
        capture_output=True,
        text=True,
        timeout=CATALOG_TIMEOUT_SEC,
        check=False,
    ).stdout
  except (subprocess.TimeoutExpired, OSError):
    return False
  return any(line.split()[:2] == [name, model] for line in out.splitlines())


def configure(
    agent_dir: pathlib.Path,
    relay: taskbridge.Relay,
    session: taskbridge.Session,
    env: dict[str, str],
) -> tuple[str, str]:
  """Writes Pi's model, settings, and MCP configuration files for a task.

  Args:
    agent_dir: Directory where Pi reads its configuration files.
    relay: Local HTTP relay for the task container and its MCP servers.
    session: Active task session.
    env: Environment dictionary passed to Pi subprocesses.

  Returns:
    A tuple of `(provider_name, model_name)`.
  """
  model = os.environ["MODEL_NAME"]
  name, config = provider()
  models = agent_dir / "models.json"
  # `pi --list-models` reads the provider here
  models.write_text(json.dumps({"providers": {name: config}}))
  if not in_catalog(name, model, env):
    limits = dict(UNKNOWN_MODEL)
    if model.startswith("gemini-4"):
      # Gemini 4 models: 1,048,576-token window, 65,536 max output (pi.dev
      # catalog). The 128k default made pi compact the context and exit early.
      limits.update(contextWindow=1048576, maxTokens=65536)
    config["models"] = [{"id": model, "name": model, **limits}]
    models.write_text(json.dumps({"providers": {name: config}}))
  settings = {
      "defaultProjectTrust": "never",
      "quietStartup": True,
      "cacheWarming": "off",
      "retry": {"maxRetries": 6, "maxAgentDelayMs": 60000},
  }
  (agent_dir / "settings.json").write_text(json.dumps(settings))
  servers = {
      s["name"]: {"url": relay.mcp_url(s["name"]), "timeout": 300}
      for s in session.mcp_servers
  }
  (agent_dir / "mcp.json").write_text(json.dumps({"mcpServers": servers}))
  return name, model


class Run:
  """Tracks JSON stream events from a single Pi subprocess run."""

  def __init__(self, session: taskbridge.Session, model: str):
    self.session, self.model, self.replies = session, model, 0
    self.errors = 0  # replies that ended with a model error
    self.last_stop = ""  # stop reason of the newest assistant message
    self.last_text = False  # whether that message held text
    self.tokens_in = self.tokens_out = 0

  async def on_event(self, event: dict[str, Any]) -> None:
    """Processes a parsed JSON event from Pi, updating final message and usage.

    Args:
      event: Decoded JSON event dictionary from Pi's stdout stream.
    """
    kind, message = event.get("type"), event.get("message") or {}
    if kind == "message_end" and message.get("role") == "assistant":
      self.replies += 1
      text = "\n".join(
          b.get("text", "")
          for b in message.get("content") or []
          if b.get("type") == "text"
      )
      self.last_stop = str(message.get("stopReason") or "")
      self.last_text = bool(text.strip())
      if text.strip():
        self.session.final_message = text.strip()
      if message.get("stopReason") == "error":
        self.errors += 1
        await self.session.log(
            f"pi: model error: {message.get('errorMessage')}"
        )
      # input_tokens counts cached prompt tokens too
      u = message.get("usage") or {}
      self.tokens_in += u.get("input", 0) + u.get("cacheRead", 0)
      self.tokens_out += u.get("output", 0)
      await self.session.usage(
          self.model,
          input_tokens=u.get("input", 0)
          + u.get("cacheRead", 0)
          + u.get("cacheWrite", 0),
          output_tokens=u.get("output", 0),
          cache_read_tokens=u.get("cacheRead", 0),
      )
    elif kind == "tool_execution_start":
      await self.session.log(
          f"pi: {event.get('toolName')} {json.dumps(event.get('args'))[:300]}"
      )
    elif kind in ("auto_retry_start", "compaction_start"):
      await self.session.log(f"pi: {kind} {json.dumps(event)[:300]}")

  @property
  def good(self) -> int:
    """Number of replies that were real answers, not model errors."""
    return self.replies - self.errors

  @property
  def finished(self) -> bool:
    """True if the newest assistant message was a normal, final text answer."""
    return self.last_stop == "stop" and self.last_text

  async def on_line(self, line: bytes) -> None:
    """Parses a raw stdout line from Pi as JSON and forwards it to `on_event`.

    Args:
      line: Raw line bytes emitted by Pi.
    """
    try:
      event = json.loads(line)
    except ValueError:
      return
    if isinstance(event, dict):
      await self.on_event(event)


async def listing(session: taskbridge.Session) -> str:
  """Returns a short listing of the task's working directory for a restart."""
  try:
    out = await session.exec(
        "find . -maxdepth 3 -type f -not -path './.git/*' -printf '%p %s\\n'"
        " 2>/dev/null | head -120",
        timeout_sec=30,
    )
    return str(out.get("output") or "(empty)")[:6000]
  except Exception as exc:  # pylint: disable=broad-except
    return f"(could not list files: {type(exc).__name__})"


async def solve(session: taskbridge.Session) -> str:
  """Runs Pi on a single task, restarting it if it stops early.

  Creates an isolated temporary agent home, configures tools and MCP servers to
  communicate through `taskbridge.Relay`, and feeds the task instruction on
  standard input. If Pi ends without a final answer while time remains, it is
  started again with a note and a listing of the files so far. After a clean
  finish with plenty of time left, one checking pass compares the deliverables
  with the instruction.

  Args:
    session: Active task session.

  Returns:
    The final message produced by Pi.

  Raises:
    RuntimeError: If Pi exits before the model produces any assistant reply.
  """
  best_final = ""
  total_in = total_out = replies = 0
  good_runs = fails = 0
  verified = False
  last_done = None
  with tempfile.TemporaryDirectory(
      prefix="pi-",
      dir=os.environ.get("HOME") or None,
      ignore_cleanup_errors=True,
  ) as scratch:
    agent_dir, work = (
        pathlib.Path(scratch) / "agent",
        pathlib.Path(scratch) / "work",
    )
    agent_dir.mkdir()
    work.mkdir()
    async with taskbridge.Relay(session) as relay:
      env = relay.env()
      env.update(
          PI_CODING_AGENT_DIR=str(agent_dir),
          PI_OFFLINE="1",
          PI_SKIP_VERSION_CHECK="1",
          PI_TELEMETRY="0",
          NODE_NO_WARNINGS="1",
          TASK_WORKDIR=session.workdir,
      )
      name, model = await asyncio.to_thread(
          configure, agent_dir, relay, session, env
      )
      argv = [
          PI,
          "--print",
          "--mode",
          "json",
          "--no-session",
          "-nc",
          "-ns",
          "-np",
          "-na",
          "-e",
          str(HERE / "task-tools.ts"),
          "--provider",
          name,
          "--model",
          model,
          "--thinking",
          THINKING,
          "--append-system-prompt",
          NOTE.format(workdir=session.workdir),
      ]
      prompt = session.instruction
      for n in range(1, MAX_RUNS + MAX_FAILS + 2):
        session.final_message = ""
        run = Run(session, model)
        done = await taskbridge.run_process(
            argv,
            session,
            env=env,
            cwd=str(work),
            on_line=run.on_line,
            stdin=prompt.encode(),
            stop_before_sec=STOP_BEFORE_SEC,
            log_prefix="pi: ",
        )
        last_done = done
        total_in += run.tokens_in
        total_out += run.tokens_out
        replies += run.good
        if session.final_message:
          best_final = session.final_message
        left = session.time_left()
        await session.log(
            f"harness: run {n} ended: code={done.code} stopped={done.stopped}"
            f" finished={run.finished} replies={run.good} errors={run.errors}"
            f" tokens_in={run.tokens_in} tokens_out={run.tokens_out}"
            f" time_left={'none' if left is None else int(left)}"
        )
        if done.stopped or session.cancelled.is_set():
          break
        if run.good == 0:
          # every model call failed (quota, overload): wait, then try again
          fails += 1
          if fails > MAX_FAILS or (
              left is not None and left < RESUME_MIN_LEFT_SEC
          ):
            break
          wait = min(30 * 2 ** (fails - 1), FAIL_WAIT_MAX_SEC)
          if left is not None:
            wait = min(wait, max(0, left - RESUME_MIN_LEFT_SEC))
          await session.log(
              f"harness: no model answer ({fails}/{MAX_FAILS}); waiting"
              f" {int(wait)}s"
          )
          await asyncio.sleep(wait)
          if not good_runs:
            prompt = session.instruction  # nothing was done yet: start over
            continue
          note = RESUME_NOTE
        else:
          good_runs += 1
          if run.finished:
            # a clean answer: one checking pass if there is plenty of time left
            if (
                verified
                or not VERIFY_PASS
                or left is None
                or left < VERIFY_MIN_LEFT_SEC
            ):
              break
            verified = True
            note = VERIFY_NOTE
          else:
            if good_runs > MAX_RUNS or (
                left is not None and left < RESUME_MIN_LEFT_SEC
            ):
              break
            note = RESUME_NOTE
            if run.last_stop == "error":
              # ended on a model error (overload, quota): do not restart at once
              pause = min(60, max(0, (left or 0) - RESUME_MIN_LEFT_SEC))
              await session.log(f"harness: ended on model error; wait {int(pause)}s")
              await asyncio.sleep(pause)
        prompt = session.instruction + note.format(
            workdir=session.workdir, listing=await listing(session)
        )
  await session.log(
      f"harness: total tokens_in={total_in} tokens_out={total_out}"
      f" replies={replies}"
  )
  if not replies:
    raise RuntimeError(
        f"pi exited with {last_done.code if last_done else '?'} before the"
        " model answered:"
        f" {last_done.stderr[-2000:] if last_done else ''}"
    )
  return best_final or session.final_message or (
      "(pi stopped without a final message)"
  )
