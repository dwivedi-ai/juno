"""Single-flight Codex app-server client. A private stdio transport per conversation."""

import asyncio
import contextlib
import json
import os
import signal
from pathlib import Path

from ..config import binary
from . import Emit

TOOLS = {
    "commandExecution": "Command",
    "fileChange": "Edit",
    "mcpToolCall": "Tool",
    "webSearch": "WebSearch",
    "dynamicToolCall": "Tool",
}


class Codex:
    def __init__(self, provider_dir: Path, model: str, system: str, workspace: Path | None, effort: str):
        self.effort = effort
        self.cwd = workspace or provider_dir
        self.model = model
        self.system = system
        self.sandbox = (
            "workspace-write" if workspace and os.getenv("JUNO_CODEX_WRITE") == "1" else "read-only"
        )
        self.proc = None
        self.thread = None
        self.seq = 0
        self.history = []

    async def _write(self, message):
        self.proc.stdin.write((json.dumps(message) + "\n").encode())
        await self.proc.stdin.drain()

    async def _read(self):
        while line := await self.proc.stdout.readline():
            message = json.loads(line)
            if "id" in message and "method" in message:
                # Headless voice never grants extra permissions or fabricates interactive input.
                await self._write(
                    {
                        "id": message["id"],
                        "error": {"code": -32601, "message": "Interactive approvals unavailable."},
                    }
                )
                continue
            return message
        raise RuntimeError("Codex disconnected. Check 'codex login status' and the installed CLI version.")

    async def _call(self, method, params):
        self.seq += 1
        await self._write(dict(id=self.seq, method=method, params=params))
        while True:
            message = await self._read()
            if message.get("id") == self.seq:
                if "error" in message:
                    raise RuntimeError(message["error"]["message"])
                return message["result"]

    async def warm(self):
        if self.proc and self.proc.returncode is None and self.thread:
            return
        await self.close()
        try:
            async with asyncio.timeout(25):
                self.proc = await asyncio.create_subprocess_exec(
                    binary("codex"),
                    "app-server",
                    "--listen",
                    "stdio://",
                    cwd=self.cwd,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                    start_new_session=True,
                    limit=8 * 1024 * 1024,
                    env={
                        k: v
                        for k, v in os.environ.items()
                        if k not in {"OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_THREAD_ID"}
                    },
                )
                await self._call(
                    "initialize", {"clientInfo": {"name": "juno_voice", "title": "Juno", "version": "0.1.0"}}
                )
                await self._write({"method": "initialized"})
                result = await self._call(
                    "thread/start",
                    dict(
                        ephemeral=True,
                        sandbox=self.sandbox,
                        approvalPolicy="never",
                        cwd=str(self.cwd),
                        developerInstructions=self.system,
                        model=self.model or None,
                    ),
                )
                self.thread = result["thread"]["id"]
                self.resolved_model = result.get("model") or self.model
                self.recover = bool(self.history)
        except BaseException:
            await self.close()
            raise

    async def respond(self, prompt: str, emit: Emit):
        await self.warm()
        question = prompt
        if self.recover:
            question = (
                "Previous completed turns (context only):\n"
                + json.dumps(self.history)[-24000:]
                + "\nCurrent question:\n"
                + prompt
            )
        try:
            result = await self._call(
                "turn/start",
                {
                    "threadId": self.thread,
                    "effort": self.effort,
                    "input": [{"type": "text", "text": question, "text_elements": []}],
                },
            )
            turn_id = result["turn"]["id"]
            output = []
            seen = set()
            failure = ""
            while True:
                message = await self._read()
                method, p = message.get("method"), message.get("params", {})
                if p.get("threadId") != self.thread or p.get("turnId", turn_id) != turn_id:
                    continue
                item = p.get("item", {})
                kind = item.get("type")
                if method == "item/agentMessage/delta":
                    seen.add(p["itemId"])
                    emit("text", p["delta"])
                    output.append(p["delta"])
                elif method == "item/completed" and kind == "agentMessage":
                    if item.get("id") not in seen and item.get("text"):
                        emit("text", item["text"])
                        output.append(item["text"])
                    emit("boundary", "")
                    output.append("\n")
                elif method == "item/started" and kind in TOOLS:
                    emit("tool", item.get("tool") or TOOLS[kind])
                elif method == "error":
                    failure = p.get("error", {}).get("message", "")
                elif method == "turn/completed" and p["turn"]["id"] == turn_id:
                    turn = p["turn"]
                    if turn["status"] != "completed":
                        raise RuntimeError(
                            (turn.get("error") or {}).get("message") or failure or "Codex turn failed."
                        )
                    self.history = [*self.history[-9:], [prompt, "".join(output)]]
                    self.recover = False
                    return
        except BaseException:
            # An unfinished turn must never leak into the next request.
            await self.close()
            raise

    async def close(self):
        proc, self.proc, self.thread = self.proc, None, None
        if proc and proc.returncode is None:
            proc.stdin.close()
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGTERM)
            try:
                await asyncio.wait_for(proc.wait(), 2)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                await proc.wait()


def model_choices() -> list[str]:
    """Use installed Codex suggestions offline. Custom identifiers remain available."""
    home = Path(os.getenv("CODEX_HOME", "~/.codex")).expanduser()
    try:
        cache = json.loads((home / "models_cache.json").read_bytes())
    except (OSError, ValueError):
        return []
    models = cache.get("models") if isinstance(cache, dict) else None
    if not isinstance(models, list):
        return []
    return [
        m["slug"]
        for m in models
        if isinstance(m, dict) and m.get("visibility") == "list" and isinstance(m.get("slug"), str)
    ]
