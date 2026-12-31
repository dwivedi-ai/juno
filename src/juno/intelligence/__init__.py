"""Only assistant text, block boundaries and tool names reach the voice pipeline."""

import os
from collections.abc import Callable
from pathlib import Path
from typing import Protocol

from ..config import Preferences, persona

Emit = Callable[[str, str], None]


class Agent(Protocol):
    async def respond(self, prompt: str, emit: Emit) -> None: ...
    async def warm(self) -> None: ...
    async def close(self) -> None: ...


def create(home: Path, prefs: Preferences) -> Agent:
    workspace = (
        Path(os.environ["JUNO_WORKSPACE"]).expanduser().resolve() if os.getenv("JUNO_WORKSPACE") else None
    )
    if workspace and not workspace.is_dir():
        raise ValueError("JUNO_WORKSPACE must point to an existing directory.")
    provider_dir = home / "intelligence" / prefs.agent
    provider_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    if prefs.agent == "codex":
        from .codex import Codex

        return Codex(provider_dir, prefs.model, persona(), workspace, prefs.effort)
    from .claude import Claude

    return Claude(provider_dir, prefs.model or "haiku", persona(), workspace, prefs.effort)
