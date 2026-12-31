"""Launcher and offline operations. All commands use the same user data directory."""

import argparse
import asyncio
import fcntl
import os
import shutil
import signal
import sys
import threading
from pathlib import Path

import httpx

from .asr.catalog import MODELS, Store
from .config import Preferences, available, data_home
from .conversation import Conversation
from .tts.provider import External, Ratts
from .tts.voices import MAX_BYTES


def doctor(home, prefs, store):
    print(f"Data         {home}")
    for name in ("claude", "codex"):
        print(
            f"{name:12} {'installed' if available(name) else 'missing'}{' · selected' if name == prefs.agent else ''}"
        )
    print(
        f"Model        {prefs.model or ('haiku' if prefs.agent == 'claude' else 'CLI default')} · {prefs.effort} effort"
    )
    print(f"Voice        {prefs.tts} / {prefs.voice}")
    print("Playback    ", shutil.which("pw-cat") or shutil.which("ffplay") or "browser only")
    for key, model in MODELS.items():
        try:
            store.check(key)
            status = "verified"
        except ValueError:
            status = f"run ./juno install {key}"
        print(f"{key:12} {model.name} · {status}{' · selected' if key == prefs.asr else ''}")


async def terminal(home, prefs):
    ratts = Ratts(home / "voices")
    providers = {"ratts": ratts}
    if url := os.getenv("JUNO_TTS_URL"):
        providers["external"] = External(url)

    def output(kind, **data):
        if kind == "turn_start":
            print("Juno: ", end="", flush=True)
        if kind == "text":
            print(data["text"], end="", flush=True)
        if kind in ("tool", "error"):
            print(f"\n[{data.get('name') or data.get('text')}]")
        if kind == "interrupted":
            print("\n[interrupted]")

    session = Conversation(home, prefs, providers, output)
    session.warm()
    loop = asyncio.get_running_loop()
    print(f"Juno · {prefs.agent} · {prefs.voice}. Ctrl+C interrupts. /new resets. Type exit to quit.")
    try:
        while True:
            print("You: ", end="", flush=True)
            line = loop.create_future()

            def read(line=line):
                loop.remove_reader(sys.stdin)
                line.set_result(sys.stdin.readline())

            loop.add_reader(sys.stdin, read)
            try:
                raw = await line
            finally:
                loop.remove_reader(sys.stdin)
            if not raw or raw.strip().lower() in {"exit", "quit"}:
                break
            if raw.strip() == "/new":
                await session.reset()
            elif raw.strip():
                prev = signal.getsignal(signal.SIGINT)
                loop.add_signal_handler(signal.SIGINT, lambda: asyncio.create_task(session.stop()))
                try:
                    await (await session.say(raw.strip()))
                finally:
                    loop.remove_signal_handler(signal.SIGINT)
                    signal.signal(signal.SIGINT, prev)
    finally:
        await session.close_agent()
        await ratts.close()


def main():
    p = argparse.ArgumentParser(prog="juno", description="Start the local Juno voice assistant.")
    p.add_argument("--port", type=int, default=int(os.getenv("JUNO_WEB_PORT", "8790")))
    p.add_argument("--agent", choices=["claude", "codex"])
    p.add_argument("--model", help="Override the selected CLI model")
    p.add_argument("--effort", help="Override reasoning effort")
    p.add_argument("--voice", help="Use a saved voice")
    p.add_argument("--asr", choices=MODELS)
    p.add_argument("--text", action="store_true", help="Terminal conversation with spoken replies")
    commands = p.add_subparsers(dest="cmd")
    commands.add_parser("doctor", help="Check local dependencies and model integrity")
    commands.add_parser("voices", help="List local voices")
    commands.add_parser("install", help="Download and verify an ASR model").add_argument(
        "key", choices=MODELS
    )
    clone = commands.add_parser("clone", help="Create a private voice from 3–30 seconds of audio")
    clone.add_argument("name")
    clone.add_argument("file", type=Path)
    clone.add_argument(
        "--consent",
        action="store_true",
        required=True,
        help="I own this voice or have permission to clone it",
    )
    args = p.parse_args()
    home = data_home()
    store = Store(home / "models")
    try:
        prefs = Preferences.read(home)
        updates = {
            k: v
            for k in ("agent", "model", "effort", "asr", "voice")
            if (v := getattr(args, k) or os.getenv(f"JUNO_{k.upper()}"))
        }
        if updates.get("agent", prefs.agent) != prefs.agent:
            updates.setdefault("model", "")
            updates.setdefault("effort", "low")
        prefs = Preferences.model_validate({**prefs.model_dump(), **updates})
        if args.cmd == "doctor":
            return doctor(home, prefs, store)
        if args.cmd == "install":

            def report(done, total):
                print(f"\r{done / 1e6:.1f} / {total / 1e6:.1f} MB", end="", flush=True)

            store.install(args.key, report, threading.Event())
            print(f"\n{MODELS[args.key].name} verified.")
            return
        if args.cmd in ("clone", "voices"):
            tts = Ratts(home / "voices")
            if args.cmd == "voices":
                print(*tts.voices.names(), sep="\n")
            else:
                if args.file.stat().st_size > MAX_BYTES:
                    p.error("Maximum voice sample size is 16 MiB.")
                asyncio.run(tts.clone(args.name, args.file.read_bytes()))
                print(f"Voice created. Start with ./juno --voice {args.name}")
            return
        with (Path(os.getenv("XDG_RUNTIME_DIR", home)) / "juno.lock").open("a+") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                p.error("A Juno instance already owns audio playback. Stop it first.")
            if args.text:
                asyncio.run(terminal(home, prefs))
                return
            import uvicorn

            from .web import create_app

            print(f"Juno · http://127.0.0.1:{args.port} · {prefs.agent} · {prefs.voice}", flush=True)
            uvicorn.run(
                create_app(home, prefs),
                host="127.0.0.1",
                port=args.port,
                log_level="warning",
                timeout_graceful_shutdown=2,
                ws_max_size=65536,
                proxy_headers=False,
            )
    except httpx.HTTPError as e:
        p.error(f"Model download failed ({type(e).__name__}). Check the connection and try again.")
    except (ValueError, OSError, RuntimeError) as e:
        p.error(str(e))
    except KeyboardInterrupt:
        print()
