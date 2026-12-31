"""The adapter's own record of the conversations it produced.

The Messages API is stateless: every request carries the whole conversation.
The CLI is stateful: a conversation lives in a CLI session. To bridge the two
without writing anything into ~/.claude, the adapter remembers, for every
reply it produced, "this exact conversation is held by CLI session X".

A later request whose earlier turns match a recorded conversation continues it
with ``claude --resume X --fork-session`` (forking, so the same point can be
branched any number of times). Anything else is reported as "not produced by
claude-adapter" instead of being silently reconstructed.

Matching uses a fingerprint over a normalised form of the messages, so the
harmless differences SDKs introduce when echoing a response back (``None``
fields, key order, string vs text-block content) do not matter.
"""

import hashlib
import json
import os
import tempfile
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

# Only the fields that define a block's meaning take part in the fingerprint.
FINGERPRINT_FIELDS = {
    "text": ("text",),
    "tool_use": ("id", "name", "input"),
    "thinking": ("signature",),  # the text may be omitted or summarised; the signature is stable
    "redacted_thinking": ("data",),
    "image": ("source",),
    "document": ("source",),
    "search_result": ("source", "title", "content"),
}


def _blocks(content: Any) -> list[dict]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    return [b for b in content or [] if isinstance(b, dict)]


def _norm_block(block: dict) -> dict:
    btype = block.get("type")
    if btype == "tool_result":
        return {
            "type": "tool_result",
            "tool_use_id": block.get("tool_use_id"),
            "is_error": bool(block.get("is_error")),
            "content": [_norm_block(b) for b in _blocks(block.get("content"))],
        }
    fields = FINGERPRINT_FIELDS.get(btype)
    if fields is None:
        return {k: v for k, v in block.items() if k != "cache_control" and v is not None}
    return {"type": btype, **{f: block.get(f) for f in fields}}


def normalize(messages: list[dict]) -> list[dict]:
    out: list[dict] = []
    for msg in messages:
        blocks = [_norm_block(b) for b in _blocks(msg.get("content"))]
        if out and out[-1]["role"] == msg.get("role"):
            out[-1]["content"].extend(blocks)
        else:
            out.append({"role": msg.get("role"), "content": blocks})
    return out


def fingerprint(messages: list[dict]) -> str:
    canonical = json.dumps(normalize(messages), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


def preview(messages: list[dict], limit: int = 80) -> str:
    for msg in messages:
        for block in _blocks(msg.get("content")):
            if block.get("type") == "text" and block.get("text", "").strip():
                return block["text"].strip()[:limit]
    return ""


@dataclass
class Entry:
    session_id: str
    model: str
    turns: int  # number of messages in the conversation, including the reply
    preview: str
    created_at: float
    # Set when the CLI's copy of the last reply differs from what the client received.
    note: str | None = None


class SessionIndex:
    """fingerprint -> Entry, persisted as JSON in the adapter's own data directory."""

    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()
        self._entries: dict[str, Entry] = {}
        if path.exists():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                self._entries = {fp: Entry(**e) for fp, e in raw.get("conversations", {}).items()}
            except (OSError, ValueError, TypeError):
                self._entries = {}

    def lookup(self, messages: list[dict]) -> Entry | None:
        return self._entries.get(fingerprint(messages))

    def record(self, messages: list[dict], session_id: str, model: str, note: str | None = None) -> Entry:
        entry = Entry(session_id, model, len(normalize(messages)), preview(messages), time.time(), note)
        with self._lock:
            self._entries[fingerprint(messages)] = entry
            self._save()
        return entry

    def forget_session(self, session_id: str) -> None:
        with self._lock:
            self._entries = {fp: e for fp, e in self._entries.items() if e.session_id != session_id}
            self._save()

    def entries(self) -> list[Entry]:
        return sorted(self._entries.values(), key=lambda e: e.created_at, reverse=True)

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        data = {"version": 1, "conversations": {fp: asdict(e) for fp, e in self._entries.items()}}
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".sessions-")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, self.path)
