"""Protocol tests use subprocesses with no network or user account."""

import asyncio
import textwrap

import pytest

from juno.config import Preferences
from juno.intelligence import create


def stub(home, monkeypatch, name, code):
    executable = home / ("fake-" + name)
    executable.write_text("#!/usr/bin/env python3\n" + textwrap.dedent(code))
    executable.chmod(0o700)
    monkeypatch.setenv(f"JUNO_{name.upper()}_BIN", str(executable))


def test_codex_protocol(home, monkeypatch):
    stub(
        home,
        monkeypatch,
        "codex",
        """
    import json,sys,os
    def send(**msg):
        print(json.dumps(msg),flush=True)
    assert "OPENAI_API_KEY" not in os.environ
    for line in sys.stdin:
        msg=json.loads(line)
        method=msg["method"]
        if method=="initialized": continue
        if method=="initialize":
            send(id=msg["id"],result={})
        elif method=="thread/start":
            assert msg["params"]["ephemeral"] and msg["params"]["sandbox"]=="read-only"
            send(id=msg["id"],result={"thread":{"id":"thread"}})
        elif method=="turn/start":
            assert msg["params"]["effort"]=="low"
            send(id=msg["id"],result={"turn":{"id":"turn"}})
            p={"threadId":"thread","turnId":"turn","itemId":"i"}
            prompt=msg["params"]["input"][0]["text"]
            send(method="item/reasoning/summaryTextDelta",params={**p,"delta":"hidden"})
            send(method="item/agentMessage/delta",params={**p,"threadId":"other","delta":"another session"})
            send(method="item/started",params={**p,"item":{"type":"webSearch"}})
            if prompt=="hang":continue
            reply="recovered" if "previous" in prompt and "next" in prompt else "Hello."
            send(method="item/agentMessage/delta",params={**p,"delta":reply})
            send(method="item/completed",params={**p,"item":{"type":"agentMessage","id":"i","text":reply}})
            send(method="turn/completed",params={**p,"turn":{"id":"turn","status":"completed"}})
    """,
    )

    async def run():
        agent = create(home, Preferences(agent="codex"))
        events = []

        def emit(kind, value):
            events.append((kind, value))

        try:
            await agent.warm()
            await agent.respond("previous", emit)
            assert events == [("tool", "WebSearch"), ("text", "Hello."), ("boundary", "")]
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(agent.respond("hang", emit), 0.3)
            assert agent.proc is None
            await agent.respond("next", emit)
            assert ("text", "recovered") in events
        finally:
            await agent.close()

    asyncio.run(run())


def test_claude_resume_and_stream(home, monkeypatch):
    stub(
        home,
        monkeypatch,
        "claude",
        """
    import os,sys,json
    assert "ANTHROPIC_API_KEY" not in os.environ
    assert sys.argv[sys.argv.index("--tools")+1]==""
    assert "--strict-mcp-config" in sys.argv
    assert sys.argv[sys.argv.index("--effort")+1]=="high"
    def send(**msg):
        print(json.dumps(msg),flush=True)
    def stream(kind,**kwargs):
        send(type="stream_event",event={"type":kind,**kwargs})
    line=json.loads(sys.stdin.readline())
    resumed="--resume" in sys.argv
    if resumed:assert "--fork-session" in sys.argv
    send(type="system",subtype="init",session_id="two" if resumed else "one")
    stream("message_start",message={"id":"m","role":"assistant","content":[],"usage":{}})
    stream("content_block_start",index=0,content_block={"type":"text","text":""})
    stream("content_block_delta",index=0,delta={"type":"text_delta","text":"again" if resumed else "first"})
    stream("content_block_stop",index=0)
    stream("message_delta",delta={"stop_reason":"end_turn"})
    stream("message_stop")
    send(type="result",subtype="success",is_error=False,result="ok")
    """,
    )

    async def run():
        agent = create(home, Preferences(agent="claude", effort="high"))
        events = []
        try:
            for question in ("one", "two"):
                await agent.warm()
                await agent.respond(question, lambda k, v: events.append((k, v)))
            assert events == [("text", "first"), ("boundary", ""), ("text", "again"), ("boundary", "")]
            assert agent.session == "two"
        finally:
            await agent.close()

    asyncio.run(run())


def test_provider_directories(home):
    codex = create(home, Preferences(agent="codex"))
    claude = create(home, Preferences(agent="claude"))
    assert codex.cwd == home / "intelligence" / "codex"
    assert codex.cwd.is_dir()
    settings = claude.runner.settings
    assert settings.data_dir == home / "intelligence" / "claude"
    assert settings.work_dir == settings.data_dir / "chat"
    assert settings.work_dir.is_dir()
    assert not (home / "work").exists()
    assert not (home / "claude").exists()


def test_explicit_workspace_stays_separate(home, monkeypatch):
    project = home / "project"
    project.mkdir()
    monkeypatch.setenv("JUNO_WORKSPACE", str(project))
    monkeypatch.setenv("JUNO_TOOLS", "Read")
    assert create(home, Preferences(agent="codex")).cwd == project
    settings = create(home, Preferences(agent="claude")).runner.settings
    assert settings.tools_work_dir == project
    assert settings.data_dir == home / "intelligence" / "claude"
