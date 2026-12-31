"""User preferences live outside the install. Runtime permissions stay with the operator."""

import json
import os
import shutil
import tempfile
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

ASSETS = Path(__file__).parent / "assets"
# An optional local profile from earlier installations is never distributed.
DEFAULT_VOICE = "jarvis" if (ASSETS / "jarvis.safetensors").is_file() else "alba"
STATIC = Path(__file__).parent / "static"
SETTINGS_FILE = Path("config/settings.json")
VOICE_PATTERN = r"^[a-z0-9][a-z0-9_-]{0,39}$"


def data_home() -> Path:
    base = Path(os.getenv("XDG_DATA_HOME", "~/.local/share")).expanduser()
    path = Path(os.getenv("JUNO_HOME", base / "juno")).expanduser().resolve()
    for directory in (path, path / "config", path / "models", path / "voices", path / "intelligence"):
        directory.mkdir(mode=0o700, exist_ok=True, parents=True)
    return path


def binary(agent: str) -> str:
    return os.getenv(f"JUNO_{agent.upper()}_BIN", agent)


def available(agent: str) -> bool:
    return shutil.which(binary(agent)) is not None


class Preferences(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    agent: Literal["claude", "codex"] = "claude"
    model: str = Field(default="", pattern=r"^([a-zA-Z0-9][a-zA-Z0-9._:/-]{0,119})?$")
    effort: Literal["low", "medium", "high", "xhigh", "max"] = "low"
    asr: Literal["unified", "compact", "nemotron"] = "unified"
    tts: Literal["ratts", "external"] = "ratts"
    voice: str = Field(default=DEFAULT_VOICE, pattern=VOICE_PATTERN)

    @classmethod
    def read(cls, home: Path) -> "Preferences":
        file = home / SETTINGS_FILE
        legacy = home / "settings.json"
        if not file.exists() and legacy.is_file():
            file.parent.mkdir(mode=0o700, exist_ok=True)
            try:
                file.hardlink_to(legacy)
            except (FileExistsError, FileNotFoundError):
                if not file.exists():
                    raise
            else:
                legacy.unlink(missing_ok=True)
        if file.exists():
            return cls.model_validate_json(file.read_bytes())
        return cls(agent="codex" if available("codex") and not available("claude") else "claude")

    def save(self, home: Path) -> None:
        file = home / SETTINGS_FILE
        file.parent.mkdir(mode=0o700, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=file.parent, delete=False) as temp:
            temp.write(self.model_dump_json(indent=2).encode())
        try:
            os.replace(temp.name, file)
        finally:
            Path(temp.name).unlink(missing_ok=True)


def persona() -> str:
    return Path(os.getenv("JUNO_PERSONA", ASSETS / "persona.md")).expanduser().read_text(encoding="utf8")


def pronunciations(home: Path) -> dict[str, str]:
    path = Path(os.getenv("JUNO_PRONUNCIATIONS", home / "pronunciations.json")).expanduser()
    return json.loads(path.read_text()) if path.exists() else {}
