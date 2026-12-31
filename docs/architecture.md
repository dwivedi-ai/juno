# Runtime design

One application owns the conversation. Agent processes handle authentication and inference. Speech models stay in the application and are never loaded in the browser.

```mermaid
flowchart LR
  Mic[AudioWorklet] -->|16 kHz PCM| E[Ears worker]
  Library[Verified model store] --> E
  E -->|draft only| Box[Composer]
  E -->|accepted turn| C[Conversation]
  Box -->|Send| C
  C <-->|events| A{Agent}
  A --> Claude[Claude Code runner]
  A --> Codex[Codex app-server]
  C -->|text and tools| UI[EventSource]
  C --> S[Speech segmentation]
  S --> T{Synthesizer}
  T --> R[Ratts executor]
  T --> X[Optional HTTP service]
  R --> P[Player]
  X --> P
  P -->|24 kHz PCM| Tab[Web Audio or speakers]
  P -->|audible words| E
```

## Ownership and sequencing

| Owner | Responsibility | Concurrency rule |
| --- | --- | --- |
| `Runtime` | Application lifecycle, enrollment, model jobs, transport ownership | The asyncio event loop owns mutable application state. A transaction lock serializes configuration and mic acquisition. |
| `Ears` | Native recognition sessions, echo subtraction, pause detection and interruptions | One worker owns all native calls. It returns events through thread-safe callbacks. |
| `Conversation` | Accepted prompts, assistant deltas, interruption and session state | One turn at a time. Replacement awaits cancellation of the preceding turn. |
| `Agent` | Provider-native session and subprocess lifetime | Each agent emits only text, block boundaries and tool names. |
| `Ratts` | Pocket TTS, bounded voice cache and enrollment | One executor thread serializes model operations. Audio crosses a 24-chunk queue. |
| `Player` | Playback clock, audio scheduling, meter and cutoff | One output target per reply. Browser playback schedules about one second ahead. |

### Speech input

The worklet resamples mono audio into 1,280-sample frames. Silero VAD gates recognition and a six-frame pre-roll preserves the start of speech. Native streaming ASR receives 160 ms chunks. Compact refreshes its tentative result at 800 ms intervals. At pauses, Smart Turn evaluates the last eight seconds, the small decoder provides current text, and punctuation and trailing-word rules refine the wait. A hard duration cap bounds a single utterance. Overload triggers a reset after a 40-message backlog.

Calls forward each completed utterance while the microphone is active. Dictation returns a final draft through the input socket without invoking the agent. During playback the worker matches words against sentences scheduled on the playback clock. It checks short windows for new speech, avoiding repeated assistant speech as far as possible. Headphones help in reflective rooms.

Model files are shared by identity. The installer stages files on the target filesystem, checks size and SHA-256 and uses atomic replacement. A candidate recognizer must load successfully before a preference change commits. The previous worker is then retired. Idle mic workers unload after 90 seconds. The model menu uses file sizes for fast display. Full hashes are checked on installation, initial load or `doctor`.

### Turns and interruptions

The first complete sentence can start playing while agent text is still arriving. Mood tags affect synthesis, and the display filter buffers tags split across deltas. Pronunciations, source-line removal and fenced-code suppression affect speech only. The original spelling remains in the transcript. An optional `<voice>_<mood>.safetensors` profile overrides delivery for that mood.

When speech interrupts a turn, unfinished questions can carry forward for 60 seconds. A completed agent reply is already part of the conversation even if playback is cut short. Explicit stop discards a pending question. Cancellation stops the player, releases queued audio and signals the inference worker. Audio failures are reported independently so an agent's text can still arrive. On shutdown, owned processes and native sessions are closed. The launcher holds a per-user playback lock.

Claude uses the embedded runner, its usage guard and pre-started CLI process. Completed sessions resume with a fork. Codex runs a private JSON-RPC stdio connection and reuses one ephemeral thread. On failure or interruption it drops that connection. Recovery uses up to ten completed turns, bounded to 24,000 serialized characters. Changing agents or resetting creates a fresh adapter. Neither path imports the other provider's session.

### Browser sessions

All tabs see one active conversation. Juno holds it and up to 29 recent sessions in memory. Switching stops the turn and closes the old adapter’s subprocesses under the conversation lock. Its transcript, response times and provider context stay with that session. Only the active adapter can prewarm. Reopening a session restores its language model, effort and provider, leaving voice and recognition preferences alone. Claude resumes from its session ID. Codex uses the same bounded context recovery it uses after an interruption.

The first entry of `sessions` in a state snapshot identifies the active session. The browser sends its ID with typed messages so a stale tab cannot send a draft to another agent. A `reset` event includes the replacement snapshot. A `turn_start` event includes updated titles and a `sessions` event updates the sidebar after an inactive session is deleted. The browser keeps drafts only in that tab’s memory.

The canvas in `static/hud.js` draws the original reactive rings in the voice panel. The Web Audio input meter and the playback clock drive the rings and the meter beneath them. The browser waits for the microphone socket’s `ready` message before sending PCM, so model startup never queues stale audio.

### Local interfaces

| Endpoint | Contract |
| --- | --- |
| `GET /api/state`, `GET /api/events` | Session and timing snapshot, then live SSE events. Reconnect starts with an authoritative snapshot. |
| `POST /api/say`, `/api/stop`, `/api/reset` | Submit `text` and an optional `session_id`, stop, or discard the active session. |
| `POST /api/sessions`, `POST /api/sessions/{id}`, `DELETE /api/sessions/{id}` | Open a blank session, resume one, or remove one from memory. |
| `GET /api/settings`, `PUT /api/settings` | Catalog and preferences. PUT accepts the complete preferences object. |
| `POST /api/test-sound?output=tab` | Play a test tone through the tab, or use `output=speakers` for system playback. |
| `POST /api/models/{id}`, `DELETE /api/models/{id}` | Start an install or remove an unused primary. Progress is in settings. Use `POST /api/cancel-download` to cancel. |
| `POST /api/voices/{name}`, `DELETE /api/voices/{name}` | Raw audio body with `X-Voice-Consent: yes`, or remove an inactive profile. |
| `WS /api/ears` | JSON `ready` on startup, then binary 16 kHz mono PCM16 little-endian input and JSON mode and patience settings. Dictation replies use JSON draft messages. |
| `WS /api/sound` | JSON begin, stop and taken controls interleaved with binary 24 kHz mono PCM16 little-endian playback. |
| `GET /health`, `GET /voices`, `POST /v1/audio/speech`, `POST /stop` | Ratts-compatible local synthesis and control on Juno's port. Request PCM or WAV. |

```sh
curl --fail http://127.0.0.1:8790/v1/audio/speech \
  -H 'Content-Type: application/json' \
  -d '{"input":"Ready.","response_format":"wav"}' \
  -o ready.wav
```

First-text and first-audio times in `metrics` start at turn acceptance. They exclude microphone capture and recognition. First audio records the first generated chunk before device playback. A slow browser subscriber reconnects with a fresh snapshot after 512 pending events.

## Extending the system

- **Agent** — implement `warm`, `respond` and `close` from `intelligence.Agent`. Respect cancellation, emit assistant output only and commit history at successful completion. Register the factory, allowed ID, availability and UI label. Exercise the protocol with a subprocess fixture.
- **Recognizer** — add a pinned artifact and profile to `asr/catalog.py`, extend the allowed settings ID and supply the appropriate stream adapter in `asr/recognition.py`. Verify the sample rate, session lifetime, finalization and turn policy with the real-audio test. Wake and endpointing rules are English-specific.
- **Speech** — implement the async generator in `tts.provider.Synthesizer`. Closing the iterator must release resources. Normalize audio to the playback contract, supply a voice inventory, then add the provider to runtime and terminal setup and the settings UI. An HTTP implementation can use the existing external contract.

## Provenance

The conversation rules, feature extraction, browser audio, HUD and pronunciation and mood logic come from the local txtjrvs project. The synthesis path comes from ratts. The default voice is loaded by Pocket TTS. The prior ears-lab experiments informed the timing and echo rules. The core of the local claude-adapter working tree is included under `src/juno/intelligence/_claude` with its MIT license. The locally served Inter and Geist fonts include their license. User-specific instructions, voice profiles, recordings, account credentials, cached model weights and experiment logs are excluded from the Python package.
