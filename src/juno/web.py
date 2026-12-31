"""Loopback-only API and browser transport."""

import asyncio
import contextlib
import io
import json
from contextlib import asynccontextmanager
from typing import Literal

import httpx
import numpy as np
import soundfile as sf
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .asr.catalog import MODELS
from .config import DEFAULT_VOICE, STATIC, Preferences
from .playback import Page, Player
from .runtime import Runtime
from .tts.provider import RATE
from .tts.voices import MAX_BYTES


class Message(BaseModel):
    text: str = Field(min_length=1, max_length=16000)
    session_id: str | None = None


class SpeechRequest(BaseModel):
    input: str = Field(min_length=1, max_length=5000)
    voice: str | None = None
    temperature: float | None = Field(default=None, ge=0.05, le=1.5)
    response_format: Literal["pcm", "wav"] = "pcm"


class LocalOnly:
    """Reject other browser origins on both transports, including WebSocket upgrades."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] in {"http", "websocket"}:
            headers = dict(scope["headers"])
            origin = headers.get(b"origin")
            if (origin and origin != b"http://" + headers.get(b"host", b"")) or headers.get(
                b"sec-fetch-site"
            ) == b"cross-site":
                if scope["type"] == "websocket":
                    return await send({"type": "websocket.close", "code": 1008})
                return await Response(status_code=403)(scope, receive, send)
        await self.app(scope, receive, send)


def create_app(home, prefs):
    rt: Runtime

    @asynccontextmanager
    async def lifespan(app):
        nonlocal rt
        app.state.runtime = rt = Runtime(home, prefs)
        rt.spawn(rt.prepare())
        try:
            yield
        finally:
            await rt.close()

    app = FastAPI(title="Juno", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.add_middleware(LocalOnly)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])

    @app.exception_handler(ValueError)
    async def invalid(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.exception_handler(httpx.HTTPError)
    async def unavailable(request, exc):
        return JSONResponse({"detail": "The configured TTS service is unavailable."}, status_code=502)

    @app.get("/")
    async def index():
        return FileResponse(
            STATIC / "index.html", headers={"Cache-Control": "no-cache", "X-Frame-Options": "DENY"}
        )

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    @app.get("/api/state")
    async def state():
        return rt.state()

    @app.get("/api/settings")
    async def settings():
        return rt.settings()

    @app.put("/api/settings")
    async def configure(body: Preferences):
        await rt.configure(body)
        return rt.settings()

    @app.post("/api/models/{key}")
    async def install(key: str):
        if key not in MODELS:
            raise HTTPException(404, "Unknown model.")
        rt.install(key)
        return rt.job

    @app.post("/api/cancel-download")
    async def cancel():
        rt.cancel_download.set()

    @app.delete("/api/models/{key}")
    async def remove(key: str):
        if key not in MODELS:
            raise HTTPException(404, "Unknown model.")
        if rt.transaction.locked() or (rt.download and not rt.download.done()):
            raise HTTPException(409, "A model operation is in progress.")
        rt.store.remove(key, rt.session.prefs.asr)
        rt.emit("settings")

    @app.get("/voices")
    async def voices():
        return dict(
            voices=rt.ratts.voices.names(),
            default=rt.session.prefs.voice if rt.session.prefs.tts == "ratts" else DEFAULT_VOICE,
            sample_rate=RATE,
            default_temperature=0.3,
        )

    @app.get("/api/external-voices")
    async def external():
        if "external" not in rt.providers:
            raise ValueError("No external service configured.")
        return await rt.providers["external"].names()

    @app.post("/api/voices/{name}")
    async def clone(name: str, request: Request):
        if request.headers.get("x-voice-consent") != "yes":
            raise ValueError("Confirm permission to clone this voice.")
        if rt.enrolling or rt.session.busy or rt.synthesis.locked():
            raise HTTPException(409, "Finish the current speech operation first.")
        rt.ratts.voices.path(name)
        rt.enrolling = True
        try:
            data = bytearray()
            async for block in request.stream():
                if len(data) + len(block) > MAX_BYTES:
                    raise HTTPException(413, "Recording exceeds 16 MiB.")
                data.extend(block)
            await rt.ratts.clone(name, bytes(data))
        except RuntimeError as e:
            raise HTTPException(
                503, "Voice enrollment failed. Check Pocket TTS access and the recording."
            ) from e
        finally:
            rt.enrolling = False
        rt.emit("settings")
        return await voices()

    @app.delete("/api/voices/{name}")
    async def delete_voice(name: str):
        async with rt.transaction:
            s = rt.session
            if (
                s.busy
                or rt.enrolling
                or rt.synthesis.locked()
                or (s.prefs.tts == "ratts" and name == s.prefs.voice)
            ):
                raise ValueError("Finish playback and switch to another voice before deleting.")
            rt.ratts.forget(name)
            rt.emit("settings")

    @app.post("/v1/audio/speech")
    async def speech(body: SpeechRequest):
        voice = body.voice or (await voices())["default"]
        if voice not in rt.ratts.voices.names():
            raise HTTPException(404, "Unknown voice.")
        if rt.synthesis.locked() or rt.enrolling or rt.session.busy:
            raise HTTPException(409, "Finish the current reply first.")
        if not body.input.strip():
            raise ValueError("Provide text to synthesize.")
        try:
            await rt.ratts.load()
        except RuntimeError as e:
            raise HTTPException(503, str(e)) from e

        async def stream():
            async with rt.synthesis:
                rt.preview_stop.clear()
                async with contextlib.aclosing(
                    rt.ratts.stream(body.input, voice, body.temperature, interrupt=rt.preview_stop)
                ) as chunks:
                    async for pcm in chunks:
                        yield pcm

        headers = {"X-Sample-Rate": str(RATE), "Cache-Control": "no-store"}
        if body.response_format == "pcm":
            return StreamingResponse(stream(), media_type="audio/pcm", headers=headers)
        data = b"".join([chunk async for chunk in stream()])
        buf = io.BytesIO()
        sf.write(buf, np.frombuffer(data, dtype="<i2"), RATE, format="WAV", subtype="PCM_16")
        return Response(buf.getvalue(), media_type="audio/wav", headers=headers)

    @app.post("/api/test-sound")
    async def test_sound(output: Literal["tab", "speakers"]):
        if rt.session.busy or rt.mic or rt.synthesis.locked():
            raise HTTPException(409, "Mute the microphone and finish playback first.")
        page = rt.session.page if output == "tab" else None
        if output == "tab" and not page:
            raise HTTPException(409, "Tab audio is reconnecting. Try again.")
        # A short, gently faded tone exercises the same output path as a spoken reply.
        t = np.arange(RATE // 3) / RATE
        pcm = (4000 * np.sin(2 * np.pi * 540 * t) * np.hanning(len(t))).astype("<i2")
        async with rt.synthesis, Player(page, lambda *a, **kw: None) as player:
            await player.write(pcm.tobytes())
        return {"ok": True}

    @app.post("/api/say")
    async def say(body: Message):
        if not body.text.strip():
            raise ValueError("Empty prompt.")
        await rt.session.say(body.text.strip(), session_id=body.session_id)
        return {"ok": True}

    @app.post("/api/stop")
    @app.post("/stop")
    async def stop():
        rt.preview_stop.set()
        await rt.session.stop()
        return {"stopped": True}

    @app.post("/api/reset")
    async def reset():
        await rt.session.reset()
        return {"ok": True}

    @app.post("/api/sessions")
    async def new_session():
        async with rt.transaction:
            await rt.session.switch()
        return {"ok": True}

    @app.post("/api/sessions/{key}")
    async def resume_session(key: str):
        async with rt.transaction:
            await rt.session.switch(key)
        return {"ok": True}

    @app.delete("/api/sessions/{key}")
    async def delete_session(key: str):
        async with rt.transaction:
            await rt.session.delete(key)
        return {"ok": True}

    @app.post("/api/warm")
    async def warm():
        rt.session.warm()
        return {"ok": True}

    @app.get("/api/events")
    async def events(request: Request):
        async def stream():
            q = asyncio.Queue(maxsize=512)
            rt.clients.add(q)
            try:
                yield "data: " + json.dumps({"type": "hello", "state": rt.state()}) + "\n\n"
                while not await request.is_disconnected():
                    try:
                        payload = await asyncio.wait_for(q.get(), timeout=15)
                        if payload is None:
                            break
                        yield f"data: {payload}\n\n"
                    except TimeoutError:
                        yield ": keepalive\n\n"
            finally:
                rt.clients.discard(q)

        return StreamingResponse(
            stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"}
        )

    @app.websocket("/api/ears")
    async def mic(ws: WebSocket):
        await ws.accept()
        try:
            try:
                await rt.listen(ws)
            except ValueError as e:
                rt.emit("ears_error", text=str(e))
                await ws.close(4001, reason="Check speech recognition in Settings.")
                return
            # The browser may have connected several seconds before the ASR worker loaded.
            await ws.send_json({"type": "ready"})
            while rt.mic is ws:
                msg = await ws.receive()
                if msg["type"] == "websocket.disconnect" or rt.mic is not ws:
                    break
                if audio := msg.get("bytes"):
                    rt.session.ears.feed(audio)
                elif msg.get("text"):
                    with contextlib.suppress(ValueError, TypeError, AttributeError):
                        d = json.loads(msg["text"])
                        rt.mic_settings = {key: d.get(key) for key in ("mode", "patience")}
                        rt.session.ears.configure(**rt.mic_settings)
        except WebSocketDisconnect:
            pass
        finally:
            if rt.mic is ws:
                rt.mic = None
                rt.session.ears.mic(False)
                rt.schedule_unload()

    @app.websocket("/api/sound")
    async def sound(ws: WebSocket):
        await ws.accept()
        page = Page()
        if rt.session.page:
            rt.session.page.stop("taken")
        rt.session.page = page

        async def pump():
            while True:
                item = await page.queue.get()
                if isinstance(item, bytes):
                    await ws.send_bytes(item)
                else:
                    await ws.send_json(item)
                    if item["type"] == "taken":
                        return

        sender = asyncio.create_task(pump())
        try:
            while (await ws.receive())["type"] != "websocket.disconnect":
                pass
        except WebSocketDisconnect:
            pass
        finally:
            page.alive = False
            sender.cancel()
            with contextlib.suppress(asyncio.CancelledError, WebSocketDisconnect, RuntimeError):
                await sender
            if rt.session.page is page:
                rt.session.page = None

    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    return app
