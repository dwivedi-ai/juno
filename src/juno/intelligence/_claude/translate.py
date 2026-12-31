"""Translate a Messages API request into what the Claude Code CLI needs.

The request's *new* user turn is what gets sent to the CLI; earlier turns are
already held by a CLI session (see session_index.py). This module validates the
request, maps parameters onto documented CLI flags and environment variables,
and records anything ignored, emulated or relying on undocumented behaviour so
the server can report it in response headers.
"""

from dataclasses import dataclass, field
from typing import Any

from .errors import AdapterError, invalid

CLIENT_MCP_SERVER = "client"
CLIENT_TOOL_PREFIX = f"mcp__{CLIENT_MCP_SERVER}__"
# API server tools answered by a Claude Code built-in tool instead.
SERVER_TOOL_BUILTINS = {"web_search": "WebSearch"}

HANDLED_PARAMS = {
    "model", "messages", "max_tokens", "system", "stream", "tools", "tool_choice",
    "thinking", "stop_sequences", "output_config", "output_format",
}
# Accepted but with no CLI equivalent; ignored (or rejected in strict mode).
IGNORED_PARAMS = {
    "temperature", "top_p", "top_k", "metadata", "service_tier", "container",
    "context_management", "inference_geo", "speed",
}
UNSUPPORTED_PARAMS = {"mcp_servers": "the MCP connector (mcp_servers) is not supported"}

EFFORT_LEVELS = {"low", "medium", "high", "xhigh", "max"}
THINKING_DISPLAYS = {"summarized", "omitted"}
MESSAGE_BLOCK_TYPES = {
    "user": {"text", "image", "document", "tool_result", "search_result"},
    "assistant": {"text", "thinking", "redacted_thinking", "tool_use"},
}
# Per the Claude Code docs, MAX_THINKING_TOKENS=0 cannot turn thinking off on these.
ALWAYS_THINKING_MODEL_HINTS = ("opus-5-5", "fable", "opus")


@dataclass
class Plan:
    model: str
    max_tokens: int
    stream: bool
    system: str | None
    messages: list[dict]            # the conversation as the client sent it (for the session index)
    new_turn: dict | None           # final user turn for CLI stdin; None when it only answers tool calls
    tool_results: dict[str, dict]   # tool_use_id -> MCP CallToolResult, when the turn answers tool calls
    cli_flags: list[str]
    env: dict[str, str]
    client_tools: list[dict] = field(default_factory=list)
    cli_tools: list[str] = field(default_factory=list)  # Claude Code built-in tools the CLI may run itself
    stop_sequences: list[str] = field(default_factory=list)
    json_schema: dict | None = None
    ignored: list[str] = field(default_factory=list)
    emulated: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def history(self) -> list[dict]:
        return self.messages[:-1]

    def signature(self) -> tuple:
        """What cannot change while a CLI process is waiting on a tool call."""
        return (self.model, self.system, self.max_tokens, tuple(self.cli_flags), tuple(sorted(self.env.items())),
                repr(self.client_tools), tuple(self.cli_tools), repr(self.json_schema))


def _strip_cache_control(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _strip_cache_control(v) for k, v in value.items() if k != "cache_control"}
    if isinstance(value, list):
        return [_strip_cache_control(v) for v in value]
    return value


def _has_cache_control(value: Any) -> bool:
    if isinstance(value, dict):
        return "cache_control" in value or any(_has_cache_control(v) for v in value.values())
    if isinstance(value, list):
        return any(_has_cache_control(v) for v in value)
    return False


def _blocks(content: Any, where: str) -> list[dict]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    if isinstance(content, list) and all(isinstance(b, dict) for b in content):
        return [_strip_cache_control(b) for b in content]
    raise invalid(f"{where}: content must be a string or a list of content blocks")


def _system_text(system: Any) -> str | None:
    if system is None:
        return None
    if isinstance(system, str):
        return system
    if isinstance(system, list):
        parts = []
        for i, block in enumerate(system):
            if not isinstance(block, dict) or block.get("type") != "text":
                raise invalid(f"system.{i}: only text blocks are supported")
            parts.append(block.get("text", ""))
        return "\n\n".join(parts)
    raise invalid("system: must be a string or a list of text blocks")


def _validate_messages(messages: Any) -> list[dict]:
    """Validate and merge consecutive same-role turns (as the API does)."""
    if not isinstance(messages, list) or not messages:
        raise invalid("messages: at least one message is required")
    merged: list[dict] = []
    for i, msg in enumerate(messages):
        if not isinstance(msg, dict):
            raise invalid(f"messages.{i}: must be an object")
        role = msg.get("role")
        if role not in ("user", "assistant"):
            raise invalid(f"messages.{i}.role: must be 'user' or 'assistant'")
        blocks = _blocks(msg.get("content"), f"messages.{i}")
        for j, block in enumerate(blocks):
            if block.get("type") not in MESSAGE_BLOCK_TYPES[role]:
                raise invalid(f"messages.{i}.content.{j}: block type {block.get('type')!r} is not supported in {role} messages by claude-adapter")
        if merged and merged[-1]["role"] == role:
            merged[-1]["content"].extend(blocks)
        else:
            merged.append({"role": role, "content": blocks})
    if merged[0]["role"] != "user":
        raise invalid("messages: the first message must use the 'user' role")
    if merged[-1]["role"] != "user":
        raise invalid(
            "messages: the final message must use the 'user' role. Assistant prefill "
            "is not supported by claude-adapter (the CLI always starts a fresh assistant turn)."
        )
    if any(not m["content"] for m in merged):
        raise invalid("messages: content must not be empty")
    return merged


def _tools(req: dict) -> tuple[list[dict], set[str]]:
    """Client tools, plus the Claude Code built-in tools that stand in for requested server tools."""
    tools = req.get("tools") or []
    if not isinstance(tools, list):
        raise invalid("tools: must be a list")
    out = []
    builtins: set[str] = set()
    for i, tool in enumerate(tools):
        ttype = tool.get("type")
        if isinstance(ttype, str) and ttype.startswith("web_search_"):
            builtins.add(SERVER_TOOL_BUILTINS["web_search"])
            continue
        if ttype not in (None, "custom"):
            raise invalid(
                f"tools.{i}: server/built-in tool type {ttype!r} is not supported by claude-adapter; "
                "only client (custom) tools and web_search are."
            )
        name = tool.get("name")
        if not isinstance(name, str) or not name:
            raise invalid(f"tools.{i}.name: required")
        if len(CLIENT_TOOL_PREFIX + name) > 64:
            raise invalid(f"tools.{i}.name: must be at most {64 - len(CLIENT_TOOL_PREFIX)} characters with claude-adapter")
        out.append({
            "name": name,
            "description": tool.get("description", ""),
            "input_schema": _strip_cache_control(tool.get("input_schema") or {"type": "object", "properties": {}}),
        })
    return out, builtins


def _cli_tools(header: str | None, from_server_tools: set[str], allowed: frozenset[str]) -> list[str]:
    requested = {t.strip() for t in (header or "").split(",") if t.strip()} | from_server_tools
    for name in requested:
        if not name.isalnum():
            raise invalid(f"x-claude-adapter-cli-tools: {name!r} is not a Claude Code tool name")
    refused = sorted(requested - allowed)
    if refused:
        raise AdapterError(403, f"Claude Code tool(s) {', '.join(refused)} are not enabled on this claude-adapter; "
                                "the operator can allow them with CLAUDE_ADAPTER_ALLOWED_CLI_TOOLS")
    return sorted(requested)


def _tool_choice_instruction(choice: Any, tools: list[dict]) -> str | None:
    if not choice or not tools:
        return None
    ctype = choice.get("type")
    lines = []
    if ctype == "any":
        lines.append("You must respond by calling at least one of the available tools.")
    elif ctype == "tool":
        lines.append(f"You must respond by calling the tool named {choice.get('name')!r}.")
    elif ctype == "none":
        lines.append("Do not call any tools in this response; answer directly.")
    elif ctype != "auto":
        raise invalid(f"tool_choice.type: unsupported value {ctype!r}")
    if choice.get("disable_parallel_tool_use"):
        lines.append("Call at most one tool in this response.")
    return " ".join(lines) or None


def _mcp_content(block: dict) -> list[dict]:
    """API tool_result content -> MCP content items."""
    btype = block.get("type")
    if btype == "text":
        return [{"type": "text", "text": block.get("text", "")}]
    if btype == "image" and (block.get("source") or {}).get("type") == "base64":
        return [{"type": "image", "data": block["source"]["data"], "mimeType": block["source"].get("media_type", "image/png")}]
    raise invalid(f"tool_result content block type {btype!r} is not supported by claude-adapter (text and base64 images are)")


def _tool_results(turn: dict) -> tuple[dict[str, dict], list[dict]]:
    """Split a user turn into MCP tool results and any other blocks."""
    results: dict[str, dict] = {}
    others: list[dict] = []
    for block in turn["content"]:
        if block.get("type") != "tool_result":
            others.append(block)
            continue
        content = block.get("content")
        items = [{"type": "text", "text": content}] if isinstance(content, str) else [
            item for b in (content or []) for item in _mcp_content(b)
        ]
        results[block["tool_use_id"]] = {"content": items, "isError": bool(block.get("is_error"))}
    return results, others


def build_plan(req: dict, strict: bool = False, allow_undocumented: bool = True,
               cli_tools_header: str | None = None, allowed_cli_tools: frozenset[str] = frozenset()) -> Plan:
    if not isinstance(req, dict):
        raise invalid("request body must be a JSON object")
    for name, reason in UNSUPPORTED_PARAMS.items():
        if req.get(name):
            raise invalid(f"{name}: {reason} by claude-adapter")

    unknown = sorted(k for k in req if k not in HANDLED_PARAMS | IGNORED_PARAMS | set(UNSUPPORTED_PARAMS))
    ignored = sorted(k for k in req if k in IGNORED_PARAMS and req[k] is not None) + unknown
    if strict and ignored:
        raise invalid(f"claude-adapter (strict mode) cannot honour these parameters: {', '.join(ignored)}")

    model = req.get("model")
    if not isinstance(model, str) or not model:
        raise invalid("model: required")
    max_tokens = req.get("max_tokens")
    if not isinstance(max_tokens, int) or isinstance(max_tokens, bool) or max_tokens < 1:
        raise invalid("max_tokens: required, must be a positive integer")

    emulated: list[str] = []
    warnings: list[str] = []
    system = _system_text(req.get("system"))
    messages = _validate_messages(req.get("messages"))
    if _has_cache_control([req.get("system"), req.get("messages"), req.get("tools")]):
        ignored.append("cache_control")

    tools, server_builtins = _tools(req)
    cli_tools = _cli_tools(cli_tools_header, server_builtins, allowed_cli_tools)
    if server_builtins:
        emulated.append("web_search")
    if cli_tools and tools:
        raise invalid("client tools cannot be combined with Claude Code tools (web_search / x-claude-adapter-cli-tools) in one request")
    instruction = _tool_choice_instruction(req.get("tool_choice"), tools)
    if instruction:
        emulated.append("tool_choice")
        system = f"{system}\n\n{instruction}" if system else instruction

    stop_sequences = req.get("stop_sequences") or []
    if not isinstance(stop_sequences, list) or not all(isinstance(s, str) and s for s in stop_sequences):
        raise invalid("stop_sequences: must be a list of non-empty strings")
    if stop_sequences:
        emulated.append("stop_sequences")

    flags: list[str] = ["--model", model]
    env = {"CLAUDE_CODE_MAX_OUTPUT_TOKENS": str(max_tokens)}

    # Thinking, via the documented MAX_THINKING_TOKENS variable. The API default
    # is "off"; the CLI's default is "on", so an absent parameter means 0.
    thinking = req.get("thinking")
    ttype = (thinking or {}).get("type", "disabled")
    if ttype == "disabled":
        env["MAX_THINKING_TOKENS"] = "0"
        if thinking is not None and any(h in model.lower() for h in ALWAYS_THINKING_MODEL_HINTS):
            warnings.append("thinking-may-not-disable-on-this-model")
    elif ttype in ("enabled", "adaptive"):
        budget = thinking.get("budget_tokens")
        if ttype == "enabled" and budget is not None:
            if not isinstance(budget, int) or budget < 1:
                raise invalid("thinking.budget_tokens: must be a positive integer")
            env["MAX_THINKING_TOKENS"] = str(budget)  # adaptive models use effort instead, per the docs
        display = thinking.get("display")
        if display is not None:
            if display not in THINKING_DISPLAYS:
                raise invalid(f"thinking.display: must be one of {sorted(THINKING_DISPLAYS)}")
            if not allow_undocumented:
                raise invalid("thinking.display needs the undocumented --thinking-display CLI flag, which is disabled on this server")
            flags += ["--thinking-display", display]
            warnings.append("undocumented-cli-flag:--thinking-display")
    else:
        raise invalid("thinking.type: must be 'enabled', 'adaptive' or 'disabled'")

    output_config = req.get("output_config") or {}
    effort = output_config.get("effort")
    if effort is not None:
        if effort not in EFFORT_LEVELS:
            raise invalid(f"output_config.effort: must be one of {sorted(EFFORT_LEVELS)}")
        flags += ["--effort", effort]

    fmt = output_config.get("format") or req.get("output_format")
    json_schema = None
    if fmt:
        if fmt.get("type") != "json_schema" or not isinstance(fmt.get("schema"), dict):
            raise invalid("output_config.format: only {type: 'json_schema', schema: {...}} is supported")
        json_schema = fmt["schema"]
        emulated.append("output_config.format")
        if cli_tools:
            raise invalid("output_config.format cannot be combined with Claude Code tools in one request")

    # The new turn: either tool results for a waiting tool call, or a fresh user turn.
    last = {"role": "user", "content": [dict(b) for b in messages[-1]["content"]]}
    results, others = _tool_results(last)
    new_turn = None
    if results:
        if others:
            # MCP can only return tool results; text sent alongside them rides in the last result.
            last_id = list(results)[-1]
            results[last_id]["content"] += [item for b in others for item in _mcp_content(b)]
            emulated.append("tool_result_extra_blocks_merged")
    else:
        new_turn = last
        first_text = next((b for b in new_turn["content"] if b.get("type") == "text"), None)
        if first_text and first_text["text"].startswith("/"):
            # The CLI runs a prompt starting with '/' as a slash command (even with
            # --disable-slash-commands). One leading space stops that.
            first_text["text"] = " " + first_text["text"]
            emulated.append("leading_slash_escaped")
        if instruction:
            new_turn["content"].append({"type": "text", "text": f"<system-reminder>{instruction}</system-reminder>"})

    return Plan(
        model=model,
        max_tokens=max_tokens,
        stream=bool(req.get("stream")),
        system=system,
        messages=messages,
        new_turn=new_turn,
        tool_results=results,
        cli_flags=flags,
        env=env,
        client_tools=tools,
        cli_tools=cli_tools,
        stop_sequences=stop_sequences,
        json_schema=json_schema,
        ignored=ignored,
        emulated=emulated,
        warnings=warnings,
    )
