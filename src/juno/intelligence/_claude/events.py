"""Turn the CLI's stream-json output into Messages API stream events.

With ``--include-partial-messages`` the CLI forwards the model's raw API stream
events (``message_start``, ``content_block_delta`` ...) wrapped in
``{"type": "stream_event", "event": ...}`` lines. A ``StreamTranslator`` covers
one HTTP response: it unwraps those events, strips CLI-only fields, renames
client tools back, applies emulated stop sequences, and marks itself done at
the end of one assistant message. One CLI process can serve several responses
(one per client tool round trip), each with its own translator.

When a request enables Claude Code's own tools (``merge_tool_loop``), the CLI
runs them itself and makes one API call per step. The translator then merges
those calls into a single response, the way the API does for server tools: text
and thinking blocks are forwarded with continuous indices, the CLI's tool_use
blocks are left out (and reported to ``on_tool`` with their results), and the
response ends at the first message that does not stop for a tool.
"""

import copy
import json
from typing import Callable

from .errors import AdapterError
from .translate import CLIENT_TOOL_PREFIX

MESSAGE_KEYS = ("id", "type", "role", "model", "content", "stop_reason", "stop_sequence", "usage")
USAGE_KEYS = (
    "input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens",
    "cache_creation", "output_tokens", "server_tool_use", "service_tier",
)
DELTA_KEYS = {
    "text_delta": ("type", "text"),
    "thinking_delta": ("type", "thinking"),
    "signature_delta": ("type", "signature"),
    "input_json_delta": ("type", "partial_json"),
    "citations_delta": ("type", "citation"),
}
STRUCTURED_OUTPUT_TOOL = "StructuredOutput"
SUMMABLE_USAGE = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")


def clean_usage(usage: dict | None) -> dict:
    return {k: usage[k] for k in USAGE_KEYS if usage and k in usage and usage[k] is not None}


def clean_block(block: dict) -> dict:
    block = dict(block)
    if block.get("type") == "tool_use":
        block.pop("caller", None)
        if block.get("name", "").startswith(CLIENT_TOOL_PREFIX):
            block["name"] = block["name"][len(CLIENT_TOOL_PREFIX):]
    return block


def clean_message(message: dict) -> dict:
    out = {k: copy.deepcopy(message.get(k)) for k in MESSAGE_KEYS}
    out["type"], out["role"] = "message", "assistant"
    out["content"] = [clean_block(b) for b in message.get("content") or []]
    out["usage"] = clean_usage(message.get("usage"))
    return out


class MessageAccumulator:
    """Build a complete Message object from API stream events (like the SDKs do)."""

    def __init__(self) -> None:
        self.message: dict | None = None
        self._partial_json: dict[int, str] = {}

    def feed(self, event: dict) -> None:
        etype = event.get("type")
        if etype == "message_start":
            self.message = copy.deepcopy(event["message"])
            self.message["content"] = []
        elif self.message is None:
            return
        elif etype == "content_block_start":
            block = copy.deepcopy(event["content_block"])
            if block.get("type") == "tool_use":
                self._partial_json[event["index"]] = ""
            self.message["content"].append(block)
        elif etype == "content_block_delta":
            block = self.message["content"][event["index"]]
            delta = event["delta"]
            dtype = delta.get("type")
            if dtype == "text_delta":
                block["text"] = block.get("text", "") + delta["text"]
            elif dtype == "thinking_delta":
                block["thinking"] = block.get("thinking", "") + delta["thinking"]
            elif dtype == "signature_delta":
                block["signature"] = delta["signature"]
            elif dtype == "input_json_delta":
                self._partial_json[event["index"]] += delta["partial_json"]
            elif dtype == "citations_delta":
                block.setdefault("citations", []).append(delta["citation"])
        elif etype == "content_block_stop":
            raw = self._partial_json.pop(event["index"], None)
            if raw:
                self.message["content"][event["index"]]["input"] = json.loads(raw)
        elif etype == "message_delta":
            self.message.update(event.get("delta") or {})
            self.message.setdefault("usage", {}).update(event.get("usage") or {})


def events_from_message(message: dict) -> list[dict]:
    """Synthesize a stream for an already-complete message."""
    start = {**message, "content": [], "stop_reason": None, "stop_sequence": None}
    events: list[dict] = [{"type": "message_start", "message": start}]
    for i, block in enumerate(message["content"]):
        btype = block.get("type")
        if btype == "text":
            events.append({"type": "content_block_start", "index": i, "content_block": {"type": "text", "text": ""}})
            events.append({"type": "content_block_delta", "index": i, "delta": {"type": "text_delta", "text": block["text"]}})
        elif btype == "thinking":
            events.append({"type": "content_block_start", "index": i, "content_block": {"type": "thinking", "thinking": "", "signature": ""}})
            if block.get("thinking"):
                events.append({"type": "content_block_delta", "index": i, "delta": {"type": "thinking_delta", "thinking": block["thinking"]}})
            events.append({"type": "content_block_delta", "index": i, "delta": {"type": "signature_delta", "signature": block.get("signature", "")}})
        elif btype == "tool_use":
            events.append({"type": "content_block_start", "index": i, "content_block": {**block, "input": {}}})
            events.append({"type": "content_block_delta", "index": i, "delta": {"type": "input_json_delta", "partial_json": json.dumps(block.get("input", {}))}})
        else:
            events.append({"type": "content_block_start", "index": i, "content_block": block})
        events.append({"type": "content_block_stop", "index": i})
    events.append({
        "type": "message_delta",
        "delta": {"stop_reason": message.get("stop_reason"), "stop_sequence": message.get("stop_sequence")},
        "usage": {"output_tokens": (message.get("usage") or {}).get("output_tokens", 0)},
    })
    events.append({"type": "message_stop"})
    return events


def error_from_result(result: dict, api_error_code: str | None) -> AdapterError:
    status = result.get("api_error_status")
    text = result.get("result") or "; ".join(result.get("errors") or []) or "Claude Code CLI returned an error"
    if not isinstance(status, int):
        status = 429 if api_error_code in ("rate_limit", "usage_limit") else 500
    if api_error_code:
        text = f"{text} (claude code error: {api_error_code})"
    return AdapterError(status, text)


def _tool_result_text(content) -> str:
    if isinstance(content, str):
        return content
    return "\n".join(b.get("text", f"[{b.get('type')}]") for b in content or [] if isinstance(b, dict))


class StreamTranslator:
    def __init__(self, stop_sequences: list[str] | None = None, structured: bool = False,
                 merge_tool_loop: bool = False, on_tool: Callable[[dict], None] | None = None):
        self.stop_sequences = stop_sequences or []
        self.structured = structured
        self.merge_tool_loop = merge_tool_loop
        self.on_tool = on_tool or (lambda record: None)
        # merge mode state: source block index -> forwarded index, for the current API message
        self._index_map: dict[int, int] = {}
        self._next_index = 0
        self._hidden: dict[int, dict] = {}   # source index -> CLI tool_use block being left out
        self._continuing = False             # the current API message stopped for a CLI tool
        self._output_tokens = 0              # output tokens of earlier API messages in this response
        self.done = False
        self.error: AdapterError | None = None
        self.rate_limit: dict | None = None
        self.stop_reason: str | None = None     # as sent to the client
        self.source_message_stopped = False     # the model's own message_stop was seen
        self.result: dict | None = None         # the CLI's final "result" line, if seen
        self._started = False
        self._api_error_code: str | None = None
        self._holdback: dict[int, str] = {}
        self._last_usage: dict = {}
        # structured-output mode state
        self._acc = MessageAccumulator()
        self._usage_total: dict = {}
        self._candidate: dict | None = None

    # -- public -------------------------------------------------------------
    def feed(self, line: dict) -> list[dict]:
        ltype = line.get("type")
        if ltype == "result":
            self.result = line
        elif ltype == "stream_event" and (line.get("event") or {}).get("type") == "message_stop":
            self.source_message_stopped = True
        if self.done:
            return []
        if ltype == "rate_limit_event":
            self.rate_limit = line.get("rate_limit_info")
            return []
        if ltype == "assistant" and line.get("is_api_error_message"):
            self._api_error_code = line.get("error")
            return []
        if ltype == "user" and self.merge_tool_loop:
            for block in (line.get("message") or {}).get("content") or []:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    self.on_tool({"event": "tool_result", "tool_use_id": block.get("tool_use_id"),
                                  "is_error": bool(block.get("is_error")), "content": _tool_result_text(block.get("content"))})
            return []
        if ltype == "result":
            return self._on_result(line)
        if ltype != "stream_event":
            return []
        event = line.get("event") or {}
        if self.structured:
            return self._structured_event(event)
        return self._passthrough_event(event)

    # -- normal mode ----------------------------------------------------------
    def _passthrough_event(self, event: dict) -> list[dict]:
        etype = event.get("type")
        if etype == "message_start":
            if self._started:
                if self._continuing:  # the next step of a CLI tool loop: merged into this response
                    self._continuing = False
                    self._index_map = {}
                    return []
                self.done = True  # a second API call inside one CLI run (e.g. auto-continue); never forwarded
                return []
            self._started = True
            message = clean_message(event["message"])
            self._last_usage = message["usage"]
            return [{"type": "message_start", "message": message}]
        if not self._started:
            return []
        if etype == "content_block_start":
            block = event["content_block"]
            if self.merge_tool_loop and block.get("type") == "tool_use":
                self._hidden[event["index"]] = {"id": block.get("id"), "name": block.get("name"), "json": ""}
                return []
            return [{"type": etype, "index": self._out_index(event["index"], new=True), "content_block": clean_block(block)}]
        if etype == "content_block_delta":
            delta = event["delta"]
            if event["index"] in self._hidden:
                self._hidden[event["index"]]["json"] += delta.get("partial_json", "")
                return []
            index = self._out_index(event["index"])
            keys = DELTA_KEYS.get(delta.get("type"))
            delta = {k: delta[k] for k in keys if k in delta} if keys else delta
            if delta.get("type") == "text_delta" and self.stop_sequences:
                return self._apply_stop_sequences(index, delta["text"])
            return [{"type": etype, "index": index, "delta": delta}]
        if etype == "content_block_stop":
            if event["index"] in self._hidden:
                tool = self._hidden.pop(event["index"])
                try:
                    tool_input = json.loads(tool["json"]) if tool["json"] else {}
                except json.JSONDecodeError:
                    tool_input = tool["json"]
                self.on_tool({"event": "tool_use", "tool_use_id": tool["id"], "name": tool["name"], "input": tool_input})
                return []
            index = self._out_index(event["index"])
            out = self._flush_holdback(index)
            return out + [{"type": etype, "index": index}]
        if etype == "message_delta":
            usage = clean_usage(event.get("usage"))
            delta = event.get("delta") or {}
            if self.merge_tool_loop and delta.get("stop_reason") == "tool_use":
                self._continuing = True
                self._output_tokens += usage.get("output_tokens") or 0
                return []
            if self._output_tokens and "output_tokens" in usage:
                usage["output_tokens"] += self._output_tokens
            self._last_usage = {**self._last_usage, **usage}
            self.stop_reason = delta.get("stop_reason")
            return [{
                "type": etype,
                "delta": {"stop_reason": delta.get("stop_reason"), "stop_sequence": delta.get("stop_sequence")},
                "usage": usage,
            }]
        if etype == "message_stop":
            if self._continuing:
                return []
            self.done = True
            return [{"type": "message_stop"}]
        return []

    def _out_index(self, index: int, new: bool = False) -> int:
        """Forwarded block index; in merge mode indices continue across the CLI's API calls."""
        if not self.merge_tool_loop:
            return index
        if new:
            self._index_map[index] = self._next_index
            self._next_index += 1
        return self._index_map[index]

    def _flush_holdback(self, index: int) -> list[dict]:
        text = self._holdback.pop(index, "")
        if not text:
            return []
        return [{"type": "content_block_delta", "index": index, "delta": {"type": "text_delta", "text": text}}]

    def _apply_stop_sequences(self, index: int, text: str) -> list[dict]:
        """Emulate stop_sequences: cut the text at the first match and end the message.

        A tail of up to (longest sequence - 1) characters is held back between
        deltas so a sequence split across two deltas is still caught.
        """
        buf = self._holdback.pop(index, "") + text
        hits = [(buf.find(s), s) for s in self.stop_sequences if s in buf]
        if hits:
            pos, seq = min(hits)
            out = []
            if pos > 0:
                out.append({"type": "content_block_delta", "index": index, "delta": {"type": "text_delta", "text": buf[:pos]}})
            self.done = True
            self.stop_reason = "stop_sequence"
            return out + [
                {"type": "content_block_stop", "index": index},
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "stop_sequence", "stop_sequence": seq},
                    # Exact output tokens at the cut are unknown; this is the last count the API reported.
                    "usage": {"output_tokens": self._last_usage.get("output_tokens", 0)},
                },
                {"type": "message_stop"},
            ]
        hold = max(len(s) for s in self.stop_sequences) - 1
        if hold == 0:
            emit, keep = buf, ""
        elif len(buf) > hold:
            emit, keep = buf[:-hold], buf[-hold:]
        else:
            emit, keep = "", buf
        if keep:
            self._holdback[index] = keep
        if not emit:
            return []
        return [{"type": "content_block_delta", "index": index, "delta": {"type": "text_delta", "text": emit}}]

    # -- structured-output mode ------------------------------------------------
    def _structured_event(self, event: dict) -> list[dict]:
        """Buffer each CLI message; answer with the validated JSON (or a client tool call)."""
        self._acc.feed(event)
        if event.get("type") == "message_start":
            self._started = True
        if event.get("type") != "message_stop" or self._acc.message is None:
            return []
        message = self._acc.message
        self._acc = MessageAccumulator()
        for k in SUMMABLE_USAGE:
            self._usage_total[k] = self._usage_total.get(k, 0) + ((message.get("usage") or {}).get(k) or 0)
        blocks = message.get("content") or []
        if any(b.get("type") == "tool_use" and b.get("name", "").startswith(CLIENT_TOOL_PREFIX) for b in blocks):
            self.done = True
            self.stop_reason = "tool_use"
            return events_from_message(clean_message(message))
        if any(b.get("type") == "tool_use" and b.get("name") == STRUCTURED_OUTPUT_TOOL for b in blocks):
            self._candidate = message
        return []  # wait for the CLI's validated result

    def _on_result(self, result: dict) -> list[dict]:
        if self.structured and not self.done and result.get("structured_output") is not None and self._candidate:
            base = clean_message(self._candidate)
            thinking = [b for b in base["content"] if b.get("type") in ("thinking", "redacted_thinking")]
            base["content"] = thinking + [{"type": "text", "text": json.dumps(result["structured_output"], ensure_ascii=False)}]
            base["stop_reason"], base["stop_sequence"] = "end_turn", None
            base["usage"] = {**base["usage"], **self._usage_total}
            self.done = True
            self.stop_reason = "end_turn"
            return events_from_message(base)
        if not self.done:
            if result.get("is_error") or not self._started:
                self.error = error_from_result(result, self._api_error_code)
                if not self._started and not result.get("is_error"):
                    self.error = AdapterError(500, "Claude Code CLI finished without producing a model response")
            self.done = True
        return []
