"""Embed the local claude-adapter runner. No second web server or shared audit-log polling."""

import os
from pathlib import Path

from ..config import binary
from . import Emit
from ._claude.config import Settings
from ._claude.runner import ClaudeRunner, Resolution
from ._claude.translate import build_plan


class Runner(ClaudeRunner):
    listener: Emit | None = None

    def audit(self, record):
        if self.listener and record.get("event") == "tool_use":
            self.listener("tool", str(record.get("name", "Tool")))
        super().audit(record)

    def prewarm(self, plan, res):
        # The orchestrator owns background tasks so shutdown can await them.
        pass


class Claude:
    def __init__(self, provider_dir: Path, model: str, system: str, workspace: Path | None, effort: str):
        self.effort = effort
        self.model, self.system = model, system
        self.session = None
        allowed = frozenset(s.strip() for s in os.getenv("JUNO_TOOLS", "").split(",") if s.strip())
        cfg = Settings(
            claude_bin=binary("claude"),
            data_dir=provider_dir,
            allowed_cli_tools=allowed,
            cli_tools_dir=workspace,
            warm=True,
            max_warm=1,
            max_concurrency=1,
        )
        self.runner = Runner(cfg)
        cfg.work_dir.mkdir(parents=True, exist_ok=True)
        if allowed:
            cfg.tools_work_dir.mkdir(parents=True, exist_ok=True)

    def _request(self, text):
        tools = self.runner.settings.allowed_cli_tools
        plan = build_plan(
            dict(
                model=self.model,
                max_tokens=4000,
                system=self.system,
                stream=True,
                messages=[dict(role="user", content=text)],
                output_config={"effort": self.effort},
            ),
            cli_tools_header=",".join(sorted(tools)),
            allowed_cli_tools=tools,
        )
        return plan, Resolution("resume", session_id=self.session) if self.session else Resolution("new")

    async def warm(self):
        self.runner.guard.check()
        await self.runner.warm(*self._request("..."))

    async def respond(self, prompt: str, emit: Emit):
        turn = self.runner.turn(*self._request(prompt))
        self.runner.listener = emit
        text_block = False
        try:
            async for event in turn.rest:
                delta = event.get("delta", {})
                if delta.get("type") == "text_delta":
                    emit("text", delta["text"])
                    text_block = True
                elif event["type"] == "content_block_stop" and text_block:
                    emit("boundary", "")
                    text_block = False
            if turn.session_id:
                self.session = turn.session_id
        finally:
            self.runner.listener = None
            await turn.close()

    async def close(self):
        await self.runner.shutdown()
