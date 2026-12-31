"""Application lifetime, single-user media ownership and background installs."""

import asyncio
import contextlib
import json
import logging
import os
import threading

from .asr.catalog import MODELS, Store
from .asr.ears import Ears
from .config import DEFAULT_VOICE, Preferences, available
from .conversation import Conversation
from .intelligence.codex import model_choices
from .tts.provider import External, Ratts


class Runtime:
    def __init__(self, home, prefs: Preferences):
        self.home = home
        self.store = Store(home / "models")
        self.ratts = Ratts(home / "voices")
        self.providers = {"ratts": self.ratts}
        if url := os.getenv("JUNO_TTS_URL"):
            self.providers["external"] = External(url)
        self.agent_models = {"claude": ["haiku", "sonnet", "opus"], "codex": model_choices()}
        self.clients = set()
        self.session = Conversation(home, prefs, self.providers, self.emit)
        self.loop = asyncio.get_running_loop()
        self.mic = None
        self.mic_settings = {}
        self.transaction = asyncio.Lock()
        self.tasks = set()
        self.download = None
        self.job = None
        self.cancel_download = threading.Event()
        self.loading = False
        self.closed = False
        self.enabled = os.getenv("JUNO_EARS", "1") != "0"
        self.ear_error = None
        self.enrolling = False
        self.synthesis = asyncio.Lock()
        self.preview_stop = threading.Event()
        self.unload_timer = None

    def spawn(self, coro):
        task = asyncio.create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task

    def emit(self, kind, **data):
        if kind == "turn_start":
            self.preview_stop.set()
            data["sessions"] = self.session.index()
        elif kind == "reset":
            data["state"] = self.state()
        payload = json.dumps({"type": kind, **data})
        for queue in list(self.clients):
            if queue.full():
                # Drop a slow subscriber. EventSource reconnects with a fresh snapshot.
                self.clients.remove(queue)
                queue.get_nowait()
                queue.put_nowait(None)
            else:
                queue.put_nowait(payload)

    async def prepare(self):
        if self.session.prefs.tts == "ratts":
            try:
                await self.ratts.load()
            except Exception:
                logging.exception("Could not preload Pocket TTS")
            self.emit("settings")

    def state(self):
        s, ears = self.session, self.session.ears
        return dict(
            busy=s.busy,
            speaking=s.speaking,
            mood=s.mood,
            sessions=s.index(),
            transcript=list(s.transcript),
            metrics=s.metrics,
            preferences=s.prefs.model_dump(),
            ears=dict(
                enabled=self.enabled,
                ready=bool(ears and ears.ready.is_set()),
                state=ears.state if ears else "off",
                error=self.ear_error,
                mode=ears.mode if ears else "all",
                backend=getattr(ears, "backend", None),
            ),
        )

    def settings(self):
        return dict(
            preferences=self.session.prefs.model_dump(),
            models=[self.store.describe(k) for k in MODELS],
            agent_models=self.agent_models,
            active_model=getattr(self.session.agent, "resolved_model", None)
            or self.session.prefs.model
            or ("haiku" if self.session.prefs.agent == "claude" else "CLI default"),
            agents={a: available(a) for a in ("claude", "codex")},
            providers=list(self.providers),
            voices=self.ratts.voices.names(),
            builtin_voice=DEFAULT_VOICE,
            job=self.job,
            loading=self.loading,
            cloning=self.ratts.model.has_voice_cloning if self.ratts.model else None,
            audio_error=self.ratts.error,
            enabled=self.enabled,
            ears_error=self.ear_error,
            workspace=bool(os.getenv("JUNO_WORKSPACE")),
            tools=os.getenv("JUNO_TOOLS", ""),
            codex_write=bool(os.getenv("JUNO_WORKSPACE") and os.getenv("JUNO_CODEX_WRITE") == "1"),
        )

    async def _new_ears(self, key):
        """Start a candidate privately. Old worker remains usable until commit."""

        def dispatch(kind, data):
            if self.closed or ears is not self.session.ears:
                return
            if kind == "ears_draft":
                if self.mic and self.mic_settings.get("mode") == "dictate":
                    self.spawn(self._draft(self.mic, data["text"]))
                return
            self.emit(kind, **data)
            if kind == "ears_state" and data.get("mode") != "dictate" and data["state"] == "hearing":
                self.session.warm()

        def on_action(action, *args):
            if (
                not self.closed
                and ears is self.session.ears
                and self.mic is not None
                and self.mic_settings.get("mode") != "dictate"
            ):
                self.spawn(action(*args))

        def action(func, *args):
            self.loop.call_soon_threadsafe(on_action, func, *args)

        self.loading = True
        ears = Ears(
            self.store,
            key,
            lambda kind, **kw: self.loop.call_soon_threadsafe(dispatch, kind, kw),
            lambda text: action(self.session.say, text, True),
            lambda: action(self.session.stop, True),
            lambda: action(self.session.stop),
        )
        try:
            await asyncio.to_thread(ears.loaded.wait)
            if ears.error:
                raise ValueError(ears.error)
            return ears
        except BaseException:
            await asyncio.to_thread(ears.close)
            raise
        finally:
            self.loading = False

    async def _draft(self, socket, text):
        with contextlib.suppress(RuntimeError, OSError):
            await socket.send_json({"type": "draft", "text": text})

    def schedule_unload(self):
        if self.unload_timer:
            self.unload_timer.cancel()
        if not self.closed:
            self.unload_timer = self.loop.call_later(90, lambda: self.spawn(self._unload()))

    async def _unload(self):
        async with self.transaction:
            if not self.mic and self.session.ears:
                old, self.session.ears = self.session.ears, None
                await asyncio.to_thread(old.close)

    async def listen(self, socket):
        async with self.transaction:
            if not self.enabled:
                raise ValueError("Microphone disabled by JUNO_EARS.")
            if not self.session.ears:
                try:
                    self.session.ears = await self._new_ears(self.session.prefs.asr)
                    self.ear_error = None
                except ValueError as e:
                    self.ear_error = str(e)
                    raise
                if self.session.busy:
                    self.session.ears.reply_started()
            if self.unload_timer:
                self.unload_timer.cancel()
            previous, self.mic = self.mic, socket
            self.mic_settings = {}
            if previous:
                self.session.ears.mic(False)
                with contextlib.suppress(RuntimeError):
                    await previous.close(code=4000, reason="Another tab took the microphone.")
            self.session.ears.configure(mode="all")
            self.session.ears.mic(True)
            self.emit("ears_ready", backend=self.session.ears.backend)

    async def configure(self, prefs):
        async with self.transaction:
            if self.session.busy:
                raise ValueError("Stop the current reply before switching.")
            if prefs.tts not in self.providers:
                raise ValueError("Configure JUNO_TTS_URL first.")
            names = (
                self.ratts.voices.names() if prefs.tts == "ratts" else await self.providers[prefs.tts].names()
            )
            if prefs.voice not in names:
                raise ValueError("Choose a voice installed for this provider.")
            old = self.session.ears
            candidate = None
            if prefs.asr != self.session.prefs.asr:
                if self.download and not self.download.done():
                    raise ValueError("Wait for the download to finish.")
                candidate = await self._new_ears(prefs.asr)
            try:
                await self.session.configure(prefs)
            except BaseException:
                if candidate:
                    await asyncio.to_thread(candidate.close)
                raise
            if candidate:
                self.session.ears = candidate
                self.ear_error = None
                if self.mic:
                    candidate.configure(**self.mic_settings)
                    candidate.mic(True)
                else:
                    self.schedule_unload()
                if old:
                    await asyncio.to_thread(old.close)
                self.emit("ears_ready", backend=candidate.backend)

    def install(self, key):
        if self.transaction.locked() or (self.download and not self.download.done()):
            raise ValueError("A model operation is already running.")
        self.cancel_download.clear()
        self.job = dict(id=key, status="downloading", received=0, total=0)
        self.download = self.spawn(self._install(key))

    async def _install(self, key):
        def progress(done, total):
            self.loop.call_soon_threadsafe(self.job.update, {"received": done, "total": total})

        try:
            await asyncio.to_thread(self.store.install, key, progress, self.cancel_download)
            self.job["status"] = "cancelled" if self.cancel_download.is_set() else "installed"
            if self.job["status"] == "installed" and key == self.session.prefs.asr:
                self.ear_error = None
        except Exception as e:
            self.job.update(
                status="failed",
                error=f"{type(e).__name__}. Check the connection and free disk space, then retry.",
            )
        finally:
            self.emit("settings")

    async def close(self):
        self.closed = True
        if self.unload_timer:
            self.unload_timer.cancel()
        self.preview_stop.set()
        self.cancel_download.set()
        if self.session.ears:
            await asyncio.to_thread(self.session.ears.close)
        await asyncio.gather(*self.tasks, return_exceptions=True)
        await self.session.close_agent()
        await self.ratts.close()
