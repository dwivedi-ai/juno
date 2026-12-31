# Using Juno

[Back to the README](../README.md)

## Conversation controls

- Adjust pause tolerance, input device, gain and echo filtering in **Settings → Audio**.
- Say “stop” or “wait” during a reply, or press Escape. Speaking over an answer interrupts it. If the answer was unfinished, Juno can join your correction to the unanswered question for up to a minute.
- During a call, the microphone button mutes or resumes input. **End** releases the mic and stops the reply. You can keep typing in the same session.
- Open **Transcript** to read, search, copy or reply. During a call the keyboard button mutes your microphone while you type. Press it again to restore the previous microphone state.
- Choose **Settings → Speech models** to switch recognizers. The **⋯** menu opens the voice library. Mute the mic before previewing a voice.
- **New conversation** stops any reply and opens a blank conversation. Search by the first message in the sidebar. Reopening a session restores its original agent, model and effort and keeps your current speech settings. Unsent drafts stay in the current tab until reload. The trash button removes a session from Juno.
- All tabs share one active session. The most recently connected mic and audio tabs own their respective streams.
- Enter sends a message. Shift+Enter adds a line. In terminal mode use `/new`, `exit` or Ctrl+C.

## Audio output

After you click or press a key, replies play in the browser tab. Sharing that tab with audio also shares Juno’s voice. Use **Settings → Audio → Sound output** to switch to the system speakers. Speaker playback and terminal mode require PipeWire’s `pw-cat` or `ffplay`.

## Local recognition

The three English profiles share Silero VAD, Smart Turn and the small Parakeet model for detecting interruptions. The UI reports the remaining download size. Each artifact is revision-pinned and SHA-256 checked before publication and before the first load in a process.

| Profile | First install | Behavior |
| --- | ---: | --- |
| `unified` | 877 MB | Parakeet Unified 0.6B, streaming, default |
| `compact` | 145 MB | Parakeet 110M, periodic captions, smallest memory footprint |
| `nemotron` | 896 MB | Nemotron 3.5 0.6B, streaming |

```sh
./juno install unified
./juno --asr unified --agent codex
./juno --text --agent claude
```

Each launch command starts a single instance. The app tries Vulkan and falls back to CPU on load failure. Use `JUNO_EARS_BACKEND=cpu ./juno` for a CPU-only run. Model replacement temporarily needs memory for both recognizers. If memory is tight, stop Juno and launch with `--asr compact`.

## Make a voice

Use a clear recording of yourself or a consenting speaker. Choose 3–30 seconds of speech, one voice, minimal room echo and no music. WAV, FLAC, MP3 and Ogg are supported up to 16 MiB. Open **⋯ → Voice library**, drop the clip, give it a short lowercase name, confirm permission and choose **Create voice**. Preview it, then choose **Use voice**.

Pocket TTS requires access to its cloning weights to enroll a speaker. If enrollment is unavailable, accept the [Pocket TTS model terms](https://huggingface.co/kyutai/pocket-tts), run `uv run hf auth login` and restart Juno with network access. Pocket TTS’s built-in Alba voice works without enrollment.

```sh
./juno clone my-voice ./sample.wav --consent
./juno voices
./juno --voice my-voice
```

Enrollment derives a local conditioning profile. It does not train a new model. The server discards the source clip and keeps the profile in `voices/` under the data directory. Treat profiles as sensitive. Switch away from a custom voice before deleting it. Keep recordings and profiles out of Git.

## Where data goes

Juno binds to IPv4 loopback. It is a single-user application. Other local processes can access this API. Keep it off public networks and shared hosts. The browser sends mic audio to the local service. While an unmuted call is active, nearby speech can be sent to the selected agent. Dictation drafts return only to the microphone socket.

Typed messages and accepted transcripts go to the chosen CLI and its model provider. The provider's usage limits, billing and retention apply. Juno holds up to 30 sessions in memory, including the active one, with up to 400 transcript entries each. Restarting Juno clears this history. Deleting a session in Juno leaves any provider-side history intact. Claude Code maintains its own sessions, and the embedded adapter records a session index and tool audit when tools are used. Codex uses an ephemeral app-server thread. Juno never asks for a Claude or Codex API key.

The default data directory is `$XDG_DATA_HOME/juno` or `~/.local/share/juno`. Use `JUNO_HOME` to isolate a profile. If you already have a `data/default/` directory in your checkout, the launcher uses it unless `JUNO_HOME` is set. Juno saves preferences in `config/settings.json` inside this directory. On startup, it moves a legacy `settings.json` there if the new file does not already exist. Pocket TTS uses the Hugging Face cache. Browser audio preferences are local to the browser. A page reload requires a new mic start.

Juno keeps provider data under `intelligence/`. The `claude/` subdirectory holds the adapter’s session index and optional tool audit. Its `chat/` directory gives Claude a clean starting directory when tools are off. Codex starts in `intelligence/codex/` by default. Set `JUNO_WORKSPACE` to point the CLI at an existing project. Juno leaves that project in place.

## Agent permissions and customization

The default Claude tool list is empty. The Codex adapter requests a read-only sandbox and rejects requests for interactive approval. Codex uses the installed CLI configuration, including applicable integrations. Review that configuration before use. A read-only sandbox can still read data. Voice recognition is fallible. Use dictation for work that requires review.

The following variables are process settings. The browser cannot grant a new filesystem permission or change an executable.

| Variable | Effect |
| --- | --- |
| `JUNO_WORKSPACE` | Existing working directory for Codex and tool-enabled Claude. Defaults to private working directories. |
| `JUNO_TOOLS` | Claude built-in tools to allow unattended, e.g. `Read,Glob,Grep,WebSearch`. Enabling Bash or editing grants real machine access. Claude's working directory is not a filesystem boundary. |
| `JUNO_CODEX_WRITE=1` | Request workspace-write for an explicitly supplied `JUNO_WORKSPACE`. |
| `JUNO_AGENT`, `JUNO_MODEL`, `JUNO_EFFORT`, `JUNO_ASR`, `JUNO_VOICE` | Startup overrides. CLI flags take priority. Saving from the agent menu or Settings saves the displayed configuration. |
| `JUNO_CLAUDE_BIN`, `JUNO_CODEX_BIN` | CLI executable names or absolute paths. |
| `JUNO_PERSONA`, `JUNO_PRONUNCIATIONS` | Alternate plain-text instructions and a JSON object mapping words to spoken spellings. Default pronunciations come from `pronunciations.json` in the data directory. |
| `JUNO_EARS=0` | Disable microphone input. |
| `JUNO_EARS_THREADS`, `RATTS_THREADS` | Recognition and synthesis thread counts. Defaults are 2 for Vulkan, 4 for CPU recognition, 4 for synthesis. |
| `JUNO_TTS_URL` | Enable a second Ratts-compatible service in **Voice library**. Selecting it sends spoken text to that endpoint. It must serve `/voices` and `/v1/audio/speech` at 24 kHz. |
| `JUNO_WEB_PORT` | Change the local port. Also accepts `--port`. |
