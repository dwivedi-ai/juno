"""Run Claude Code CLI processes and turn them into Messages API responses.

Only public CLI mechanisms are used to hold conversations:

* A new conversation is a fresh ``claude -p`` run; the CLI creates the session.
* A continued conversation is ``claude -p --resume <id> --fork-session``: the
  CLI loads its own session and writes the continuation to a new session id,
  so the same point can be branched any number of times.
* A client tool call pauses the CLI inside an MCP ``tools/call`` (see
  mcp_stub.py) until the client sends the ``tool_result``; the same process
  then continues the turn. Nothing is written into ~/.claude by the adapter.
* With CLAUDE_ADAPTER_WARM, the process the next turn of a conversation will
  need is started ahead of time and waits for its user turn on stdin (an unused
  one is stopped after CLAUDE_ADAPTER_WARM_TTL and leaves no session behind).
"""

import asyncio
import contextlib
import json
import os
import shutil
import signal
import sys
import tempfile
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import AsyncIterator

from . import mcp_stub
from .config import Settings, subprocess_env
from .errors import AdapterError, invalid
from .events import MessageAccumulator, StreamTranslator
from .session_index import SessionIndex, fingerprint
from .translate import CLIENT_MCP_SERVER, Plan

BASE_FLAGS = [
    "-p",
    "--output-format", "stream-json",
    "--verbose",
    "--include-partial-messages",
    "--input-format", "stream-json",
    "--setting-sources", "",       # ignore user/project settings, hooks, CLAUDE.md
    "--disable-slash-commands",
    "--strict-mcp-config",         # ignore the user's own MCP servers
]
# Plus "--tools": "" (no built-in tools: no file access, no shell) unless the
# request enables tools the operator allowed with CLAUDE_ADAPTER_ALLOWED_CLI_TOOLS.
AUDIT_TEXT_LIMIT = 2000
# How long to let the CLI finish writing its session after the reply is complete.
SETTLE_SECONDS = 30


def _warm_key(args: list[str], env: dict[str, str], cwd: Path) -> str:
    return json.dumps([args, sorted(env.items()), str(cwd)])


async def _run_capture(*args: str, env: dict[str, str], cwd: Path) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=env, cwd=cwd,
    )
    out, err = await proc.communicate()
    return proc.returncode, out.decode(errors="replace"), err.decode(errors="replace")


class UsageGuard:
    """Account-safety checks driven by the rate-limit reports the CLI itself emits.

    The adapter never retries and never works around a limit: once the CLI says
    the subscription is rate limited, or has moved onto paid extra usage, new
    requests are refused locally until the reported reset time.
    """

    def __init__(self, settings: Settings):
        self.settings = settings
        self.info: dict | None = None
        self.observed_at: float | None = None

    def observe(self, info: dict | None) -> None:
        if info:
            self.info, self.observed_at = info, time.time()

    def check(self) -> None:
        info = self.info or {}
        now = time.time()
        if info.get("status") == "rejected":
            resets = info.get("resetsAt")
            if (resets and resets > now) or (not resets and self.observed_at and now - self.observed_at < 60):
                err = AdapterError(429, f"Claude subscription usage limit reached ({info.get('rateLimitType', 'limit')}); "
                                        f"claude-adapter will not send more requests until it resets"
                                        + (f" at {time.strftime('%Y-%m-%d %H:%M', time.localtime(resets))}" if resets else ""))
                err.retry_after = int(resets - now) if resets else 60
                raise err
        if info.get("isUsingOverage") and not self.settings.allow_overage:
            raise AdapterError(429, "The CLI reports this account is now using paid extra usage (overage). claude-adapter "
                                    "stops here by default; set CLAUDE_ADAPTER_ALLOW_OVERAGE=1 to continue anyway.")

    def warnings(self) -> list[str]:
        info = self.info or {}
        out = []
        if info.get("status") == "allowed_warning":
            out.append("usage-limit-approaching")
        for window, data in (info.get("unifiedWindows") or {}).items():
            util = (data or {}).get("utilization")
            if isinstance(util, (int, float)) and util >= self.settings.usage_warning_threshold:
                out.append(f"usage-{window}-{round(util * 100)}pct")
        return out


class CliProcess:
    """One running ``claude -p`` process; may serve several responses (tool round trips)."""

    def __init__(self, plan: Plan, tmpdir: str):
        self.plan = plan
        self.tmpdir = tmpdir
        self.proc: asyncio.subprocess.Process | None = None
        self.session_id: str | None = None
        self.lines: asyncio.Queue = asyncio.Queue()
        self.stderr_tail: deque[str] = deque(maxlen=20)
        self.rate_limit: dict | None = None
        # Tool calls: tool_use_id -> future resolved with the client's MCP result.
        self._calls: dict[str, asyncio.Future] = {}
        self.awaiting: list[dict] = []     # tool_use blocks the client must answer
        self.expected_fp: str | None = None
        self.expire_handle: asyncio.TimerHandle | None = None
        self.launched_at: float | None = None  # loop time; warm processes are recycled past a maximum age
        self._tasks: list[asyncio.Task] = []
        self._server: asyncio.base_events.Server | None = None

    @property
    def socket_path(self) -> str:
        return os.path.join(self.tmpdir, "tools.sock")

    async def start(self, args: list[str], env: dict[str, str], cwd: Path, stdin_message: dict | None) -> None:
        await self.launch(args, env, cwd)
        await self.send(stdin_message)

    @property
    def alive(self) -> bool:
        return self.proc is not None and self.proc.returncode is None

    async def launch(self, args: list[str], env: dict[str, str], cwd: Path) -> None:
        if self.plan.client_tools:
            self._server = await asyncio.start_unix_server(self._serve_tool_call, path=self.socket_path)
        try:
            self.proc = await asyncio.create_subprocess_exec(
                *args,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=cwd,
                env=env,
                limit=64 * 1024 * 1024,  # base64 images arrive as single long lines
                start_new_session=True,  # own process group, so the MCP stub dies with it
            )
        except FileNotFoundError:
            raise AdapterError(500, f"Claude Code CLI not found at {args[0]!r}; install it or set CLAUDE_ADAPTER_CLAUDE_BIN")
        self._tasks = [asyncio.create_task(self._read_stdout()), asyncio.create_task(self._read_stderr())]

    async def send(self, stdin_message: dict | None) -> None:
        """Hand the CLI its user turn; until then a launched process just waits."""
        if stdin_message is not None:
            self.proc.stdin.write((json.dumps({"type": "user", "message": stdin_message}) + "\n").encode())
            await self.proc.stdin.drain()
        self.proc.stdin.close()

    async def _read_stdout(self) -> None:
        async for raw in self.proc.stdout:
            try:
                line = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if line.get("type") == "system" and line.get("subtype") == "init":
                self.session_id = line.get("session_id") or self.session_id
            elif line.get("type") == "rate_limit_event":
                self.rate_limit = line.get("rate_limit_info")
            await self.lines.put(line)
        await self.lines.put(None)

    async def _read_stderr(self) -> None:
        async for raw in self.proc.stderr:
            self.stderr_tail.append(raw.decode(errors="replace").rstrip())

    async def next_line(self) -> dict | None:
        return await self.lines.get()

    # -- client tools ---------------------------------------------------------
    def _future(self, tool_use_id: str) -> asyncio.Future:
        if tool_use_id not in self._calls:
            self._calls[tool_use_id] = asyncio.get_running_loop().create_future()
        return self._calls[tool_use_id]

    def _match(self, name: str, arguments: dict) -> str | None:
        for block in self.awaiting:
            if block["name"] == name and block.get("input") == arguments and block["id"] not in self._calls:
                return block["id"]
        return None

    async def _serve_tool_call(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            request = json.loads(await reader.readline())
            tool_use_id = request.get("tool_use_id") or self._match(request.get("name"), request.get("arguments") or {})
            if tool_use_id is None:
                result = {"content": [{"type": "text", "text": "claude-adapter: could not identify this tool call"}], "isError": True}
            else:
                result = await self._future(tool_use_id)
            writer.write((json.dumps(result) + "\n").encode())
            await writer.drain()
        except (ConnectionError, ValueError, asyncio.CancelledError):
            pass
        finally:
            writer.close()

    def deliver(self, results: dict[str, dict]) -> None:
        for tool_use_id, result in results.items():
            future = self._future(tool_use_id)
            if not future.done():
                future.set_result(result)
        self.awaiting = []

    # -- lifecycle ------------------------------------------------------------
    async def settle(self, translator: StreamTranslator, until: str) -> None:
        """Keep reading (without forwarding) until the CLI's result line or the model's message_stop."""
        try:
            async with asyncio.timeout(SETTLE_SECONDS):
                while not (translator.result or (until == "message_stop" and translator.source_message_stopped)):
                    line = await self.next_line()
                    if line is None:
                        return
                    translator.feed(line)
        except TimeoutError:
            pass

    async def close(self) -> None:
        if self.expire_handle:
            self.expire_handle.cancel()
        for future in self._calls.values():
            if not future.done():
                future.cancel()
        if self.proc is not None and self.proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(self.proc.pid, signal.SIGTERM)
            try:
                await asyncio.wait_for(self.proc.wait(), 3)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(self.proc.pid, signal.SIGKILL)
                await self.proc.wait()
        for task in self._tasks:
            task.cancel()
        if self._server is not None:
            self._server.close()
        shutil.rmtree(self.tmpdir, ignore_errors=True)


@dataclass
class Resolution:
    """How a request maps onto CLI sessions."""
    kind: str                           # "new" | "resume" | "live"
    session_id: str | None = None       # session to resume (kind == "resume")
    process: CliProcess | None = None   # waiting process (kind == "live")
    foreign: bool = False               # resuming a session the adapter did not produce
    warnings: list[str] = field(default_factory=list)


class Turn:
    """One HTTP response. ``first_event()`` starts it; iterate ``rest`` for the remainder."""

    def __init__(self, runner: "ClaudeRunner", plan: Plan, resolution: Resolution):
        self.runner, self.plan, self.resolution = runner, plan, resolution
        self.session_id: str | None = None
        self._gen = self._run()

    async def first_event(self) -> dict:
        try:
            return await anext(self._gen)
        except StopAsyncIteration:
            raise AdapterError(500, "Claude Code CLI produced no events")

    @property
    def rest(self) -> AsyncIterator[dict]:
        return self._gen

    async def close(self) -> None:
        await self._gen.aclose()

    async def _run(self) -> AsyncIterator[dict]:
        runner, plan, res = self.runner, self.plan, self.resolution
        runner.guard.check()
        async with runner.slots:
            if res.kind == "live":
                proc = res.process
                runner.unpark(proc)
                proc.deliver(plan.tool_results)
            else:
                proc = await runner.spawn(plan, res)
            parked = False
            try:
                # The CLI announces the session id before the model starts.
                translator = StreamTranslator(
                    proc.plan.stop_sequences, structured=proc.plan.json_schema is not None,
                    merge_tool_loop=bool(proc.plan.cli_tools),
                    on_tool=lambda record: runner.audit({**record, "session_id": proc.session_id}),
                )
                acc = MessageAccumulator()
                try:
                    async with asyncio.timeout(runner.settings.request_timeout):
                        while not translator.done:
                            line = await proc.next_line()
                            if line is None:
                                break
                            for event in translator.feed(line):
                                self.session_id = proc.session_id
                                acc.feed(event)
                                yield event
                except TimeoutError:
                    raise AdapterError(504, f"claude-adapter: response exceeded {runner.settings.request_timeout:.0f}s")
                finally:
                    runner.guard.observe(proc.rate_limit)

                if translator.error:
                    raise runner.explain_error(translator.error, proc, res)
                if not translator.done:
                    raise runner.explain_error(None, proc, res)

                conversation = plan.messages + [acc.message]
                stop = translator.stop_reason
                waiting = [b for b in acc.message["content"] if b.get("type") == "tool_use"]
                if stop == "tool_use" and waiting and proc.plan.client_tools:
                    proc.awaiting = waiting
                    proc.expected_fp = fingerprint(conversation)
                    runner.park(proc)
                    parked = True
                elif stop == "max_tokens":
                    # The CLI would now auto-continue; stop it. Its session keeps a short
                    # "Output token limit hit" note after this reply.
                    runner.index.record(conversation, proc.session_id, plan.model,
                                        note="previous reply ended at max_tokens; the CLI session also holds its own continuation note")
                elif stop == "stop_sequence":
                    await proc.settle(translator, until="message_stop")
                    runner.index.record(conversation, proc.session_id, plan.model,
                                        note="previous reply was cut by an emulated stop_sequence; the CLI session holds the uncut reply")
                else:
                    await proc.settle(translator, until="result")  # let the CLI finish writing its session
                    runner.index.record(conversation, proc.session_id, plan.model)
                    if translator.result and not translator.result.get("is_error"):
                        runner.prewarm(plan, Resolution("resume", session_id=proc.session_id))
            finally:
                if not parked:
                    await proc.close()


class ClaudeRunner:
    def __init__(self, settings: Settings, index: SessionIndex | None = None):
        self.settings = settings
        self.index = index or SessionIndex(settings.index_path)
        self.guard = UsageGuard(settings)
        self.slots = asyncio.Semaphore(settings.max_concurrency)
        self.cli_version = "unknown"
        self._live: dict[str, CliProcess] = {}   # tool_use_id -> process waiting for its result
        self._warm: dict[str, CliProcess] = {}   # launch key -> pre-started process waiting for its user turn
        self._warming: set[str] = set()           # launch keys being started right now

    async def startup(self) -> None:
        self.settings.work_dir.mkdir(parents=True, exist_ok=True)
        if self.settings.allowed_cli_tools:
            self.settings.tools_work_dir.mkdir(parents=True, exist_ok=True)
        code, out, _ = await _run_capture(self.settings.claude_bin, "--version", env=subprocess_env(), cwd=self.settings.work_dir)
        if code == 0 and out.split():
            self.cli_version = out.split()[0]

    async def shutdown(self) -> None:
        for proc in set(self._live.values()) | set(self._warm.values()):
            await proc.close()
        self._live.clear()
        self._warm.clear()

    @property
    def warm_processes(self) -> int:
        return len(self._warm)

    def audit(self, record: dict) -> None:
        """Append one CLI tool call or result to the audit log (and the server log)."""
        record = {"time": time.strftime("%Y-%m-%dT%H:%M:%S%z"), **record}
        if isinstance(record.get("content"), str) and len(record["content"]) > AUDIT_TEXT_LIMIT:
            record["content"] = record["content"][:AUDIT_TEXT_LIMIT] + f"... [{len(record['content'])} chars]"
        line = json.dumps(record, ensure_ascii=False)
        print(f"claude-adapter tool: {line[:300]}", file=sys.stderr, flush=True)
        try:
            with open(self.settings.audit_path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError as exc:
            print(f"claude-adapter: could not write tool audit log: {exc}", file=sys.stderr)

    async def auth_status(self) -> dict:
        try:
            _, out, _ = await _run_capture(self.settings.claude_bin, "auth", "status", "--json", env=subprocess_env(), cwd=self.settings.work_dir)
            return json.loads(out)
        except (OSError, json.JSONDecodeError):
            return {"loggedIn": False}

    @property
    def waiting_tool_calls(self) -> int:
        return len(set(self._live.values()))

    # -- resolving a request onto a session --------------------------------------
    def resolve(self, plan: Plan, explicit_session: str | None = None) -> Resolution:
        own_sessions = {e.session_id for e in self.index.entries()}
        if explicit_session:
            if len(plan.messages) != 1 or plan.tool_results:
                raise invalid("with x-claude-adapter-session, send only the new user turn in messages "
                              "(the session already holds the earlier turns)")
            foreign = explicit_session not in own_sessions
            warnings = ["foreign-session-system-prompt-replaced"] if foreign and plan.system is not None else []
            return Resolution("resume", session_id=explicit_session, foreign=foreign, warnings=warnings)

        if plan.tool_results:
            ids = set(plan.tool_results)
            procs = {self._live.get(i) for i in ids}
            proc = next(iter(procs)) if len(procs) == 1 else None
            if proc is None:
                raise AdapterError(409, "No tool call is waiting for tool_use_id(s) "
                                        f"{', '.join(sorted(ids))}. Tool results must reach this claude-adapter within "
                                        f"{self.settings.tool_result_timeout:.0f}s of the tool_use response.")
            expected = {b["id"] for b in proc.awaiting}
            if ids != expected:
                raise invalid(f"tool_result blocks must answer exactly the pending tool calls: {', '.join(sorted(expected))}")
            if fingerprint(plan.history) != proc.expected_fp:
                raise AdapterError(409, "The earlier turns differ from the conversation the waiting tool call belongs to.")
            warnings = [] if plan.signature() == proc.plan.signature() else ["params-changed-during-tool-call-ignored"]
            return Resolution("live", process=proc, warnings=warnings)

        if len(plan.messages) == 1:
            return Resolution("new")

        entry = self.index.lookup(plan.history)
        if entry is None:
            raise invalid(
                "The earlier turns in `messages` were not produced by this claude-adapter, so no Claude Code session "
                "holds them. Continue a conversation the adapter produced (send its reply back unchanged), or continue "
                "any Claude Code session with the `x-claude-adapter-session: <session id>` header and only the new turn."
            )
        warnings = ["previous-turn-diverged"] if entry.note else []
        return Resolution("resume", session_id=entry.session_id, warnings=warnings)

    def turn(self, plan: Plan, resolution: Resolution) -> Turn:
        return Turn(self, plan, resolution)

    # -- processes ------------------------------------------------------------
    @staticmethod
    def _tmpdir() -> str:
        tmpdir = tempfile.mkdtemp(prefix="claude-adapter-")
        if len(tmpdir) > 90:  # AF_UNIX socket paths are limited to ~104 bytes
            os.rmdir(tmpdir)
            tmpdir = tempfile.mkdtemp(prefix="claude-adapter-", dir="/tmp")
        return tmpdir

    async def spawn(self, plan: Plan, res: Resolution) -> CliProcess:
        proc = CliProcess(plan, self._tmpdir())
        args, env, cwd = self._launch_spec(plan, res, proc)
        if self.settings.warm and not plan.client_tools:
            warm = self._warm.pop(_warm_key(args, env, cwd), None)
            if warm is not None:
                if warm.expire_handle:
                    warm.expire_handle.cancel()
                    warm.expire_handle = None
                if warm.alive:
                    shutil.rmtree(proc.tmpdir, ignore_errors=True)
                    warm.plan = plan
                    await warm.send(plan.new_turn)
                    return warm
                await warm.close()
        await proc.launch(args, env, cwd)
        await proc.send(plan.new_turn)
        return proc

    def prewarm(self, plan: Plan, res: Resolution) -> None:
        """Start, in the background, the process a likely next request will need."""
        if self.settings.warm and self.settings.max_warm > 0 and not plan.client_tools:
            asyncio.get_running_loop().create_task(self.warm(plan, res))

    async def warm(self, plan: Plan, res: Resolution) -> str:
        """Make sure the process `plan` would run on is pre-started: "started" a new one, "refreshed"
        the waiting one's expiry, "starting" (another call is starting it), or "disabled" /
        "unsupported" / "failed" when there is none."""
        if not self.settings.warm or self.settings.max_warm <= 0:
            return "disabled"
        if plan.client_tools or res.kind == "live":
            return "unsupported"
        proc = CliProcess(plan, self._tmpdir())
        args, env, cwd = self._launch_spec(plan, res, proc)
        key = _warm_key(args, env, cwd)
        if key in self._warming:
            shutil.rmtree(proc.tmpdir, ignore_errors=True)
            return "starting"
        self._warming.add(key)
        try:
            return await self._warm_key_locked(key, proc, args, env, cwd)
        finally:
            self._warming.discard(key)

    async def _warm_key_locked(self, key: str, proc: CliProcess, args: list[str], env: dict[str, str], cwd: Path) -> str:
        loop = asyncio.get_running_loop()
        existing = self._warm.get(key)
        if existing is not None:
            fresh = existing.launched_at is not None and loop.time() - existing.launched_at < self.settings.warm_max_age
            if existing.alive and fresh:
                shutil.rmtree(proc.tmpdir, ignore_errors=True)
                self._schedule_expiry(key, existing)
                return "refreshed"
            del self._warm[key]  # dead, or kept so long it is due a fresh start
            if existing.expire_handle:
                existing.expire_handle.cancel()
            await existing.close()
        while len(self._warm) >= self.settings.max_warm:
            oldest = self._warm.pop(next(iter(self._warm)))
            if oldest.expire_handle:
                oldest.expire_handle.cancel()
            await oldest.close()
        try:
            await proc.launch(args, env, cwd)
        except AdapterError:
            await proc.close()
            return "failed"
        proc.launched_at = loop.time()
        self._warm[key] = proc
        self._schedule_expiry(key, proc)
        return "started"

    def _schedule_expiry(self, key: str, proc: CliProcess) -> None:
        if proc.expire_handle:
            proc.expire_handle.cancel()
        loop = asyncio.get_running_loop()
        proc.expire_handle = loop.call_later(self.settings.warm_ttl, lambda: loop.create_task(self._expire_warm(key, proc)))

    async def _expire_warm(self, key: str, proc: CliProcess) -> None:
        if self._warm.get(key) is proc:
            del self._warm[key]
        proc.expire_handle = None
        await proc.close()

    def _launch_spec(self, plan: Plan, res: Resolution, proc: CliProcess) -> tuple[list[str], dict[str, str], Path]:
        tmpdir = proc.tmpdir
        args = [self.settings.claude_bin, *BASE_FLAGS, *plan.cli_flags]
        if plan.cli_tools:
            args += ["--tools", ",".join(plan.cli_tools), "--allowedTools", ",".join(plan.cli_tools)]
        else:
            args += ["--tools", ""]
        # System prompt: the request's own, re-applied on every resume (API semantics),
        # except when resuming someone else's session without a `system`, which keeps its original.
        if not (res.foreign and plan.system is None):
            args += ["--system-prompt", plan.system or "", "--system-prompt-snapshot", "off"]
        if plan.client_tools:
            tools_path = Path(tmpdir) / "tools.json"
            tools_path.write_text(json.dumps(plan.client_tools), encoding="utf-8")
            mcp_config = {"mcpServers": {CLIENT_MCP_SERVER: {
                "type": "stdio", "command": sys.executable, "args": [mcp_stub.__file__, str(tools_path), proc.socket_path],
            }}}
            args += ["--mcp-config", json.dumps(mcp_config), "--allowedTools", f"mcp__{CLIENT_MCP_SERVER}"]
        if plan.json_schema is not None:
            args += ["--json-schema", json.dumps(plan.json_schema)]
        if res.kind == "resume":
            args += ["--resume", res.session_id, "--fork-session"]
        # A session must be resumed from the directory it was created in, so this depends only on the plan.
        cwd = self.settings.tools_work_dir if plan.cli_tools else self.settings.work_dir
        return args, subprocess_env(plan.env), cwd

    def park(self, proc: CliProcess) -> None:
        """Keep a process alive while the client runs its tools."""
        waiting = sorted({id(p): p for p in self._live.values()}.values(), key=lambda p: p.expire_handle.when() if p.expire_handle else 0)
        while len(waiting) >= self.settings.max_waiting_tool_calls:
            oldest = waiting.pop(0)
            self.unpark(oldest)
            asyncio.get_running_loop().create_task(oldest.close())
        for block in proc.awaiting:
            self._live[block["id"]] = proc
        loop = asyncio.get_running_loop()
        proc.expire_handle = loop.call_later(self.settings.tool_result_timeout, lambda: loop.create_task(self._expire(proc)))

    def unpark(self, proc: CliProcess) -> None:
        if proc.expire_handle:
            proc.expire_handle.cancel()
            proc.expire_handle = None
        for key in [k for k, p in self._live.items() if p is proc]:
            del self._live[key]

    async def _expire(self, proc: CliProcess) -> None:
        self.unpark(proc)
        await proc.close()

    def explain_error(self, error: AdapterError | None, proc: CliProcess, res: Resolution) -> AdapterError:
        detail = " | ".join(line for line in proc.stderr_tail if line)
        if res.kind == "resume" and "no conversation found" in detail.lower():
            self.index.forget_session(res.session_id)
            return AdapterError(404, f"Claude Code session {res.session_id} was not found (it may have been cleaned up by the CLI's retention period).")
        return error or AdapterError(500, f"Claude Code CLI exited before completing a response: {detail or 'no output'}")
