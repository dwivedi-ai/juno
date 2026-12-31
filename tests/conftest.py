import pytest

from juno.config import data_home


@pytest.fixture
def home(tmp_path, monkeypatch):
    for var in (
        "JUNO_PERSONA",
        "JUNO_PRONUNCIATIONS",
        "JUNO_TOOLS",
        "JUNO_WORKSPACE",
        "JUNO_TTS_URL",
        "JUNO_CODEX_WRITE",
        "JUNO_EARS",
        "CLAUDE_ADAPTER_CLI_TOOLS_DIR",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("JUNO_HOME", str(tmp_path))
    for cli in ("CLAUDE", "CODEX"):
        monkeypatch.setenv(f"JUNO_{cli}_BIN", str(tmp_path / "not-installed"))
    return data_home()
