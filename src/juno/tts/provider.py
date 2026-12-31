"""Ratts' Pocket TTS engine and an optional operator-configured PCM endpoint."""

import asyncio
import concurrent.futures
import os
import threading
from collections.abc import AsyncIterator
from functools import lru_cache
from pathlib import Path
from typing import Protocol

import httpx
import numpy as np

from ..config import DEFAULT_VOICE
from .voices import Voices

RATE = 24000


class Synthesizer(Protocol):
    def stream(self, text: str, voice: str, temperature: float | None) -> AsyncIterator[bytes]:
        """Yield mono signed little-endian PCM16 at RATE. Closing cancels inference."""
        ...


class Ratts:
    """All model access, including cloning, happens on one executor thread."""

    def __init__(self, root: Path):
        self.voices = Voices(root)
        self.model = None
        self.executor = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="ratts")
        self.error = None
        self._voice = lru_cache(maxsize=4)(self._read_voice)

    def _load(self):
        if self.model is None:
            import torch
            from pocket_tts import TTSModel

            torch.set_num_threads(int(os.getenv("RATTS_THREADS", "4")))
            try:
                model = TTSModel.load_model()
                if model.sample_rate != RATE:
                    raise ValueError(f"Expected {RATE} Hz from Pocket TTS.")
            except Exception as e:
                self.error = "Pocket TTS failed to load. Check your Hugging Face connection or cache."
                raise RuntimeError(self.error) from e
            self.model = model
            self.error = None
        return self.model

    def _read_voice(self, path, modified):
        return self._load().get_state_for_audio_prompt(path)

    async def load(self):
        await asyncio.get_running_loop().run_in_executor(self.executor, self._load)

    async def clone(self, name: str, data: bytes):
        def enroll():
            self.voices.enroll(self._load(), name, data)

        await asyncio.get_running_loop().run_in_executor(self.executor, enroll)

    def _generate(self, text, voice, temperature, stop, send):
        if stop.is_set():
            return
        model = self._load()
        if voice == DEFAULT_VOICE == "alba":
            state = self._voice("alba", None)
        else:
            path = self.voices.path(voice)
            state = self._voice(path, path.stat().st_mtime_ns)
        model.temp = 0.3 if temperature is None else temperature
        for chunk in model.generate_audio_stream(state, text, stop=stop):
            if stop.is_set():
                continue  # drain the model's own worker on cancellation
            samples = chunk.detach().flatten().float().numpy()
            send((np.clip(samples, -1, 1) * 32767).astype("<i2").tobytes())

    async def stream(self, text, voice, temperature=None, *, interrupt=None):
        loop = asyncio.get_running_loop()
        stop = interrupt or threading.Event()
        disconnected = threading.Event()
        audio = asyncio.Queue(maxsize=24)

        def send(item):
            if disconnected.is_set() or (stop.is_set() and item is not None):
                return
            put = asyncio.run_coroutine_threadsafe(audio.put(item), loop)
            while not disconnected.is_set():
                try:
                    return put.result(timeout=0.1)
                except concurrent.futures.TimeoutError:
                    pass
            put.cancel()

        def generate():
            try:
                self._generate(text, voice, temperature, stop, send)
            except Exception as e:
                send(e)
            finally:
                send(None)

        worker = loop.run_in_executor(self.executor, generate)
        try:
            while (item := await audio.get()) is not None:
                if stop.is_set():
                    break
                if isinstance(item, Exception):
                    raise item
                yield item
        finally:
            disconnected.set()
            stop.set()
            worker.cancel()

    def forget(self, voice: str):
        self.voices.remove(voice)
        self._voice.cache_clear()

    async def close(self):
        await asyncio.to_thread(self.executor.shutdown, cancel_futures=True)
        self._voice.cache_clear()
        self.model = None


class External:
    """Opt-in Ratts-compatible service. Its address never comes from browser input."""

    def __init__(self, url: str):
        self.url = url.rstrip("/")

    async def names(self):
        async with httpx.AsyncClient(timeout=5) as client:
            response = await client.get(self.url + "/voices")
            response.raise_for_status()
            body = response.json()
            if body.get("sample_rate") != RATE:
                raise ValueError("External TTS must produce 24 kHz PCM.")
            return body["voices"]

    async def stream(self, text, voice, temperature=None):
        payload = dict(input=text, voice=voice, temperature=temperature, response_format="pcm")
        async with httpx.AsyncClient(timeout=60) as client:
            async with client.stream("POST", self.url + "/v1/audio/speech", json=payload) as response:
                response.raise_for_status()
                async for chunk in response.aiter_bytes(chunk_size=3840):
                    yield chunk
