import asyncio

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from juno.config import DEFAULT_VOICE, Preferences
from juno.conversation import Conversation
from juno.playback import Page
from juno.tts.provider import Ratts
from juno.web import create_app


class Agent:
    def __init__(self):
        self.requests = []

    async def respond(self, prompt, emit):
        self.requests.append(prompt)
        if prompt == "hang":
            await asyncio.Event().wait()
        if prompt == "error":
            raise RuntimeError("Agent failed")
        emit("text", "[am")
        emit("text", "used]Hello.")
        emit("boundary", "")

    async def warm(self):
        pass

    async def close(self):
        pass


class Voice:
    voices = type("Voices", (), {"names": lambda: []})

    async def stream(self, text, voice, temperature):
        assert (text, voice, temperature) == ("Hello.", DEFAULT_VOICE, 0.45)
        yield bytes(480)


@pytest.fixture
def session(home, monkeypatch):
    monkeypatch.setattr("juno.conversation.available", lambda name: True)
    monkeypatch.setattr("juno.intelligence.create", lambda *a: Agent())
    s = Conversation(home, Preferences(), {"ratts": Voice()}, lambda *a, **kw: None)
    s.page = Page()
    return s


def test_interrupt_and_repeat(session):
    async def run():
        await session.say("hang", voice=True)
        await session.stop(keep_question=True)
        await (await session.say("more", voice=True))
        assert session.agent.requests == ["hang", "hang … more"]
        assert session.transcript[-1]["text"] == "Hello.\n"
        assert session.metrics["audio_ms"] >= session.metrics["text_ms"]
        assert not session.busy and not session.speaking
        assert (await session.page.queue.get())["type"] == "begin"
        assert len(await session.page.queue.get()) == 480
        await session.close_agent()

    asyncio.run(run())


def test_stop_discards_unfinished_prompt(session):
    async def run():
        await session.say("hang")
        await session.stop()
        await (await session.say("error", voice=True))
        assert session.agent.requests == ["hang", "error"]
        assert session.transcript[-1]["role"] == "error"
        assert not session.busy
        await session.reset()
        assert not session.transcript
        await session.close_agent()

    asyncio.run(run())


def test_stop_during_audio_and_agent_switch(session):
    async def run():
        await session.say("first")
        assert (await session.page.queue.get())["type"] == "begin"
        await session.stop(keep_question=True)
        assert (await session.page.queue.get())["type"] == "stop"
        assert not session.unanswered
        await session.configure(Preferences(agent="codex"))
        assert not session.transcript
        assert Preferences.read(session.home).agent == "codex"
        await session.close_agent()

    asyncio.run(run())


def test_cancel_while_audio_queue_full(home, monkeypatch):
    async def run():
        r = Ratts(home / "voices")

        def generate(text, voice, temperature, stop, send):
            for _ in range(500):
                if stop.is_set():
                    break
                send(bytes(100))

        monkeypatch.setattr(r, "_generate", generate)
        stream = r.stream("test", DEFAULT_VOICE)
        assert await anext(stream)
        await asyncio.sleep(0.05)
        await stream.aclose()
        await asyncio.wait_for(r.close(), 2)

    asyncio.run(run())


@pytest.fixture
def client(home, monkeypatch):
    async def silent(self):
        pass

    monkeypatch.setattr(Ratts, "load", silent)
    monkeypatch.setattr("juno.intelligence.create", lambda *a: Agent())
    with TestClient(create_app(home, Preferences()), base_url="http://127.0.0.1") as c:
        yield c


def test_local_only(client):
    assert client.get("/health").status_code == 200
    assert client.get("/api/state", headers={"host": "example.com"}).status_code == 400
    assert client.post("/api/stop", headers={"Origin": "https://example.com"}).status_code == 403
    with (
        pytest.raises(WebSocketDisconnect),
        client.websocket_connect("/api/sound", headers={"Origin": "https://example.com"}),
    ):
        pass


def test_invalid_settings_preserve_active_profile(client):
    assert client.put("/api/settings", json={"asr": "compact"}).status_code == 400
    assert client.put("/api/settings", json={"voice": "nosuchvoice"}).status_code == 400
    assert client.get("/api/settings").json()["preferences"] == Preferences().model_dump()
    assert client.post("/api/voices/test", content=b"audio").status_code == 400
    assert client.post("/api/models/missing").status_code == 404
    assert client.delete(f"/api/voices/{DEFAULT_VOICE}").status_code == 400
    assert client.post("/api/say", json={"text": "  "}).status_code == 400


def test_sound_ownership(client):
    with (
        client.websocket_connect("ws://127.0.0.1/api/sound") as first,
        client.websocket_connect("ws://127.0.0.1/api/sound"),
    ):
        assert first.receive_json() == {"type": "taken"}


def test_resume_isolated_session_with_its_agent_and_timings(session):
    async def run():
        await (await session.say("First question", voice=True))
        original = session.agent
        key = session.active.id
        timing = session.metrics.copy()
        await session.configure(Preferences(agent="codex", model="test-model", effort="medium"))
        await (await session.say("Second question"))
        second = session.active.id
        with pytest.raises(ValueError, match="Session changed"):
            await session.say("Wrong target", session_id=key)
        await session.configure(
            Preferences(agent="codex", model="test-model", effort="medium", voice="sample")
        )
        await session.switch(key)
        assert session.agent is original
        assert session.transcript[0]["voice"]
        assert session.transcript[-1]["metrics"] == timing == session.metrics
        assert session.prefs == Preferences(voice="sample")
        assert Preferences.read(session.home) == session.prefs
        await (await session.say("Follow-up", session_id=key))
        assert session.agent.requests == ["First question", "Follow-up"]
        await session.switch(second)
        assert session.agent.requests == ["Second question"]
        assert session.prefs == Preferences(
            agent="codex", model="test-model", effort="medium", voice="sample"
        )
        await session.close_agent()

    asyncio.run(run())


def test_switch_stops_unfinished_turn_and_bounds_history(session):
    async def run():
        await session.say("hang")
        original = session.active.id
        await session.switch()
        assert not session.busy
        assert not session.unanswered
        assert not session.transcript
        await session.switch(original)
        assert session.transcript[-1]["role"] == "note"
        await session.switch()
        for n in range(30):
            await (await session.say(str(n)))
            await session.switch()
        assert len(session.index()) == 30
        assert session.index()[1]["title"] == "29"
        with pytest.raises(ValueError, match="no longer available"):
            await session.switch(original)
        await session.close_agent()

    asyncio.run(run())


def test_session_routes(client, monkeypatch):
    monkeypatch.setattr("juno.conversation.available", lambda name: False)

    def state():
        return client.get("/api/state").json()

    original = state()["sessions"][0]["id"]
    assert client.post("/api/sessions").is_success
    assert len(state()["sessions"]) == 1
    assert client.post("/api/say", json={"text": "one", "session_id": original}).is_success
    assert client.post("/api/sessions").is_success
    assert not state()["transcript"]
    assert client.post("/api/say", json={"text": "stale", "session_id": original}).status_code == 400
    assert client.post("/api/say", json={"text": "two"}).is_success
    second = state()["sessions"][0]["id"]
    assert client.post("/api/sessions/" + original).is_success
    assert state()["transcript"][0]["text"] == "one"
    assert client.delete("/api/sessions/" + second).is_success
    assert len(state()["sessions"]) == 1
    assert client.post("/api/sessions/" + second).status_code == 400
    assert client.delete("/api/sessions/" + original).is_success
    assert not state()["transcript"]
    assert len(state()["sessions"]) == 1
    assert client.delete("/api/sessions/" + original).status_code == 400


def test_effort_only_change(session):
    async def run():
        await (await session.say("First question"))
        key = session.active.id
        await session.configure(Preferences(effort="high"))
        assert session.active.id != key
        assert Preferences.read(session.home).effort == "high"
        await session.switch(key)
        assert session.prefs.effort == "low"
        await session.close_agent()

    asyncio.run(run())


def test_output_check(client):
    assert client.post("/api/test-sound?output=tab").status_code == 409
    with client.websocket_connect("ws://127.0.0.1/api/sound") as page:
        assert client.post("/api/test-sound?output=tab").is_success
        assert page.receive_json()["type"] == "begin"
        assert any(page.receive_bytes())
    assert client.get("/api/state").json()["transcript"] == []
