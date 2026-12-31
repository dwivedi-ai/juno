"""Single-writer conversation. Agent completion and playback completion are distinct."""

import asyncio
import contextlib
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

from . import intelligence
from .config import Preferences, available, pronunciations
from .playback import Player
from .tts.provider import Synthesizer
from .tts.speech import MOODS, Speech, TagHider


@dataclass
class Session:
    """A parked session holds adapter context, never a running subprocess."""

    agent: intelligence.Agent
    provider: str
    model: str
    effort: str
    id: str = field(default_factory=lambda: uuid4().hex)
    title: str = ""
    voice: bool = False
    updated: float = field(default_factory=time.time)
    transcript: deque = field(default_factory=lambda: deque(maxlen=400))
    metrics: dict = field(default_factory=dict)

    def summary(self):
        return dict(
            id=self.id,
            title=self.title,
            voice=self.voice,
            updated=self.updated,
            agent=self.provider,
            model=self.model,
            effort=self.effort,
        )


class Conversation:
    def __init__(self, home: Path, prefs: Preferences, providers: dict[str, Synthesizer], publish):
        self.home, self.prefs, self.providers = home, prefs, providers
        self.publish = publish
        self.active = self._new(prefs)
        self.parked: OrderedDict[str, Session] = OrderedDict()
        self.words = pronunciations(home)
        self.ears = self.page = None
        self.lock = asyncio.Lock()
        self.current = self.warming = self.unanswered = None
        self.speaking = False
        self.mood = "neutral"

    def _new(self, prefs):
        return Session(intelligence.create(self.home, prefs), prefs.agent, prefs.model, prefs.effort)

    def index(self):
        return [self.active.summary(), *(s.summary() for s in reversed(self.parked.values()))]

    @property
    def agent(self):
        return self.active.agent

    @property
    def transcript(self):
        return self.active.transcript

    @property
    def metrics(self):
        return self.active.metrics

    @property
    def busy(self):
        return self.current is not None and not self.current.done()

    def emit(self, kind, **data):
        if kind == "saying":
            if self.ears:
                self.ears.juno_said(data["text"])
        elif kind == "speaking":
            if data["on"] == self.speaking:
                return
            self.speaking = data["on"]
            if self.ears:
                self.ears.juno_speaking(self.speaking)
        elif kind == "mood":
            self.mood = data["mood"]
        elif kind == "text":
            if not self.transcript or self.transcript[-1]["role"] != "juno":
                self.transcript.append(dict(role="juno", text=""))
            self.transcript[-1]["text"] += data["text"]
        elif kind == "turn_start":
            if not self.active.title:
                self.active.title = " ".join(data["text"].split())[:100]
            self.active.voice |= data["voice"]
            self.active.updated = data["time"]
            self.transcript.append(dict(role="user", **data))
        elif kind == "turn_end":
            for item in reversed(self.transcript):
                if item["role"] == "user":
                    break
                if item["role"] == "juno":
                    item["metrics"] = self.metrics
                    break
        elif kind in ("error", "tool"):
            self.transcript.append(dict(role=kind, **data))
        elif kind == "interrupted":
            self.transcript.append(dict(role="note", text="interrupted"))
        self.publish(kind, **data)

    def warm(self):
        if self.busy or self.lock.locked() or (self.warming and not self.warming.done()):
            return
        if available(self.prefs.agent):
            self.warming = asyncio.create_task(self._warm())

    async def _warm(self):
        # The next real request reports any actionable error.
        with contextlib.suppress(Exception):
            before = getattr(self.agent, "resolved_model", None)
            await self.agent.warm()
            if before != getattr(self.agent, "resolved_model", None):
                self.emit("settings")

    async def _stop(self, keep_question=False):
        if self.busy:
            self.current.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.current
        if not keep_question:
            self.unanswered = None

    async def stop(self, keep_question=False):
        async with self.lock:
            await self._stop(keep_question)

    async def close_agent(self):
        await self._stop()
        if self.warming:
            await self.warming
            self.warming = None
        await self.agent.close()

    async def _activate(self, target, prefs, *, discard=False):
        # Called with the conversation lock. Never carry pending speech across sessions.
        await self.close_agent()
        self.parked.pop(target.id, None)
        if self.transcript and not discard:
            self.parked[self.active.id] = self.active
            if len(self.parked) > 29:
                self.parked.popitem(last=False)
        self.active, self.prefs = target, prefs
        if self.ears:
            self.ears.reset()
        self.emit("reset")

    async def reset(self):
        async with self.lock:
            await self._activate(self._new(self.prefs), self.prefs, discard=True)
        self.warm()

    async def switch(self, key=None):
        async with self.lock:
            if key == self.active.id or (key is None and not self.transcript):
                return
            target = self._new(self.prefs) if key is None else self.parked.get(key)
            if target is None:
                raise ValueError("Session no longer available.")
            prefs = self.prefs.model_copy(
                update={"agent": target.provider, "model": target.model, "effort": target.effort}
            )
            changed = prefs != self.prefs
            if changed:
                prefs.save(self.home)
            await self._activate(target, prefs)
            if changed:
                self.emit("settings")
        self.warm()

    async def delete(self, key):
        async with self.lock:
            if key != self.active.id:
                if not self.parked.pop(key, None):
                    raise ValueError("Session no longer available.")
                self.emit("sessions", sessions=self.index())
                return
            await self._activate(self._new(self.prefs), self.prefs, discard=True)
        self.warm()

    async def configure(self, prefs):
        async with self.lock:
            if self.busy:
                raise ValueError("Stop the current reply before switching.")
            changed = (prefs.agent, prefs.model, prefs.effort) != (
                self.prefs.agent,
                self.prefs.model,
                self.prefs.effort,
            )
            target = self._new(prefs) if changed else self.active
            prefs.save(self.home)
            if changed:
                await self._activate(target, prefs)
            else:
                self.prefs = prefs
            self.emit("settings")
        if changed:
            self.warm()

    async def say(self, text, voice=False, *, session_id=None):
        async with self.lock:
            if session_id is not None and session_id != self.active.id:
                raise ValueError("Session changed. Check the selected conversation before sending.")
            await self._stop(keep_question=voice)
            prompt = text
            if self.unanswered and time.monotonic() - self.unanswered[1] < 60:
                prompt = f"{self.unanswered[0]} … {text}"[-16000:]
            self.unanswered = None
            self.current = asyncio.create_task(self._turn(text, prompt, voice))
            await asyncio.sleep(0)  # enter the task's cleanup region before a stop can arrive
            return self.current

    async def _play(self, sentences, clock):
        try:
            provider = self.providers.get(self.prefs.tts)
            if provider is None:
                raise ValueError("Set JUNO_TTS_URL or select Ratts in Settings.")
            async with Player(self.page, self.emit) as player:
                while (next_line := await sentences.get()) is not None:
                    text, mood = next_line
                    voice = self.prefs.voice
                    variant = f"{voice}_{mood}"
                    if self.prefs.tts == "ratts" and variant in provider.voices.names():
                        voice = variant
                    chunks = provider.stream(text, voice, MOODS[mood]["temperature"])
                    async with contextlib.aclosing(chunks):
                        first = True
                        async for pcm in chunks:
                            self.metrics.setdefault("audio_ms", clock())
                            await player.write(pcm, text if first else None, mood)
                            first = False
        except Exception as e:
            self.emit("error", text=f"Audio unavailable. {e}")

    async def _turn(self, text, prompt, voice):
        start = time.monotonic()

        def clock():
            return round((time.monotonic() - start) * 1000)

        self.active.metrics = {}
        self.emit("turn_start", text=text, voice=voice, time=time.time())
        if self.ears:
            self.ears.reply_started()
        speech, screen = Speech(self.words), TagHider()
        sentences = asyncio.Queue(maxsize=256)
        playback = None
        complete = False
        spoken = False

        def enqueue(line):
            nonlocal spoken, playback
            if playback is None:
                playback = asyncio.create_task(self._play(sentences, clock))
            if not playback.done():
                if sentences.qsize() >= sentences.maxsize - 1:
                    raise ValueError("Reply too long for speech. Ask for a shorter answer.")
                sentences.put_nowait(line)
            spoken = True

        def receive(kind, value):
            if kind == "tool":
                self.emit("tool", name=value, text="")
                if not spoken:
                    enqueue(("One moment.", "neutral"))
                return
            flush = kind == "boundary"
            if value:
                self.metrics.setdefault("text_ms", clock())
            visible = screen.flush() if flush else screen.feed(value)
            if visible:
                self.emit("text", text=visible)
            for line in speech.feed(value, flush=flush):
                enqueue(line)
            if (
                flush
                and self.transcript[-1]["role"] == "juno"
                and not self.transcript[-1]["text"].endswith("\n")
            ):
                self.emit("text", text="\n")

        try:
            if not available(self.prefs.agent):
                raise ValueError(
                    f"Install {self.prefs.agent} and sign in, or select a different agent in Settings."
                )
            if self.warming:
                await asyncio.shield(self.warming)
            async with asyncio.timeout(600):
                await self.agent.respond(prompt, receive)
            complete = True
            receive("boundary", "")
            if "text_ms" not in self.metrics:
                raise RuntimeError("The agent finished without a text reply.")
            self.emit("reply_done")
            if playback and not playback.done():
                sentences.put_nowait(None)
                await playback
        except asyncio.CancelledError:
            if not complete:
                self.unanswered = prompt, time.monotonic()
            self.emit("interrupted")
        except Exception as e:
            self.emit("error", text=str(e)[:500] or type(e).__name__)
        finally:
            if playback and not playback.done():
                playback.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await playback
            self.mood = "neutral"
            self.metrics["total_ms"] = clock()
            self.emit("turn_end", metrics=self.metrics)
            if self.ears:
                self.ears.reply_finished()
            if complete:
                asyncio.get_running_loop().call_soon(self.warm)
