# `otto_voice.orchestration` — drives the state machine

## Purpose

The conductor. Owns the per-satellite wake/capture pipeline, drives
the `core.StateMachine` through every transition, calls the
audio-understanding backend with the captured clip, builds a voice
event for OpenClaw, hands the reply to a TTS adapter via
`media_server`, and signals the bridged Voice PE LED phases through
the `TurnSignalSink` Protocol.

It is the **only** component that knows the full end-to-end flow
described in spec §5.

## Public API

```python
from otto_voice.orchestration import (
    Orchestrator,
    TurnSignalSink,           # Protocol implemented by ESPHomeVoiceBridge
    ESPHomeVoiceBridge,       # optional bridge for legacy Voice PE setups
)

# Backends owned by orchestration (because they are conceptually
# part of "understand and route")
from otto_voice.orchestration.backends.audio_understanding import (
    AudioClip, AudioUnderstanding, Background,
    AudioUnderstandingBackend, BackendError, BackendTimeout, BackendParseError,
    parse_understanding_json,
)
from otto_voice.orchestration.backends.audio_understanding.gemini import (
    GeminiAudioUnderstandingBackend,
)
from otto_voice.orchestration.backends.openclaw import (
    OpenClawConnector, OpenClawHttpConnector,
    OpenClawError, OpenClawAuthError, OpenClawSessionError, OpenClawTimeout,
    VoiceEvent, RoomContext, build_voice_event,
)
```

## Contracts implemented

| Module                          | Spec / contract                                       |
|---------------------------------|-------------------------------------------------------|
| `orchestrator.py`               | spec §5 (full E2E flow), §9.4 (decision rule), §12.4 (cooldown) |
| `esphome_bridge.py`             | spec §6 alt transport (ambient streaming via ESPHome) + LED-phase signal sink, see `docs/architecture.md §2 #19` |
| `backends/audio_understanding/` | spec §3.1, §9 — `docs/contracts/audio-understanding-backend.md` |
| `backends/openclaw/`            | spec §3.3, §10 — `docs/contracts/openclaw-connector.md` |

## Internal modules

| File / dir                                  | What it does |
|---------------------------------------------|--------------|
| `orchestrator.py`                           | The brain. Per-satellite `RingBuffer` + wake engine, single in-flight `CaptureSession`, wake-event queue, cooldown gate. `run()` consumes wake events and walks the state machine: `IDLE → WAKE_HIT → CAPTURING → PROCESSING → RESPONDING → COOLDOWN → IDLE`. Emits `signal_sink.notify_*` calls at each transition. |
| `esphome_bridge.py`                         | Optional. Connects to a Home Assistant Voice PE via `aioesphomeapi`, opens a UDP audio port, mirrors the orchestrator's turn lifecycle back to the device as `voice_assistant` events (so the LED ring shows listening / processing / speaking). Also implements `TurnSignalSink` so it can be wired in as the `signal_sink=` argument to `Orchestrator`. |
| `backends/audio_understanding/base.py`      | Pydantic `AudioClip` + `AudioUnderstanding` + `Background`. `AudioUnderstandingBackend` Protocol. JSON parser + `BackendError` / `BackendTimeout` / `BackendParseError`. |
| `backends/audio_understanding/gemini.py`    | `GeminiAudioUnderstandingBackend` — wraps captured PCM into WAV (using `core.wav.pcm16_to_wav`), submits to Gemini, parses JSON response into `AudioUnderstanding`. |
| `backends/openclaw/connector.py`            | `OpenClawHttpConnector` — POSTs to `/v1/chat/completions` with `x-openclaw-session-key` routing header. Parses `choices[0].message.content`. |
| `backends/openclaw/event_builder.py`        | `build_voice_event(au, room, when) -> VoiceEvent` — formats the captured turn as `[Speaker via voice, tone: …, scene: …]: transcript` for OpenClaw. |

## How it interplays with the rest

```
                +-------------------------------+
                |       orchestration           |
                |-------------------------------|
                |  Orchestrator                 |
                |    \\                         |
                |     \\---owns--->             |
                |  TurnSignalSink (Protocol)    |<--- ESPHomeVoiceBridge
                |                               |     (also acts as audio
                |  backends/                    |      ingress for Voice PE)
                |    audio_understanding/       |
                |    openclaw/                  |
                +--+---------+----------+-------+
                   |         |          |
       reads/      | reads   | calls    | calls
       writes      | RingBuf | TTS      | Player
       state       |         | (media)  | (media)
                   v         v          v
         core.{StateMachine,         media_server.{
               RingBuffer,           backends.tts.*,
               Profiles,             playback.Player}
               events,               media_server.MediaServer}
               config}
                       ^          ^
                       |          |
                  capture.{    capture.{CaptureSession
                  WakeWord-     (orchestrator owns one
                  Engine}       in-flight session)}
```

- **In** from `core`: `StateMachine`, `RingBuffer` (per satellite),
  `RuntimeConfig`, `events.*`, `profiles.{ProfileSelector, get_profile}`.
- **In** from `capture`: `WakeWordEngine` (constructed via factory),
  `CaptureSession`, `SilenceDetector`.
- **In** from `media_server`: `MediaServer.publish(mp3) -> url`,
  `Player.play(...)`, `TtsBackend.synthesize(...)`.
- **Out**: drives `StateMachine` transitions. Optionally calls
  `signal_sink.notify_capture_started / processing_started /
  tts_started / turn_finished / turn_error / force_idle_reset` for
  every step in the lifecycle (the bridge consumes these to drive
  ESPHome LED animations).

## Notes on extensibility (spec §21.1, §21.2)

- The `Orchestrator` already keeps `RingBuffer` / `WakeWordEngine` /
  `CaptureSession` keyed by `satellite_id`. v2 multi-mic support is a
  matter of removing the single-satellite gate in `core.ingest`.
- `AudioUnderstandingBackend` is a Protocol. A local STT backend slots
  in as another `from otto_voice.orchestration.backends.audio_understanding.local import LocalAudioUnderstandingBackend`.
- `TurnSignalSink` is a Protocol; any future LED/notification surface
  (e.g. an HA media_player entity) can plug in alongside the
  ESPHome bridge.
