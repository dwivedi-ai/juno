"""Sentence segmentation, mood controls and speech-only transformations from txtjrvs."""

import json
import re

from ..config import ASSETS

MOODS = json.loads((ASSETS / "moods.json").read_text())
TAGS = "|".join([*MOODS, "listen"])
HIDDEN_TAG = re.compile(r"\[(" + TAGS + r")\]\s*", re.IGNORECASE)
SENTENCE_END = re.compile(r"""(?<=[.!?])(?<!\.\.\.)(?<!\bMr\.)(?<!\bDr\.)["')\]]*\s+|\n+""")
MARKDOWN = re.compile(r"\[([^\]]*)\]\([^)]*\)|https?://\S+|[*_`#>]+")
SOURCES_LINE = re.compile(r"^\s*sources?\s*:", re.IGNORECASE)


class Speech:
    def __init__(self, pronunciations: dict[str, str]):
        self.words = {k.lower(): v for k, v in pronunciations.items()}
        self.pattern = (
            re.compile(r"\b(" + "|".join(map(re.escape, self.words)) + r")\b", re.IGNORECASE)
            if self.words
            else None
        )
        self.mood = "neutral"
        self.buffer = ""
        self.code = False

    def feed(self, text: str, flush=False):
        self.buffer += text
        while self.buffer:
            match = SENTENCE_END.search(self.buffer)
            if not match and not flush and len(self.buffer) <= 500:
                return
            end = match.end() if match else len(self.buffer)
            if end > 500:
                end = self.buffer.rfind(" ", 0, 500) + 1 or 500
            line, self.buffer = self.buffer[:end], self.buffer[end:]
            pieces = line.split("```")
            spoken = "".join(pieces[int(self.code) :: 2])
            self.code ^= len(pieces) % 2 == 0
            for tag in HIDDEN_TAG.findall(spoken):
                if tag.lower() in MOODS:
                    self.mood = tag.lower()
            spoken = HIDDEN_TAG.sub("", spoken)
            if SOURCES_LINE.match(spoken):
                continue
            spoken = MARKDOWN.sub(lambda m: m.group(1) or "", spoken)
            if self.pattern:
                spoken = self.pattern.sub(lambda m: self.words[m[1].lower()], spoken)
            spoken = " ".join(spoken.split())
            if any(c.isalnum() for c in spoken):
                mood = "excited" if self.mood == "neutral" and spoken.endswith("!") else self.mood
                yield spoken, mood


class TagHider:
    """Prints streamed text without the mood and [listen] tags, which can arrive split across deltas."""

    def __init__(self) -> None:
        self.pending = ""

    def feed(self, text: str) -> str:
        self.pending += text
        out = ""
        while self.pending:
            start = self.pending.find("[")
            if start < 0:
                out, self.pending = out + self.pending, ""
            elif start > 0:
                out, self.pending = out + self.pending[:start], self.pending[start:]
            elif m := HIDDEN_TAG.match(self.pending):
                self.pending = self.pending[m.end() :]
            elif "]" in self.pending or len(self.pending) > 12:
                out, self.pending = out + "[", self.pending[1:]  # not a mood tag
            else:
                break  # might still become a tag; wait for more text
        return out

    def flush(self) -> str:
        out, self.pending = self.pending, ""
        return out
