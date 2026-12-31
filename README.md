<p align="center">
  <img src="docs/images/mark.png" width="80" height="80" alt="Juno waveform logo">
</p>
<h1 align="center">Juno</h1>
<p align="center"><strong>Talk to Claude Code or Codex from your Linux desktop.</strong></p>

Start a call and speak naturally. Juno answers when you pause. Interrupt mid-sentence, type a correction, or open the live transcript to find an earlier answer. No wake word needed.

![Juno speaking during a call, with the live transcript and reply field open beside the animated voice dial](docs/images/conversation.png)

*Interface preview with a sample conversation.*

## Quick start

You’ll need a Linux desktop, a modern browser, [uv](https://docs.astral.sh/uv/), and either Claude Code or Codex CLI. Sign in to your preferred CLI with `claude auth login` or `codex login`.

From the project directory, run the following commands.

```sh
./juno doctor
./juno
```

The launcher sets up Python 3.12 and the locked dependencies. On a fresh install, `doctor` lists speech models you can download. Pocket TTS downloads its own weights on first use.

1. Open [Juno on localhost](http://127.0.0.1:8790). You can type right away.
2. Open **Settings → Speech models**. Download **Parakeet Unified** for streaming captions or **Parakeet Compact** for a smaller download. Select **Use model** if needed.
3. Choose **Start call**, allow microphone access, and ask a question. Try “Help me plan a five-minute demo. Ask me one question at a time.”

Keep the terminal open while using Juno. Press Ctrl+C to shut it down.

## Tune a call

![Agent picker with model and reasoning effort controls, alongside microphone, pause detection and sound output settings](docs/images/settings.png)

- **Agent and model** — Open the menu above the dial to switch providers or models. Reasoning effort starts at **Low**. Changing any of these choices starts a new conversation.
- **Audio** — Choose a microphone, adjust sensitivity and pause detection, or test playback. Press the keyboard button during a call to mute while you type.
- **Transcript** — Search, copy, or reply without leaving the call. For a draft you can review before sending, choose **Settings → Audio → More audio settings → Dictate into the text box**.

## What stays local

Speech recognition, pause detection, and speech synthesis run on your computer. **Typed messages and accepted transcripts go to your selected CLI and its model provider.** An unmuted call can pick up nearby speech. Mute or end the call when you need privacy.

Juno listens on `127.0.0.1` and keeps conversation history in memory until shutdown. Your CLI and provider may retain their own history. Public builds use Pocket TTS’s built-in Alba voice and include no recordings or voice profiles.

See the [user guide](docs/guide.md) for model sizes, terminal mode, optional voice enrollment, storage locations, and agent permissions.

## Develop and test

```sh
uv sync --locked
uv run ruff check src tests
uv run ruff format --check src tests
uv run pytest -q
# Optional real audio test with previously installed assets
HF_HUB_OFFLINE=1 JUNO_AUDIO_TEST=unified uv run pytest -q tests/test_local_audio.py
uv build --wheel
```

The normal suite runs offline with fake CLIs. The audio test generates a synthetic sample, enrolls a temporary profile if supported and checks the microphone pipeline using local models. It uses no speakers or live microphone. See [CONTRIBUTING.md](CONTRIBUTING.md) and [architecture and integration contracts](docs/architecture.md) for lifecycle, failure handling, API and extension guidance.

## License

Juno is licensed under [Apache 2.0](LICENSE). The embedded Claude adapter and bundled fonts retain their [original licenses](NOTICE). Downloaded models and the agent CLIs have separate terms.
