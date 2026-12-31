"""Pace synthesis against audible time, with at most one second scheduled ahead."""

import asyncio
import contextlib
import os
import shutil

import numpy as np

from .tts.provider import RATE


class Page:
    def __init__(self):
        self.queue = asyncio.Queue(maxsize=80)
        self.alive = True

    def send(self, value):
        if not self.alive:
            raise BrokenPipeError("Playback tab closed.")
        if self.queue.full():
            self.stop("taken")
            raise BrokenPipeError("Playback tab stopped responding.")
        self.queue.put_nowait(value)

    def stop(self, kind="stop"):
        while not self.queue.empty():
            self.queue.get_nowait()
        self.queue.put_nowait({"type": kind})
        if kind == "taken":
            self.alive = False


class Player:
    def __init__(self, page: Page | None, emit):
        self.page = page
        self.emit = emit
        self.proc = None
        self.loop = asyncio.get_running_loop()
        self.end = 0
        self.pending = set()
        self.quiet = None
        self.latency = 0.05 if page else float(os.getenv("JUNO_AUDIO_LATENCY", "0.12"))

    async def __aenter__(self):
        if self.page:
            self.page.send({"type": "begin", "rate": RATE})
        else:
            if shutil.which("pw-cat"):
                cmd = [
                    "pw-cat",
                    "--playback",
                    "--raw",
                    "--format",
                    "s16",
                    "--rate",
                    str(RATE),
                    "--channels",
                    "1",
                    "-",
                ]
            elif shutil.which("ffplay"):
                cmd = [
                    "ffplay",
                    "-autoexit",
                    "-nodisp",
                    "-loglevel",
                    "error",
                    "-f",
                    "s16le",
                    "-ar",
                    str(RATE),
                    "-i",
                    "-",
                ]
            else:
                raise ValueError("Click the page to enable tab audio or install pw-cat or ffplay.")
            self.proc = await asyncio.create_subprocess_exec(*cmd, stdin=asyncio.subprocess.PIPE)
        return self

    async def write(self, pcm, sentence=None, mood=None):
        if self.page:
            self.page.send(pcm)
        else:
            self.proc.stdin.write(pcm)
            await self.proc.stdin.drain()
        start = max(self.loop.time(), self.end)
        self.end = start + len(pcm) / (2 * RATE)
        samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32)
        level = float(np.sqrt(np.mean(samples**2)) / 32768)

        def audible():
            self.pending.discard(handle)
            if sentence:
                self.emit("saying", text=sentence)
                self.emit("mood", mood=mood)
            self.emit("speaking", on=True)
            self.emit("level", v=round(level, 4))

        handle = self.loop.call_at(start + self.latency, audible)
        self.pending.add(handle)
        if self.quiet:
            self.quiet.cancel()
        self.quiet = self.loop.call_at(self.end + self.latency + 0.1, lambda: self.emit("speaking", on=False))
        if self.end > self.loop.time() + 1:
            await asyncio.sleep(self.end - self.loop.time() - 1)

    async def __aexit__(self, exc, val, tb):
        finished = False
        try:
            if not exc:
                if self.proc:
                    self.proc.stdin.close()
                    await asyncio.wait_for(self.proc.wait(), 8)
                    if self.proc.returncode:
                        raise RuntimeError("Playback failed. Enable sound in this tab.")
                await asyncio.sleep(max(0, self.end + self.latency - self.loop.time()))
                finished = True
        finally:
            for handle in self.pending:
                handle.cancel()
            if self.quiet:
                self.quiet.cancel()
            self.emit("speaking", on=False)
            if not finished:
                if self.page and self.page.alive:
                    self.page.stop()
                if self.proc and self.proc.returncode is None:
                    with contextlib.suppress(ProcessLookupError):
                        self.proc.kill()
                    await self.proc.wait()
