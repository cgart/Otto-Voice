# Otto Voice Server — Architecture

Status: v1 implementation design, updated to match the current ESPHome
Voice PE migration path
Companion to: `docs/spec-traceability.md` (requirements traceability)
Audience: implementer / reviewer

This document describes the *how*. The traceability document describes
the *what* and where it lands in code. Every architectural decision
below is traceable back to `docs/spec-traceability.md`.

---

## 1. System diagram

All components below sit on the trusted LAN. Three calls leave the
LAN over HTTPS — audio understanding (Gemini), the agent gateway
(OpenClaw / Hermes), and cloud TTS; Piper TTS stays local. The
numbers (1)–(10) trace one voice turn end to end.

```
         ┌─────────────────┐
         │ Voice Satellite │
         │  (HA Voice PE)  │
         └────────┬────────┘
                  │  (1) audio in: ws://<server>:8765/v1/audio
                  │      PCM16-LE / 16 kHz / mono frames
                  ▼
        ┌───────────────────┐
        │      Ingest       │  hello handshake, single-satellite gate
        └─────────┬─────────┘
                  │ every accepted frame
                  ▼
        ┌───────────────────┐
        │ RingBuffer (8 s)  │  rolling prebuffer
        │ WakeWord (oWW)    │  wake-phrase detection
        └─────────┬─────────┘
                  │ (2) wake hit → prebuffer + live frames
                  ▼
        ┌───────────────────┐
        │  CaptureSession   │  silence / timeout end-pointing
        └─────────┬─────────┘
                  │ (3) sealed audio clip
                  ▼
        ┌───────────────────┐    (4) clip (WAV)        ┌────────────────────────┐
        │                   │ ───────────────────────▶ │ Gemini multimodal      │
        │                   │ ◀─────────────────────── │ (audio understanding)  │
        │   Orchestrator    │    understanding JSON    └────────────────────────┘
        │  (state machine   │
        │   driver, voice-  │    (5) voice event       ┌────────────────────────┐
        │   event builder,  │ ───────────────────────▶ │ Agent Gateway          │
        │   conversation)   │ ◀─────────────────────── │ (OpenClaw / Hermes)    │
        │                   │    reply text, may       └────────────────────────┘
        │                   │    contain [VOICE_CONTINUE]
        │                   │
        │                   │    (6) reply text        ┌────────────────────────┐
        │                   │ ───────────────────────▶ │ TTS backend            │
        │                   │ ◀─────────────────────── │ (ElevenLabs / Gemini / │
        └─────────┬─────────┘    MP3 bytes             │  Piper)                │
                  │                                    └────────────────────────┘
                  │ (7) publish(MP3) → one-shot URL
                  ▼
        ┌───────────────────┐
        │    MediaServer    │ ◀─────────────────────────────┐
        │   (HTTP :8767)    │  (9) HTTP GET /media/<id>.mp3 │
        └─────────┬─────────┘                               │
                  │ (8) play(device, url, volume)           │
                  ▼                                         │
        ┌───────────────────┐                     ┌─────────┴─────────┐
        │     Playback      │ ── (10) cast ─────▶ │    Cast device    │
        │  (pychromecast)   │                     │ (Chromecast/Nest) │
        └───────────────────┘                     └───────────────────┘

        ┌───────────────────┐   control plane :8766    ┌────────────────────────┐
        │    Control API    │ ◀──────────────────────▶ │ Home Assistant         │
        │    (core.api)     │   REST: /bootstrap,      │ custom component       │
        └───────────────────┘   /control/*; WS /events │ (otto_voice)           │
                                                       └────────────────────────┘
```

Notes:

- The **conversation-mode loop** is not drawn: when the gateway reply
  contains `[VOICE_CONTINUE]`, the orchestrator re-enters capture
  directly after cooldown (`COOLDOWN → CAPTURING`) without a new wake
  hit — see `docs/state-machine.md §Conversation mode`.
- The **ESPHome bridge** (`orchestration/esphome_bridge.py`) is an
  alternative ingest path for a Voice PE during migration: same PCM16
  frames, delivered over UDP via `aioesphomeapi`, feeding the same
  orchestrator entry point as the WebSocket ingest.
- The **Control API** is the only surface Home Assistant talks to; it
  never touches the audio path.

---

## 2. Components

All components live in a single Python 3.11 process running asyncio.
That keeps the v1 model simple and matches the runtime budget of one
microphone, one orchestrator, one cast device. Process boundaries can be
introduced later without breaking any of the contracts in §4.

### Components ↔ packages

The runtime is split into four sub-packages under `otto_voice/`. Each
package has its own `README.md` acting as a software-unit design doc.

| Package         | Owns                                                                                                  | Internal README                          |
|-----------------|-------------------------------------------------------------------------------------------------------|------------------------------------------|
| `core`          | config + secrets, state machine, audio ingest, control API, volume profiles, codec helper, internal events | `server/otto_voice/core/README.md`         |
| `capture`       | rolling audio buffer, wake-word engine, silence detector, capture session                            | `server/otto_voice/capture/README.md`      |
| `orchestration` | orchestrator, AU + agent-gateway backends, ESPHome bridge / signal sink                                    | `server/otto_voice/orchestration/README.md`|
| `media_server`  | TTS backends, one-shot MP3 HTTP host, Chromecast playback                                              | `server/otto_voice/media_server/README.md` |

`main.py` stays at the top level (`otto_voice/main.py`) because it
wires all four packages together; it is the only module that imports
from every package.

### Component table

| # | Component | Module | Responsibility |
|---|-----------|--------|----------------|
| 1 | Audio ingest | `core/ingest.py` | WebSocket server that accepts PCM16/16k/mono audio frames from the satellite. Validates framing, demuxes by `satellite_id`, hands raw frames to the ring buffer and wake detector. |
| 2 | Ring buffer | `capture/ringbuffer.py` | Lock-protected rolling buffer (8 s default, 5–15 s configurable). Provides `extract_last(seconds)` for the capture session. Owned by `capture` because it's an audio-domain primitive — the only consumer is the prebuffer extraction at wake time. |
| 3 | Wake-word detector | `capture/wakeword.py` | Wraps openWakeWord. Emits `WakeEvent(timestamp, confidence, phrase_id)`. `CooldownGate` debounces back-to-back wakes. |
| 4 | Silence detector | `capture/silence.py` | Frame-level energy with EMA smoothing. Supports fixed threshold + dynamic relative threshold after speech peak. |
| 5 | Capture session | `capture/capture.py` | Owns one in-flight utterance: prebuffer + live frames until silence/timeout. Builds the final clip as a single PCM byte array in memory. |
| 6 | State machine | `core/state.py` | Explicit `RuntimeState` enum + transition table. Single source of truth for `UNCONFIGURED / IDLE / WAKE_HIT / CAPTURING / PROCESSING / RESPONDING / COOLDOWN / ERROR`. Emits transitions onto an in-process bus. |
| 7 | Orchestrator | `orchestration/orchestrator.py` | Wires everything together. Drives the state machine on wake hits, silence events, backend results, playback events. Also handles conversation mode: when the LLM signals `[VOICE_CONTINUE]`, the orchestrator re-opens the microphone after cooldown without waiting for a new wake event (see `docs/state-machine.md §Conversation mode`). The ONLY component that knows the full flow. |
| 8 | Audio-understanding adapter | `orchestration/backends/audio_understanding/` | Abstract `AudioUnderstandingBackend` + concrete `GeminiAudioUnderstandingBackend`. Submits clip, returns `AudioUnderstanding`. |
| 9 | Voice-event builder | `orchestration/backends/gateway/event_builder.py` | Pure function: `(AudioUnderstanding, RoomContext) → VoiceEvent` (string + structured metadata). |
| 10 | Gateway connector | `orchestration/backends/gateway/connector.py` (+ `openclaw.py` / `hermes.py` for provider-specific request shapes) | HTTP client to the agent backend. Dispatches on `gateway.gateway_provider` to either the OpenClaw or Hermes Gateway and returns a `GatewayReply`. |
| 11 | TTS adapter | `media_server/backends/tts/` | Abstract `TtsBackend` + concrete `ElevenLabsTtsBackend`, `GeminiTtsBackend`, `PiperTtsBackend`. All return MP3 bytes. |
| 12 | Media server | `media_server/server.py` | Tiny aiohttp HTTP server bound to LAN. Stores TTS clips keyed by UUID, serves at `/media/{uuid}.mp3`, GC after TTL. |
| 13 | Playback / Chromecast | `media_server/playback.py` | Wraps `pychromecast`. Discovers / pins a target device by friendly name. Plays the media URL, observes idle loop. |
| 14 | Profiles | `core/profiles.py` | Volume profile registry (silent/quiet/normal/loud) + `ProfileSelector` Protocol. v1 ships `ManualProfileSelector`. |
| 15 | Mute | (in `core/state.py`) | Boolean flag on `StateMachine` influencing wake-gate. |
| 16 | Cooldown | (in `orchestration/orchestrator.py`) | Timer reset on playback end. The wake gate consults `CooldownGate` (declared in `capture/wakeword.py`). |
| 17 | Local control API | `core/api.py` | aiohttp REST + WebSocket. Endpoints in §4.2. |
| 18 | Config / secrets | `core/config.py` | Pydantic models. Loaded from `/config/runtime.json` if present, else starts `UNCONFIGURED`. Mode 0600. |
| 19 | ESPHome compatibility bridge | `orchestration/esphome_bridge.py` | Optional migration bridge that connects to an existing Home Assistant Voice PE via `aioesphomeapi`, opens a UDP audio port, ignores device-side wake starts, and mirrors the orchestrator's turn lifecycle back to the device as ESPHome `voice_assistant` events to drive LED phases. Activated by `OTTO_ESPHOME_HOST`. Implements `TurnSignalSink`. |
| 20 | Turn signal sink | `Orchestrator.TurnSignalSink` (in `orchestration/orchestrator.py`) | Protocol the orchestrator calls on each turn lifecycle transition: `notify_capture_started`, `notify_processing_started`, `notify_tts_started`, `notify_turn_finished`, `notify_turn_error`, `force_idle_reset`. The ESPHome bridge implements it; future surfaces (HA media player, etc.) can implement it without touching the orchestrator. |
| 21 | PCM ⇄ WAV codec | `core/wav.py` | `pcm16_to_wav(pcm, sample_rate, channels)` shared helper. Used by the Gemini AU adapter (input) and the Gemini/Piper TTS adapters (output transcode). Lives in `core` so neither caller depends on the other. |

---

## 3. Process layout

Single asyncio loop with the following long-lived tasks:

- `ingest.serve()` — WebSocket audio receiver
- `api.serve()` — REST + WS control plane (different port)
- `media_server.serve()` — HTTP for cast playback (different port)
- `playback.discover_loop()` — periodic Zeroconf rescan of cast devices
- `orchestrator.run()` — consumes events from internal queues, drives the state machine

All inter-component communication is via:
- `asyncio.Queue` for fire-and-forget events (wake hits, frames),
- `asyncio.Event` for binary signals (mute, shutdown),
- direct method calls for synchronous queries (e.g. `state.snapshot()`).

No threads except those `pychromecast` may spawn internally; we expose
async wrappers via `loop.run_in_executor` where the lib is sync.

### Ports

| Service            | Default port | Bind      | Purpose                          |
|--------------------|--------------|-----------|----------------------------------|
| Audio ingest WS    | 8765         | 0.0.0.0   | satellite → server PCM stream    |
| Control API        | 8766         | 0.0.0.0   | HA → server REST + WS status     |
| Media server       | 8767         | 0.0.0.0   | cast device → server media GET   |

Host networking in Docker (`network_mode: host`) keeps zeroconf discovery
of cast devices working on the LAN — see `docs/deployment.md`.

---

## 4. Contracts (summary; details in `docs/contracts/`)

### 4.1 Audio transport (satellite → server)

- WebSocket, path `/v1/audio?satellite_id=<id>`
- One JSON `hello` text frame, then binary frames only.
- Each binary frame = N×20 ms of PCM16-LE mono 16 kHz (no header).
- Server may send JSON status frames back.
- See `docs/contracts/audio-transport.md`.

### 4.2 Local control API (HA → server)

- REST: `GET /healthz`, `GET /state`, `POST /bootstrap`, `POST /reload`,
  plus command endpoints: `POST /control/mute`, `POST /control/profile`,
  `POST /control/output_device`, `POST /control/volume`,
  `POST /control/test_announcement`, `POST /control/restart`.
- WS: `GET /events` — push status updates and entity state diffs.
- See `docs/contracts/local-control-api.md`.

### 4.3 Audio-understanding backend

- Interface: `async def understand(clip: AudioClip) -> AudioUnderstanding`.
- Output schema: 9 required fields per spec §9.2. JSON-validated.
- See `docs/contracts/audio-understanding-backend.md`.

### 4.4 Gateway connector (OpenClaw / Hermes)

- Interface: `async def submit_voice_event(session_key, voice_event, *, budget_ms=12000) -> GatewayReply`
  where `GatewayReply(text: str, conversation_continue: bool)`.
- HTTP `POST {base_url}/v1/chat/completions` for either provider.
- The active provider is selected by `gateway.gateway_provider`:
  - `"openclaw"` (default): bearer auth, session routing via
    `x-openclaw-session-key`, channel context via
    `x-openclaw-message-channel`, optional model override via
    `x-openclaw-model`. The body wraps `voice_event.text` in a
    `[VOICE_INTERCOM_API]` envelope and appends a
    `[VOICE_INTERCOM_INSTRUCTION:]` block — including the
    `[VOICE_CONTINUE]` protocol — so the receiving OpenClaw session
    behaves like the local voice intercom flow.
  - `"hermes"`: bearer auth, session routing via
    `x-hermes-session-key`, no `x-openclaw-*` headers. The body is
    a plain OpenAI-compatible payload `{"model":
    "<backend_model_override>", "messages": [{"role": "user",
    "content": "<voice_event.text>"}]}`. No envelope, no
    instruction block — the Hermes deployment owns its own system
    prompting.
- Response parsing and error handling are shared between providers
  (OpenAI-compatible response shape, same exception hierarchy).
- The connector strips `[VOICE_CONTINUE]` from the reply text before
  returning, and sets `conversation_continue=True` whenever the
  marker is observed. See `docs/state-machine.md §Conversation mode`.
- Lives in `backends/gateway/` with provider-specific request
  shapes split into `gateway/openclaw.py` and `gateway/hermes.py`;
  shared dispatch + response parsing + the
  `[VOICE_INTERCOM_INSTRUCTION:]` block live in
  `gateway/connector.py`.
- See `docs/contracts/gateway-connector.md`.

### 4.5 TTS backend

- Interface: `async def synthesize(text, voice_profile) -> bytes` (MP3).
- See `docs/contracts/tts-backend.md`.

### 4.6 HA integration ↔ server

- HA pushes config via `POST /bootstrap` once, then reactively via
  `POST /reload` or per-control endpoints.
- HA receives status via WS `/events`.
- See `docs/contracts/ha-integration.md`.

---

## 5. State model (summary)

States: `UNCONFIGURED → IDLE → WAKE_HIT → CAPTURING → PROCESSING →
RESPONDING → COOLDOWN → IDLE`.

`ERROR` is reachable from any non-terminal state and transitions back to
`IDLE` after error handling, except permanent config errors which fall
back to `UNCONFIGURED`.

Conversation mode introduces one extra edge `COOLDOWN → CAPTURING`,
taken when the LLM emits a `[VOICE_CONTINUE]` marker in its reply.
The follow-up capture skips wake-word detection but otherwise behaves
exactly like a wake-triggered capture (same silence detection, same
`max_utterance_seconds`). The chain is bounded by
`conversation.max_consecutive_turns`. See `docs/state-machine.md
§Conversation mode`.

Full transition table, guards, side effects, and which component drives
each transition: see `docs/state-machine.md`.

---

## 6. Configuration model

Config is layered, last wins:

1. Built-in defaults (in `config.py`).
2. `/config/runtime.json` — what HA most-recently pushed, persisted.
3. In-flight HA bootstrap/reload payload — written to step 2 then applied.

Secrets live in the same JSON file (option B from clarifications),
mode 0600, never logged. The file lives on the mounted `/config` volume.

The voice server starts in `UNCONFIGURED` if step 2 is missing or fails
schema validation. In `UNCONFIGURED`, only `/healthz`, `/state`,
`/bootstrap` are functional — every other endpoint returns 409.

Current implementation defaults that materially affect live behavior:

- `audio.max_utterance_seconds = 10`
- `audio.prebuffer_seconds = 2.5`
- `playback.cooldown_seconds = 2.0`
- `conversation.enabled = true`
- `conversation.max_consecutive_turns = 8`
- ESPHome bridge mode re-arms ambient streaming after connect, turn
  finish, turn error, abort, and forced idle reset.

---

## 7. Error and degraded-mode handling

| Failure | Detection | Reaction |
|---------|-----------|----------|
| Missing required secret for selected backend | `config.validate_for(backend)` at bootstrap or reload | `state.degraded = True`, `/state` reports it, HA surfaces a `degraded` status sensor. Affected pipeline stage refuses to run. |
| AU backend timeout / 5xx | per-call `asyncio.wait_for` with budget | abort turn, transition `PROCESSING → ERROR → IDLE`, log structured error. |
| OpenClaw 4xx/5xx / timeout | per-call budget | same as above. |
| TTS failure | per-call budget | same as above; optional fallback to a built-in synth in v2. |
| Cast device unreachable | `pychromecast` connection error | log, keep state `ERROR → IDLE`, surface in HA. No retries on the same turn. |
| WebSocket satellite disconnect | WS close event | revert to `IDLE` if mid-capture; otherwise no-op. `binary_sensor.connected` flips. |
| Configuration push during in-flight turn | bootstrap/reload check | reject with 409 unless `force=true`; default to apply on next idle. |

### ESPHome bridge-specific lifecycle notes

- In bridge mode, the Voice PE continuously streams ambient audio to a
  UDP port opened by Otto Voice.
- Otto Voice ignores device-side `wake_word_phrase` starts from ESPHome
  so the authoritative wake decision stays on the server, where pre-roll
  and a consistent state machine are available.
- LED/listening animations are only started for turns that Otto itself
  classifies as wake-triggered.
- When a turn closes or the orchestrator returns to `IDLE`, the bridge
  explicitly emits the voice-assistant end events and `RUN_END`, then
  re-arms ambient streaming. This is required because the Voice PE can
  otherwise remain visually stuck in a processing/TTS phase.

---

## 8. Concurrency invariants

- At most ONE active utterance turn at a time per `satellite_id`. v1
  enforces this trivially since there's only one satellite, but the data
  structures (per-id ring buffer, per-id capture session) already
  support more.
- The wake detector runs on the same thread as ingest; it must process
  one 80 ms window in << 80 ms. openWakeWord's tiny model on CPU does
  this comfortably.
- TTS and AU backend calls run on the same loop but are awaited; they
  do NOT block ingest because ingest is on its own task.
- Playback is awaited end-to-end in the orchestrator; subsequent wake
  events during playback are ignored (state ≠ IDLE) and additionally
  during cooldown.

---

## 9. Repository layout

```
otto-voice/
├── LICENSE
├── README.md
├── docker-compose.yml
├── .env.example
├── .gitignore
├── docker/
│   ├── Dockerfile
│   └── healthcheck.sh
├── docs/
│   ├── architecture.md           ← this file
│   ├── state-machine.md
│   ├── deployment.md
│   ├── extensibility.md
│   ├── runbook.md
│   ├── spec-traceability.md
│   └── contracts/
│       ├── audio-transport.md
│       ├── local-control-api.md
│       ├── audio-understanding-backend.md
│       ├── gateway-connector.md
│       ├── tts-backend.md
│       └── ha-integration.md
├── server/
│   ├── pyproject.toml
│   ├── otto_voice/
│   │   ├── __init__.py
│   │   ├── main.py                            # App entrypoint (top-level glue)
│   │   ├── core/                              # base infrastructure (READMEs in each)
│   │   │   ├── README.md
│   │   │   ├── api.py                         # HA control REST + WS
│   │   │   ├── config.py                      # RuntimeConfig + ConfigStore
│   │   │   ├── events.py                      # WakeEvent / CaptureClip / …
│   │   │   ├── ingest.py                      # WebSocket audio ingress
│   │   │   ├── profiles.py                    # volume profiles + selector
│   │   │   ├── state.py                       # StateMachine + RuntimeState
│   │   │   └── wav.py                         # PCM16 ⇄ WAV codec helper
│   │   ├── capture/                           # rolling buffer + wake + utterance
│   │   │   ├── README.md
│   │   │   ├── ringbuffer.py                  # rolling 8s PCM16 buffer
│   │   │   ├── capture.py                     # CaptureSession
│   │   │   ├── silence.py                     # end-pointing detector
│   │   │   └── wakeword.py                    # openWakeWord wrapper + cooldown
│   │   ├── orchestration/                     # drives state machine + routing
│   │   │   ├── README.md
│   │   │   ├── orchestrator.py
│   │   │   ├── esphome_bridge.py              # Voice PE compat + LED signal sink
│   │   │   └── backends/
│   │   │       ├── audio_understanding/
│   │   │       │   ├── base.py
│   │   │       │   └── gemini.py
│   │   │       └── gateway/
│   │   │           ├── connector.py        # shared dispatch + response parsing
│   │   │           ├── openclaw.py         # OpenClaw provider request shape
│   │   │           ├── hermes.py           # Hermes provider request shape
│   │   │           └── event_builder.py
│   │   └── media_server/                      # output pipeline
│   │       ├── README.md
│   │       ├── server.py                      # one-shot MP3 HTTP host
│   │       ├── playback.py                    # pychromecast adapter
│   │       └── backends/
│   │           └── tts/
│   │               ├── base.py
│   │               ├── elevenlabs.py
│   │               ├── gemini.py
│   │               └── piper.py
│   └── tests/
│       ├── _ha_stubs.py                       # minimal homeassistant.* fakes
│       ├── conftest.py                        # PCM/WAV fixtures, SDK mock factory
│       └── unit/                              # 305 tests, 100% line + branch coverage
├── custom_components/
│   └── otto_voice/
│       ├── manifest.json
│       ├── const.py
│       ├── __init__.py
│       ├── config_flow.py
│       ├── coordinator.py
│       ├── api_client.py
│       ├── switch.py
│       ├── select.py
│       ├── number.py
│       ├── button.py
│       ├── sensor.py
│       └── binary_sensor.py
└── models/
    └── wakeword/
        └── README.md
```

---

## 10. Non-goals reinforced

- No multi-satellite orchestration in v1 (data model only).
- No local STT in v1 (interface only).
- No automatic profile selection in v1 (interface only, manual select).
- No TLS termination in-process; LAN-trust assumption per clarifications.
- No persistent storage of idle audio (memory-only ring buffer).
