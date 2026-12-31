"""Conversation endpointing, echo suppression and interruption policy from txtjrvs.

One worker owns the native sessions. Input is mono s16le, 16 kHz, 80 ms per frame.
A bounded audio backlog prevents slow devices from accumulating stale speech.
"""

import difflib
import queue
import re
import threading
import time
from collections import deque
from collections.abc import Callable
from contextlib import ExitStack

import numpy as np

from .catalog import Store
from .recognition import Engines

SR = 16000
FRAME = 1280  # 80 ms, the browser's frame size
PREROLL_FRAMES = 6  # 0.48 s from before the VAD noticed speech, so the first word isn't clipped
START_RUN = 3  # voiced frames in a row (0.24 s) that start an utterance
MAX_TURN_SECONDS = 60.0
HARD_SILENCE = 2.5  # whatever the models think, this much silence ends the turn
FIRST_CHECK = 0.25  # silence before Smart Turn is asked
CALL_PAUSE = 4.0  # after a bare "hey Juno", how long to wait for the rest
ECHO_TAIL = 0.6  # Juno's voice still reaches the mic this long after its audio stops (latency, the room)
ECHO_LOOKBACK = 15.0  # a sentence Juno started this long before an utterance may still be playing in it
CUT_IN_CHECK = 8  # frames (0.64 s) between looks for someone cutting in while Juno talks
CUT_IN_WINDOW = 2.5  # seconds of audio each look reads

# "Juno" as speech recognition may spell it (Juno, Juneau, Junot, June O), but not "June" or "Bruno".
WAKE_WORD = re.compile(r"\b(?:juno|juneau|junot|june\s?o)\b", re.IGNORECASE)
GREETING = r"(?:^a(?=\s+juno[,.!?])|\b(?:hey|hi|hello|okay|ok|oh|yo|oi))\W+"
# Calling Juno: "hey Juno ...", "Juno, ..." or "..., Juno?". Talk *about* Juno ("Juno was a great
# film", "the Juno probe") doesn't count.
CALLED = re.compile(
    GREETING
    + WAKE_WORD.pattern
    + r"|^\W*"
    + WAKE_WORD.pattern
    + r"\s*[,.!?]|[,.]\s*"
    + WAKE_WORD.pattern
    + r"\W*$",
    re.IGNORECASE,
)
# The call is cut from what Juno receives, with anything said before it.
LEADING_CALL = re.compile(
    r"^.{0,80}?" + GREETING + WAKE_WORD.pattern + r"[\s,.!?]*|^\W*" + WAKE_WORD.pattern + r"\s*[,.!?]+\s*",
    re.IGNORECASE | re.DOTALL,
)
TRAILING_CALL = re.compile(r"[,\s]+" + WAKE_WORD.pattern + r"(\W*)$", re.IGNORECASE)
STOP_PHRASE = re.compile(
    r"\bthat(?:\s+will|\s*'?ll)\s+be\s+(?:all\s+|it\s+)?for\s+now\b[\s,.!?]*", re.IGNORECASE
)
_STOPS = (
    r"stop|wait|hold on|hang on|enough|that's enough|quiet|be quiet|shush|shut up|cancel|never ?mind|pause"
)
# Said over Juno, any of these cuts in at once; said on its own, it only stops Juno.
STOP_WORD = re.compile(r"\b(?:" + _STOPS + r")\b", re.IGNORECASE)
STOP_ONLY = re.compile(
    r"^\W*(?:(?:hey|okay|ok|oh|no|juno|please)\W+)*(?:"
    + _STOPS
    + r")(?:\W+(?:"
    + _STOPS
    + r"|stops|juno|please|it|now|talking|there|a sec(?:ond)?|a moment))*\W*$",
    re.IGNORECASE,
)
# A turn ending on one of these is almost certainly a pause mid-thought.
TRAILING = re.compile(
    r"\b(?:and|but|so|or|because|cause|um+|uh+|er+|like|the|a|an|to|of|with|for|if|then|which|that)\W*$",
    re.IGNORECASE,
)
_NON_WORD = re.compile(r"[^a-z0-9']+")


# ── Smart Turn input: Whisper log-mel features, in numpy (matches transformers' WhisperFeatureExtractor) ──


def _mel_filters(n_fft: int = 400, n_mels: int = 80) -> np.ndarray:
    def hz_to_mel(f):
        f = np.asarray(f, dtype=np.float64)
        return np.where(f >= 1000, 15 + np.log(np.maximum(f, 1e-10) / 1000) / (np.log(6.4) / 27), 3 * f / 200)

    def mel_to_hz(m):
        m = np.asarray(m, dtype=np.float64)
        return np.where(m >= 15, 1000 * np.exp(np.log(6.4) / 27 * (m - 15)), 200 * m / 3)

    fft_freqs = np.linspace(0, SR / 2, n_fft // 2 + 1)
    pts = mel_to_hz(np.linspace(hz_to_mel(0.0), hz_to_mel(8000.0), n_mels + 2))
    ramps = pts[:, None] - fft_freqs[None, :]
    fdiff = np.diff(pts)
    weights = np.maximum(0, np.minimum(-ramps[:-2] / fdiff[:-1, None], ramps[2:] / fdiff[1:, None]))
    return weights * (2 / (pts[2:] - pts[:-2]))[:, None]


_MEL = _mel_filters()
_WINDOW = np.hanning(401)[:-1]


def turn_features(audio: np.ndarray, seconds: int = 8) -> np.ndarray:
    """The last 8 s of audio, zero-padded at the front, as Smart Turn's (1, 80, 800) input."""
    n = seconds * SR
    audio = np.asarray(audio, dtype=np.float32)[-n:]
    audio = np.pad(audio, (n - len(audio), 0))
    audio = (audio - audio.mean()) / np.sqrt(audio.var() + 1e-7)
    frames = np.lib.stride_tricks.sliding_window_view(np.pad(audio, 200, mode="reflect"), 400)[::160]
    spec = np.abs(np.fft.rfft(frames * _WINDOW, axis=1)) ** 2
    log = np.log10(np.maximum(_MEL @ spec[:-1].T, 1e-10))
    log = np.maximum(log, log.max() - 8.0)
    return ((log + 4.0) / 4.0).astype(np.float32)[None]


# ── text ──


def _norm(token: str) -> str:
    return _NON_WORD.sub("", token.lower()).strip("'")


def words(text: str) -> list[str]:
    """The words of a transcript that count as something said; numbers don't (the recogniser writes
    "2016" where Juno said "twenty sixteen", so they never match the echo)."""
    return [w for w in map(_norm, text.split()) if w and not any(c.isdigit() for c in w)]


def strip_call(text: str) -> str:
    """Drop the call to Juno ("hey Juno," at the start, with anything before it; ", Juno?" at the end)."""
    m = LEADING_CALL.match(text)
    if m:
        text = text[m.end() :]
    return TRAILING_CALL.sub(r"\1", text)


def strip_echo(text: str, said: str) -> str:
    """Strike out of a transcript what the mic heard of Juno's own voice: runs of two or more words
    that match, in order, what Juno said (allowing for small mishearings, "whether" for "weather"),
    and a lone word Juno said right next to such a run."""
    tokens = [t for t in text.split() if _norm(t)]
    ref = [w for w in map(_norm, said.split()) if w]
    if not tokens or not ref:
        return text
    vocab = set(ref)
    heard = []
    for t in tokens:
        w = _norm(t)
        if w not in vocab and len(w) >= 4:
            w = next(iter(difflib.get_close_matches(w, vocab, n=1, cutoff=0.75)), w)
        heard.append(w)
    echo = [False] * len(tokens)
    for a, _, size in difflib.SequenceMatcher(None, heard, ref, autojunk=False).get_matching_blocks():
        if size >= 2:
            echo[a : a + size] = [True] * size
    edges = [
        i
        for i, w in enumerate(heard)
        if not echo[i] and w in vocab and ((i > 0 and echo[i - 1]) or (i + 1 < len(echo) and echo[i + 1]))
    ]
    for i in edges:
        echo[i] = True
    return " ".join(t for t, e in zip(tokens, echo, strict=True) if not e)


def new_words(text: str, said: str) -> list[str]:
    """Words of a transcript that Juno didn't say, even approximately: what's left of the echo
    after strip_echo still has Juno's words in it, misheard or out of order."""
    vocab = {w.replace("'", "") for w in map(_norm, said.split()) if w}
    new = []
    for w in (w.replace("'", "") for w in words(text)):
        if w not in vocab and not (len(w) >= 4 and difflib.get_close_matches(w, vocab, n=1, cutoff=0.7)):
            new.append(w)
    return new


def tidy(text: str) -> str:
    text = re.sub(r"\s+", " ", text).strip(" ,")
    return text[:1].upper() + text[1:]


class Ears:
    """Listen continuously while the microphone is active. Dictation stays in the draft."""

    def __init__(
        self,
        store: Store,
        model: str,
        emit: Callable[..., None],
        on_turn: Callable[[str], None],
        on_barge_in: Callable[[], None],
        on_dismiss: Callable[[], None],
    ) -> None:
        self.emit, self.on_turn, self.on_barge_in, self.on_dismiss = emit, on_turn, on_barge_in, on_dismiss
        self.store, self.model = store, model
        self.jobs: queue.Queue = queue.Queue()
        self.stopped = threading.Event()
        self.loaded = threading.Event()
        self.overrun = False
        self.state = "off"
        self.ready = threading.Event()
        self.error: str | None = None
        self.patience = 1.0
        self.mode = "all"
        self.mic_on = False
        self.worker = threading.Thread(target=self._run, daemon=True, name="ears")
        self.worker.start()

    def close(self):
        self.stopped.set()
        self.jobs.put(("close", None))
        self.worker.join()

    # ── called from other threads ──
    def feed(self, pcm: bytes) -> None:
        if len(pcm) != 2 * FRAME or not self.ready.is_set():
            return
        if self.jobs.qsize() >= 40:
            if not self.overrun:
                self.jobs.put(("discard", None))
                self.overrun = True
            return
        self.overrun = False
        self.jobs.put(("pcm", pcm))

    def mic(self, on: bool) -> None:
        self.jobs.put(("mic", on))

    def configure(self, patience: float | None = None, mode: str | None = None) -> None:
        self.jobs.put(("config", (patience, mode)))

    def reply_started(self) -> None:
        self.jobs.put(("busy", None))

    def reply_finished(self) -> None:
        self.jobs.put(("done", None))

    def reset(self):
        self.jobs.put(("reset", None))

    def juno_said(self, sentence: str) -> None:
        """Juno's voice is saying this now (timed to the audio, not the text)."""
        self.jobs.put(("said", sentence))

    def juno_speaking(self, on: bool) -> None:
        self.jobs.put(("speaking", on))

    # ── worker ──
    def _run(self):
        with ExitStack() as resources:
            try:
                engines = Engines(self.store, self.model, resources)
                self.engines = engines
                self.peek_session = engines.peek
                self.vad, self.turn, self.backend = engines.vad, engines.turn, engines.backend
            except Exception as e:
                self.error = str(e)
                self.loaded.set()
                self.emit("ears_error", text=self.error)
                return
            try:
                self._listen_loop()
            finally:
                self.ready.clear()
                self._end()

    def _listen_loop(self):
        self.ready.set()
        self.loaded.set()
        self.ring: deque[np.ndarray] = deque(maxlen=PREROLL_FRAMES)
        self.stream = None
        self.hearing = False  # an utterance is being transcribed
        self.shown = False  # ...and it's on the page (it's for Juno, and not just Juno's own voice)
        self._vad_p = 0.0
        self._vad_run = 0
        self.reply_active = False
        self.juno_on = False  # Juno's audio is playing
        self.juno_quiet_at = 0.0
        self.juno_lines: deque[tuple[float, str]] = deque(maxlen=400)  # (heard at, sentence)
        self.emit("ears_ready", backend=self.backend)
        while not self.stopped.is_set():
            kind, value = self.jobs.get()
            if kind == "close":
                break
            try:
                if kind == "pcm":
                    self._on_pcm(value)
                    continue
                now = time.monotonic()
                if kind == "reset":
                    self._end()
                    self.juno_lines.clear()
                    self.reply_active = False
                elif kind == "discard":
                    self._end()
                    self.emit("ears_error", text="Audio fell behind. Try Parakeet Compact.")
                elif kind == "mic":
                    self.mic_on = value
                    if not value:
                        self._end()
                elif kind == "config":
                    patience, mode = value
                    if patience is not None:
                        self.patience = min(1.6, max(0.6, float(patience)))
                    if mode in ("all", "dictate") and self.mode != mode:
                        self._end()
                        self.mode = mode
                elif kind == "busy":
                    self.reply_active = True
                elif kind == "done":
                    self.reply_active = False
                elif kind == "said":
                    self.juno_lines.append((now, value))
                elif kind == "speaking":
                    self.juno_on = value
                    if not value:
                        self.juno_quiet_at = now
                self._refresh()
            except Exception as e:  # one bad frame must not kill the ears
                self.emit("ears_error", text=f"{type(e).__name__}: {e}")
                self._end()
                self._refresh()

    def _refresh(self) -> None:
        """Work out the state the page shows, and tell it when that changes."""
        if not self.mic_on:
            state = "off"
        elif self.hearing and self.shown:
            state = "hearing"
        elif self.reply_active:
            state = "busy"
        else:
            state = "open"
        if state != self.state:
            self.state = state
            self.emit("ears_state", state=state, mode=self.mode)

    def _juno_audible(self, now: float) -> bool:
        return self.juno_on or now < self.juno_quiet_at + ECHO_TAIL

    def _on_pcm(self, data: bytes) -> None:
        if not self.mic_on:
            return
        pcm16 = np.frombuffer(data, dtype="<i2")
        for i in range(0, len(pcm16) - FRAME + 1, FRAME):
            frame = pcm16[i : i + FRAME].astype(np.float32) / 32768
            if self.hearing:
                self._listen(frame)
                continue
            self.ring.append(frame)
            probs = self.vad.stream_feed(frame).probs
            if probs:
                self._vad_p = max(probs)
            self._vad_run = self._vad_run + 1 if self._vad_p > 0.6 else 0
            if self._vad_run >= START_RUN:
                self._start()

    # ── an utterance ──
    def _start(self) -> None:
        frames = list(self.ring)
        self.ring.clear()
        now = time.monotonic()
        self.stream = self.engines.stream()
        self.vad.stream_reset()
        self._vad_run = 0
        self.audio: list[np.ndarray] = []
        self.pending: list[np.ndarray] = []
        self.started = now
        self.samples = 0
        self.last_voice = None  # sample position of the last voiced VAD frame
        self.last_voice_at = now
        self.turn_p: float | None = None
        self.peek: str | None = None  # the small model's text at the current pause, call removed
        self.peek_called = False
        self.text_shown = ""
        self.echo = self._juno_audible(now)  # Juno's voice is (or was) in this utterance
        self.in_reply = self.reply_active  # it overlaps a reply: talking now is talking to Juno
        self.cut_in = False
        self.cut_in_frames = 0  # frames since the last look for someone cutting in
        self.last_new: set[str] = set()  # new words in the last look
        self.hearing, self.shown = True, False
        for f in frames:
            self._listen(f, preroll=True)

    def _listen(self, frame: np.ndarray, preroll: bool = False) -> None:
        now = time.monotonic()
        self.audio.append(frame)
        self.pending.append(frame)
        self.samples += len(frame)
        if any(p > 0.5 for p in self.vad.stream_feed(frame).probs):
            self.last_voice = self.samples
            self.last_voice_at = now
        if self._juno_audible(now):
            self.echo = True
        if self.reply_active:
            self.in_reply = True
        if self.mode != "dictate" and self.in_reply and self.echo and not self.cut_in and not preroll:
            self.cut_in_frames += 1
            if self.cut_in_frames >= CUT_IN_CHECK:
                self.cut_in_frames = 0
                self._look_for_cut_in()
        if len(self.pending) >= 2:  # feed the recogniser 160 ms at a time
            self.stream.feed(np.concatenate(self.pending))
            self.pending.clear()
            t = self.stream.text()
            self._on_text(t.committed + t.tentative, t.committed)
            if not self.hearing:
                return
        if not preroll:
            self._check_turn()

    def _juno_text(self) -> str:
        """What Juno said that may be in this utterance's audio."""
        since = self.started - ECHO_LOOKBACK
        return " ".join(s for at, s in self.juno_lines if at >= since)

    def _unecho(self, text: str) -> str:
        return strip_echo(text, self._juno_text()) if self.echo else text

    def _on_text(self, full: str, committed: str) -> None:
        said = self._unecho(full)
        if self.mode == "dictate":
            if not self.shown:
                self.shown = True
                self._refresh()
            return
        if STOP_PHRASE.search(said):
            return self._finish(reason="stop phrase")
        if self.in_reply and not self.cut_in:
            # During a reply, but Juno isn't talking (still thinking): the streaming text is clean.
            if self.echo or not self._cutting_in(said):
                return
            self._cut_in(said)
        if not self.shown:
            self.shown = True
            self._refresh()
        if self.shown:
            text = strip_call(said).strip()
            if text != self.text_shown:
                self.text_shown = text
                if self.echo:
                    self.emit("ears_text", committed=text, tentative="")
                else:
                    done = len(strip_call(committed).strip())
                    self.emit("ears_text", committed=text[:done].strip(), tentative=text[done:].lstrip())

    def _cutting_in(self, said: str) -> bool:
        """said: the latest text, with Juno's own voice struck out."""
        if not self.echo:
            heard = words(said)
            return bool(heard) and (len(heard) >= 2 or bool(STOP_WORD.search(said) or WAKE_WORD.search(said)))
        new = new_words(said, self._juno_text())
        if any(WAKE_WORD.fullmatch(w) or STOP_WORD.fullmatch(w) for w in new):
            return True
        # Juno's misheard echo throws up a few odd words now and then, but not the same ones twice
        # running: three new words, two of them in the look before as well (ears-lab FINDINGS).
        last, self.last_new = self.last_new, set(new)
        return len(new) >= 3 and len(self.last_new & last) >= 2

    def _look_for_cut_in(self) -> None:
        """Juno is talking: are you talking over it? The 110m reads the last couple of seconds."""
        audio = np.concatenate(self.audio[-int(CUT_IN_WINDOW * SR / FRAME) :])
        said = self._unecho(self.peek_session.run(audio).text)
        if self._cutting_in(said):
            self._cut_in(said)

    def _cut_in(self, said: str) -> None:
        self.cut_in = True
        self.emit("ears_barge_in", heard=said)
        self.on_barge_in()
        self.shown = True
        self._refresh()

    def _heard_you(self, text: str) -> bool:
        """Juno was talking during this utterance: is what's left once the echo is struck out really you?
        Yes if you cut in, called Juno or said stop, or were still talking after Juno's voice died away.
        Otherwise it's Juno's misheard echo (or something you said over Juno that wasn't noticed)."""
        if not words(text):
            return False
        new = new_words(text, self._juno_text())
        if self.cut_in or any(WAKE_WORD.fullmatch(w) or STOP_WORD.fullmatch(w) for w in new):
            return True
        return not self.juno_on and self.last_voice_at - (self.juno_quiet_at + ECHO_TAIL) >= 0.3

    def _check_turn(self) -> None:
        seconds = self.samples / SR
        if seconds > MAX_TURN_SECONDS:
            return self._finish(reason="too long")
        if self.last_voice is None:  # the VAD started it, but nothing in it was clearly speech
            if seconds > 1.0:
                self._finish(reason="no speech")
            return
        silence = (self.samples - self.last_voice) / SR
        if silence < FIRST_CHECK:
            self.turn_p = self.peek = None  # still talking (or talking again): judge the next pause afresh
            return
        if self.turn_p is None:
            # The streaming text runs about a second behind the audio, so at a pause take a fresh look:
            # the small model transcribes the whole utterance in tens of milliseconds.
            audio = np.concatenate(self.audio)
            self.turn_p = float(self.turn.run(None, {"input_features": turn_features(audio)})[0].ravel()[0])
            peek = self._unecho(self.peek_session.run(audio[-30 * SR :]).text)
            self.peek_called = bool(CALLED.search(peek))
            self.peek = strip_call(peek).strip()
            if self.shown and self.mode != "dictate":
                self.emit("ears_turn_check", p=round(self.turn_p, 2), peek=self.peek)
            if self.mode != "dictate" and STOP_PHRASE.search(self.peek):
                return self._finish(reason="stop phrase")
        text = self.peek
        if not text.strip(" ,.!?"):
            # Nothing yet but "hey Juno" (wait for the rest), or nothing at all (a cough, Juno's echo).
            if silence >= (CALL_PAUSE if self.peek_called else 0.6):
                self._finish(reason=f"pause {silence:.2f}s")
            return
        if silence >= min(self._pause_needed(text) * self.patience, HARD_SILENCE):
            self._finish(reason=f"pause {silence:.2f}s, finished-sounding {self.turn_p:.2f}")

    def _pause_needed(self, text: str) -> float:
        """Seconds of silence that end the turn. Leans patient: the stop phrase is the quick way out."""
        text = text.rstrip()
        # The recognisers often put a full stop after anything, so only a question or exclamation
        # overrides a trailing "...so that".
        if text[-1:] not in "?!" and TRAILING.search(text):
            return 2.2  # "...so that" is a thought still going
        if self.turn_p >= 0.85:
            return 0.6 if text.endswith("?") else 0.9
        if self.turn_p >= 0.5:
            return 1.3
        return 1.8

    def _finish(self, reason: str) -> None:
        if self.pending:
            self.stream.feed(np.concatenate(self.pending))
            self.pending.clear()
        self.stream.finalize()
        t = self.stream.text()
        text = self._unecho(t.committed + t.tentative)
        if self.echo:
            # Where you spoke over Juno, the 0.6b kept Juno's words and dropped yours; the 110m kept both.
            other = self._unecho(self.peek_session.run(np.concatenate(self.audio)[-30 * SR :]).text)
            if len(words(other)) > len(words(text)):
                text = other
        self._end()
        if self.echo and not self._heard_you(text):
            return self._refresh()  # only Juno's own voice: nothing to show, nothing to keep
        if self.mode == "dictate":
            if text.strip():
                self.emit("ears_draft", text=text.strip())
            return self._refresh()
        if not words(text) and not any(c.isdigit() for c in text):
            return self._refresh()
        stop = STOP_PHRASE.search(text)
        said = tidy(strip_call(text[: stop.start()] if stop else text))
        if STOP_ONLY.match(said) or (stop and not words(said)):
            self.emit("ears_dismissed")
            self.on_dismiss()
            return self._refresh()
        if not words(said) and not any(
            c.isdigit() for c in said
        ):  # only "hey Juno": the conversation is open, go ahead
            self.emit("ears_called")
            return self._refresh()
        self.emit("ears_turn", text=said, reason=reason)
        self.reply_active = True
        self._refresh()
        self.on_turn(said)

    def _end(self) -> None:
        """Forget the utterance: its audio and text are freed, never stored."""
        if self.stream is not None:
            try:
                self.stream.reset()
            except Exception:
                pass
            self.stream = None
        self.audio, self.pending = [], []
        self.hearing = self.shown = False
        self.ring.clear()
        self.vad.stream_reset()
        self._vad_run = 0
        self._vad_p = 0.0
