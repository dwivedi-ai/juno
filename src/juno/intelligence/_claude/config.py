"""Runtime settings, read from environment variables (all prefixed CLAUDE_ADAPTER_)."""

import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path


def _env_bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _env_list(name: str) -> frozenset[str]:
    return frozenset(item.strip() for item in os.getenv(name, "").split(",") if item.strip())


def _data_dir() -> Path:
    base = os.getenv("XDG_DATA_HOME") or os.path.join(Path.home(), ".local", "share")
    return Path(base) / "claude-adapter"


@dataclass
class Settings:
    # Path to the Claude Code CLI.
    claude_bin: str = field(default_factory=lambda: os.getenv("CLAUDE_ADAPTER_CLAUDE_BIN") or shutil.which("claude") or "claude")
    host: str = field(default_factory=lambda: os.getenv("CLAUDE_ADAPTER_HOST", "127.0.0.1"))
    port: int = field(default_factory=lambda: int(os.getenv("CLAUDE_ADAPTER_PORT", "8787")))
    # Optional shared secret; when set, requests must send it as x-api-key or a Bearer token.
    api_key: str | None = field(default_factory=lambda: os.getenv("CLAUDE_ADAPTER_API_KEY") or None)
    # Strict mode rejects (400) request params the adapter cannot honour instead of ignoring them.
    strict: bool = field(default_factory=lambda: _env_bool("CLAUDE_ADAPTER_STRICT"))
    # Allow features that rely on undocumented CLI behaviour (each use is flagged in a warning header).
    allow_undocumented: bool = field(default_factory=lambda: _env_bool("CLAUDE_ADAPTER_ALLOW_UNDOCUMENTED", True))
    # Max CLI processes talking to the model at once; extra requests queue. Kept low on purpose.
    max_concurrency: int = field(default_factory=lambda: int(os.getenv("CLAUDE_ADAPTER_MAX_CONCURRENCY", "2")))
    # Max CLI processes kept alive waiting for a client's tool_result.
    max_waiting_tool_calls: int = field(default_factory=lambda: int(os.getenv("CLAUDE_ADAPTER_MAX_WAITING_TOOL_CALLS", "8")))
    # How long a tool call waits for the client's tool_result before its CLI process is stopped.
    tool_result_timeout: float = field(default_factory=lambda: float(os.getenv("CLAUDE_ADAPTER_TOOL_RESULT_TIMEOUT", "300")))
    # Hard wall-clock limit for one model response, in seconds.
    request_timeout: float = field(default_factory=lambda: float(os.getenv("CLAUDE_ADAPTER_REQUEST_TIMEOUT", "600")))
    # Refuse new requests while the CLI reports the account is on paid extra usage (overage).
    allow_overage: bool = field(default_factory=lambda: _env_bool("CLAUDE_ADAPTER_ALLOW_OVERAGE"))
    # Add a warning header once a subscription usage window passes this fraction.
    usage_warning_threshold: float = field(default_factory=lambda: float(os.getenv("CLAUDE_ADAPTER_USAGE_WARNING", "0.8")))
    # Adapter-owned state: the CLI's working directory and the session index.
    data_dir: Path = field(default_factory=lambda: Path(os.getenv("CLAUDE_ADAPTER_DATA_DIR") or _data_dir()))
    # Claude Code built-in tools (e.g. "WebSearch", "Bash,Read,Edit") a request may enable with the
    # x-claude-adapter-cli-tools header or the web_search server tool. Empty (the default): none, fully sandboxed.
    allowed_cli_tools: frozenset[str] = field(default_factory=lambda: _env_list("CLAUDE_ADAPTER_ALLOWED_CLI_TOOLS"))
    # Working directory for requests that enable CLI tools (default: an empty adapter-owned directory).
    cli_tools_dir: Path | None = field(default_factory=lambda: Path(os.environ["CLAUDE_ADAPTER_CLI_TOOLS_DIR"]).expanduser()
                                       if os.getenv("CLAUDE_ADAPTER_CLI_TOOLS_DIR") else None)
    # Pre-start the CLI process the next turn of a conversation will need, so it answers sooner.
    warm: bool = field(default_factory=lambda: _env_bool("CLAUDE_ADAPTER_WARM"))
    # Seconds an unused pre-started process is kept, and how many are kept at most.
    warm_ttl: float = field(default_factory=lambda: float(os.getenv("CLAUDE_ADAPTER_WARM_TTL", "300")))
    max_warm: int = field(default_factory=lambda: int(os.getenv("CLAUDE_ADAPTER_MAX_WARM", "2")))
    # A warm process kept alive by /v1/adapter/warm is replaced with a fresh one after this long.
    warm_max_age: float = field(default_factory=lambda: float(os.getenv("CLAUDE_ADAPTER_WARM_MAX_AGE", "1800")))

    @property
    def work_dir(self) -> Path:
        """Empty directory the CLI runs in, so no project CLAUDE.md or settings leak in."""
        return self.data_dir / "chat"

    @property
    def tools_work_dir(self) -> Path:
        """Where the CLI runs when a request enables CLI tools."""
        return self.cli_tools_dir or self.data_dir / "workspace"

    @property
    def audit_path(self) -> Path:
        """JSONL log of every CLI tool call and its result."""
        return self.data_dir / "tool-audit.jsonl"

    @property
    def index_path(self) -> Path:
        return self.data_dir / "sessions.json"


# Environment variables passed through to the CLI subprocess. Everything else is
# dropped: in particular ANTHROPIC_API_KEY / ANTHROPIC_* (which would switch the
# CLI to pay-per-token API billing) and CLAUDECODE / CLAUDE_CODE_* variables
# inherited from a parent Claude Code session.
PASSTHROUGH_ENV = (
    "PATH", "HOME", "USER", "LOGNAME", "LANG", "TZ", "TMPDIR", "SHELL",
    "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME", "XDG_RUNTIME_DIR",
    "CLAUDE_CONFIG_DIR", "CLAUDE_CODE_OAUTH_TOKEN",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS",
)


def subprocess_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k in PASSTHROUGH_ENV or k.startswith("LC_")}
    env.setdefault("LANG", "C.UTF-8")
    env["DISABLE_AUTOUPDATER"] = "1"
    if extra:
        env.update(extra)
    return env
