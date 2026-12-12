# `otto_voice.orchestration` — drives the state machine

## Purpose

The conductor. Owns the per-satellite wake/capture pipeline, drives
the `core.StateMachine` through every transition, calls the
audio-understanding backend with the captured clip, builds a voice
event for the agent backend (via the gateway connector), hands the reply to a TTS adapter via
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
from otto_voice.orchestration.backends.gateway import (
    GatewayConnector, GatewayHttpConnector,
    GatewayError, GatewayAuthError, GatewaySessionError, GatewayTimeout,
    VoiceEvent, RoomContext, build_voice_event,
)
```

## Contracts implemented

| Module                          | Spec / contract                                       |
|---------------------------------|-------------------------------------------------------|
| `orchestrator.py`               | spec §5 (full E2E flow), §9.4 (decision rule), §12.4 (cooldown) |
| `esphome_bridge.py`             | spec §6 alt transport (ambient streaming via ESPHome) + LED-phase signal sink — `docs/contracts/esphome-bridge.md`, `docs/architecture.md §2 #19` |
| `backends/audio_understanding/` | spec §3.1, §9 — `docs/contracts/audio-understanding-backend.md` |
| `backends/gateway/`            | spec §3.3, §10 — `docs/contracts/gateway-connector.md` |

## Internal modules

| File / dir                                  | What it does |
|---------------------------------------------|--------------|
| `orchestrator.py`                           | The brain. Per-satellite `RingBuffer` + wake engine, single in-flight `CaptureSession`, wake-event queue, cooldown gate. `run()` consumes wake events and walks the state machine: `IDLE → WAKE_HIT → CAPTURING → PROCESSING → RESPONDING → COOLDOWN → IDLE`. Emits `signal_sink.notify_*` calls at each transition. |
| `esphome_bridge.py`                         | Optional. Connects to a Home Assistant Voice PE via `aioesphomeapi`, opens a UDP audio port, mirrors the orchestrator's turn lifecycle back to the device as `voice_assistant` events (so the LED ring shows listening / processing / speaking). Also implements `TurnSignalSink` so it can be wired in as the `signal_sink=` argument to `Orchestrator`. |
| `backends/audio_understanding/base.py`      | Pydantic `AudioClip` + `AudioUnderstanding` + `Background`. `AudioUnderstandingBackend` Protocol. JSON parser + `BackendError` / `BackendTimeout` / `BackendParseError`. |
| `backends/audio_understanding/gemini.py`    | `GeminiAudioUnderstandingBackend` — wraps captured PCM into WAV (using `core.wav.pcm16_to_wav`), submits to Gemini, parses JSON response into `AudioUnderstanding`. |
| `backends/gateway/connector.py`            | `GatewayHttpConnector` — POSTs to `/v1/chat/completions`, dispatching on `gateway.gateway_provider` to the OpenClaw or Hermes request builders. Owns the shared `voice_intercom_instruction()` block, response parsing (`choices[0].message.content`), `[VOICE_CONTINUE]` handling, and the error hierarchy. |
| `backends/gateway/openclaw.py`             | OpenClaw provider request shape: `x-openclaw-*` headers, `[VOICE_INTERCOM_API]` envelope, OpenClaw-specific notes addendum. See `docs/contracts/gateway-openclaw.md`. |
| `backends/gateway/hermes.py`               | Hermes provider request shape: `x-hermes-session-key` (memory) header, plain OpenAI-compatible body whose `messages` carry the selected chat's history followed by the voice turn, with the cosmetic `"hermes-agent"` as `model`; `fetch_sessions` + `find_session_id_by_session_key`/`_by_id`/`_by_title` resolve the live session id from `GET /api/sessions`, `session_options` builds the console dropdown (ORCH-R6B), and `fetch_session_messages` + `build_history` read that session's recent transcript as read-only context history (ORCH-R6C). See `docs/contracts/gateway-hermes.md`. |
| `backends/gateway/event_builder.py`        | `build_voice_event(au, room, when) -> VoiceEvent` — formats the captured turn as `[Speaker via voice, tone: …, scene: …]: transcript` for the agent backend. |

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
                |    gateway/                   |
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

## Requirements

These requirements specify the end-to-end turn behaviour an
orchestration re-implementation must reproduce, plus the contracts it
imposes on AU, the agent gateway, TTS, playback, and the optional
ESPHome bridge. "Shall" is normative; "may" is permissive. Companion docs:
`docs/architecture.md §2 #7–#10, #19–#20`,
`docs/state-machine.md`, and the contract files under
`docs/contracts/`.

### Layering

- **ORCH-R1** `orchestration` shall depend on `core`, `capture`, and
  `media_server` (it constructs and drives all three). It shall not
  be imported by any of those packages.
- **ORCH-R2** Backend adapters (`backends/audio_understanding/*`,
  `backends/gateway/*`) live under `orchestration` because they are
  conceptually part of "understand and route". TTS adapters live
  under `media_server` because they are part of "synthesize and
  play".

### Per-satellite resources

- **ORCH-R10** The orchestrator shall hold one `RingBuffer` and one
  `WakeWordEngine` per `satellite_id`, both lazily constructed on
  first connect via `_ensure_satellite`. Disconnection shall drop
  these structures so a re-connect rebuilds them.
- **ORCH-R11** The ring buffer shall be sized to
  `RuntimeConfig.audio.ring_buffer_seconds` (default 8 s; range
  enforced by CORE-R12) at 16 kHz PCM16.
- **ORCH-R12** The wake engine factory provided at construction
  shall be called as `wake_engine_factory(satellite_id)`. Failures
  raised by the factory shall be logged but shall not crash the
  orchestrator; the satellite simply has no local wake until a
  reload re-initialises it.
- **ORCH-R13** At any time at most one `CaptureSession` shall be
  in flight, regardless of how many satellites are connected. v1
  also enforces single-satellite at the ingest layer (CORE-R53);
  ORCH-R13 remains true even after that gate is lifted in v2.

### Frame intake and wake decision

- **ORCH-R20** `on_audio_frame(satellite_id, pcm16)` shall:
   1. append the frame to that satellite's ring buffer (if known);
   2. if a `CaptureSession` is in flight for the same satellite,
      feed the frame into the session and finalize the capture when
      `session.is_done()`;
   3. otherwise, only when `state.can_accept_wake()` is `True`,
      feed the frame to that satellite's wake engine.
- **ORCH-R21** A wake hit shall be admitted iff (a) the engine
  emits a `WakeEvent` whose `confidence >= wakeword.confidence_threshold`
  and (b) the orchestrator-owned `CooldownGate` admits it. Rejected
  hits shall be silently dropped.
- **ORCH-R22** Admitted wake events shall be enqueued onto a
  bounded `asyncio.Queue` (size 8) consumed by `run()`. Frame intake
  shall not block on the consumer.
- **ORCH-R23** `start_capture(satellite_id)` shall provide an
  alternate, non-wake entrypoint: it shall ensure the satellite's
  resources exist, return `False` when `state.can_accept_wake()` is
  `False`, otherwise extract the prebuffer and begin a capture
  session marked `wake_triggered=False`. This is a forward-compat
  seam for upstream surfaces that decide to record themselves; the
  ESPHome bridge does **not** use it (server-side wake is the only
  capture trigger in bridge mode, ORCH-R82).
- **ORCH-R38** `start_wake_stream(satellite_id)` shall provide an
  *ambient wake-streaming* entrypoint used by the console microphone
  "wake word" test: it shall return `False` when
  `state.can_accept_wake()` is `False`, otherwise ensure the satellite's
  resources (ring buffer + wake engine) exist **without** beginning a
  capture, so that frames subsequently delivered via `on_audio_frame`
  run through real wake-word detection — a wake hit then drives the full
  pipeline exactly like an external device. Unlike `start_capture`
  (ORCH-R23) it neither opens a capture nor sets the force flag, so the
  normal directed/intelligible decision applies to the resulting turn.

### Turn lifecycle (state-machine driver)

The orchestrator shall walk every transition in
`docs/state-machine.md` exactly. Implementation rules below pin the
side effects.

- **ORCH-R30** `IDLE → WAKE_HIT`: on admitted wake, the orchestrator
  shall call `state.record_wake(wake.timestamp)` then
  `state.transition(WAKE_HIT)`.
- **ORCH-R31** `WAKE_HIT → CAPTURING`: the orchestrator shall
  extract the most recent `audio.prebuffer_seconds` from the ring
  buffer, construct a `SilenceDetector` from
  `audio.silence`, construct a `CaptureSession` with the prebuffer
  and `audio.{min_speech_ms, max_utterance_seconds}` and the
  configured `room.id`, then call `state.transition(CAPTURING)`,
  then `signal_sink.notify_capture_started(wake_triggered=...)`.
- **ORCH-R32** `CAPTURING → PROCESSING`:
   - `(silence) → PROCESSING`: when `session.is_done()` and
     `seal()` returns `OK`, the orchestrator shall transition to
     `PROCESSING` and call `signal_sink.notify_processing_started()`.
   - `(timeout) → PROCESSING`: when `seal()` returns `TIMEOUT`,
     same as above.
   - `(min_speech_unmet) → ERROR → IDLE`: when `seal()` returns
     `TOO_SHORT`, the orchestrator shall route through `ERROR`
     (reason `"capture_too_short"`) then `IDLE`, calling
     `signal_sink.notify_turn_error("capture_too_short")` and
     `force_idle_reset()`.
   - `(ws_disconnect) → ERROR`: on a satellite disconnect during
     capture, the orchestrator shall fail the in-flight session
     (`reason="satellite_disconnect"`).
- **ORCH-R33** `PROCESSING → RESPONDING`: the orchestrator shall
  build an `AudioClip` from the `CaptureClip`, await
  `au_backend.understand(clip)`, and:
   - on `BackendError(code, ...)`: `→ ERROR(reason="au_error:<code>")
     → IDLE`, with `notify_turn_error` + `force_idle_reset`.
   - on AU success but `is_intelligible_speech == False` OR
     `is_directed_at_assistant == False`: record the understanding
     into state, call `notify_turn_finished()` (the turn was a
     legitimate dropped non-command, not an error from the user's
     perspective), then `→ ERROR(reason="not_directed_or_unintelligible")
     → IDLE`. The ERROR routing satisfies CORE-R21 (PROCESSING→IDLE
     direct is not allowed).
   - on AU success and the decision rule passes: record the
     understanding, build the `VoiceEvent` via `build_voice_event`,
     await `gateway.submit_voice_event(session_key, event)`,
     handle `GatewayError` like AU errors (`reason="gateway_error:<code>"`),
     and proceed to `_respond(reply, au)`.
- **ORCH-R34** `RESPONDING → COOLDOWN`: in `_respond(reply, au)`:
   1. If `reply` is empty or contains the literal `"NO_REPLY"`:
      call `notify_turn_finished()`, then route
      `→ ERROR(reason="no_reply") → IDLE`. This is a soft end, not
      a true error; the agent declined to speak.
   2. Else: `state.transition(RESPONDING)`,
      `notify_tts_started(reply)`, await `tts.synthesize(req)`,
      handle `TtsError` like other backend errors.
   3. Publish the MP3 via `media.publish(audio, mime)` (returns a
      LAN URL), determine the output device (state snapshot
      `output_device` or `playback.default_device`; missing →
      `ERROR(reason="no_output_device")`), resolve the active volume
      via `_select_playback_volume(au)` (ORCH-R40/R41/R42), and call
      `player.play(device, url, content_type=mime, volume=volume)`.
   4. On `PlaybackResult.ok == False`, route
      `→ ERROR(reason="playback_failed:<detail>") → IDLE`.
   5. On success: `notify_turn_finished()`,
      `state.transition(COOLDOWN)`, sleep
      `playback.cooldown_seconds` seconds, call
      `cooldown_gate.force_block()` so the wake engine cannot fire
      on tail audio, then `state.transition(IDLE)` and
      `force_idle_reset()`.
- **ORCH-R35** Every error path that walks `* → ERROR → IDLE` shall
  call `signal_sink.notify_turn_error(detail)` *before* the
  ERROR transition (so the bridge sees the failure in the same
  visual frame as the state change) and `force_idle_reset()` after
  the IDLE transition.
- **ORCH-R36** `run()` shall consume `WakeEvent`s in a loop. An
  uncaught exception in handling shall (a) be logged, (b) only
  drive `→ ERROR → IDLE` when the state is *not* already `IDLE`
  (because `IDLE → ERROR` is illegal per CORE-R21), and (c)
  always call `force_idle_reset()`. The same recovery applies to
  uncaught exceptions inside the turn task (ORCH-R37).
- **ORCH-R37** Turn processing (seal → AU → gateway → TTS →
  playback → cooldown) shall run on a **dedicated asyncio task**,
  spawned when the in-flight capture completes. The audio-frame
  path (`on_audio_frame`) must never block on backend calls
  (architecture §8): the completed session is detached synchronously
  and the frame handler returns immediately. `wait_turn()` awaits
  the in-flight turn task (test/diagnostic surface).
- **ORCH-R38** When the selected AU or TTS backend is unusable
  (constructed as `None` because its config section or API key is
  missing), the server runs **degraded** and the affected stage
  shall *refuse to run*: the turn aborts with reason
  `au_unavailable` / `tts_unavailable` without calling any backend
  (architecture §7). The cooldown gate shall be constructed from
  `wakeword.cooldown_seconds` (the wake-debounce knob), not
  `playback.cooldown_seconds` (the post-playback delay).
- **ORCH-R39** When an `event_broadcaster` is wired (main.App passes
  `ControlApi.broadcast_event`, CORE-R85), the orchestrator shall
  emit the documented `/events` types: `wake` (on each admitted
  wake), `transcript` (after every recorded understanding),
  `playback` (`phase: start|end|fail` around `player.play`), and
  `error` (on every hard abort and on internal recovery). Soft ends
  (dropped non-commands, NO_REPLY, silent follow-up) emit no
  `error` event. Broadcaster failures never break the turn.

### Volume resolution

`_select_playback_volume(au)` resolves the active volume once per turn,
immediately before `player.play(...)`, in one of three modes driven by
config:

- **ORCH-R40** When `playback.profile_enabled` is True the orchestrator
  shall consult `profile_selector.select(ctx)` exactly once per turn.
  `ctx` shall carry `default_profile=playback.default_profile`,
  `user_selected_profile=state.snapshot().volume_profile`,
  `measured_loudness=loudness_monitor.current_rms`,
  `quiet_max`/`normal_max` from
  `playback.auto_volume.thresholds`, `last_scene_summary=au.scene`,
  and `room_id=room.id`. The selected name is validated via
  `get_profile`; the volume passed to `player.play(...)` shall be the
  configurable `playback.profile_volumes.volume_for(selected_name)`
  (defaults match the static registry), and the orchestrator shall
  reflect the chosen profile into runtime state
  (`set_volume_profile(name)` + `set_volume(volume)`) so the
  console / HA show the volume actually in effect.
- **ORCH-R41** When `playback.profile_enabled` is False the orchestrator
  shall bypass profiles entirely and pass the runtime manual slider
  value `state.snapshot().volume` to `player.play(...)`. (This is the
  "manual volume only" mode; profiles are not consulted.)
- **ORCH-R42** Automatic profile selection: `main.py` shall wire an
  `AutoProfileSelector` (instead of `ManualProfileSelector`) when
  `playback.auto_volume.enabled` is True, and a `LoudnessMonitor`
  built from `playback.auto_volume.measure_interval_seconds` and
  `report_interval_seconds`. The three auto-selectable levels are
  `quiet` (night), `normal` (day) and `loud` (party). In
  `on_audio_frame`, while the server is IDLE (ambient, between-turn
  audio), the orchestrator shall feed the frame to
  `loudness_monitor.observe(...)`; on a report tick it shall log the
  RMS + mapped profile (+ scene) at INFO and broadcast a `loudness`
  event (`{rms, profile, scene}`). Both selector and monitor are
  rebuilt on every `_on_bootstrap` so a config reload takes effect.

### Audio-understanding backend contract (`backends/audio_understanding/`)

Implements `docs/contracts/audio-understanding-backend.md`.

- **ORCH-R50** `AudioClip` shall carry: `pcm16: bytes`,
  `sample_rate_hz: int = 16000`, `channels: int = 1`,
  `captured_at: datetime`, `duration_ms: int`, `satellite_id: str`,
  `room_id: str`. The orchestrator shall populate every field from
  the matching `core.events.CaptureClip`.
- **ORCH-R51** `AudioUnderstanding` shall carry: `speaker`, `heard`,
  `tone`, `background.{type, detail}`, `actions: list[str]`,
  `scene`, `is_intelligible_speech: bool`,
  `is_directed_at_assistant: bool`. Defaults shall be empty
  strings/lists / `Background(type="unknown", detail="")` for
  optional fields; the two booleans are required.
- **ORCH-R52** `parse_understanding_json(blob)` shall accept either
  a JSON string or a `dict` and return a validated
  `AudioUnderstanding`. Failures shall raise `BackendParseError`
  whose `code == "PARSE"`.
- **ORCH-R53** `AudioUnderstandingBackend` shall be an async
  Protocol with `name: str` and
  `understand(clip, *, budget_ms=8000) -> AudioUnderstanding`.
  Implementations shall raise `BackendTimeout("TIMEOUT", ...)` when
  the call exceeds `budget_ms` and `BackendError(code, detail)` for
  every other failure.
- **ORCH-R54** `GeminiAudioUnderstandingBackend` shall (a) wrap the
  PCM clip into a WAV envelope via `core.wav.pcm16_to_wav`, (b)
  send it as an `audio/wav` part alongside the strict-JSON prompt,
  (c) request `response_mime_type="application/json"` with a low
  temperature, and (d) parse the response via
  `parse_understanding_json`, stripping any markdown fence
  wrapping. Missing SDK at runtime shall raise
  `BackendError("MISSING_SDK", ...)`; an empty response shall raise
  `BackendError("EMPTY", ...)`.

### Gateway connector contract (`backends/gateway/`)

Implements `docs/contracts/gateway-connector.md`. The connector talks
to one of two upstream gateways selected by
`gateway.gateway_provider`:

- `"openclaw"` (default) — the documented OpenClaw Gateway
  OpenAI-compatible HTTP API.
- `"hermes"` — the Hermes Gateway, also OpenAI-compatible but with a
  simpler header surface and no in-band envelope.

The connector itself is provider-agnostic; provider-specific request
shapes live in `gateway/openclaw.py` and `gateway/hermes.py`.

- **ORCH-R60** `VoiceEvent` shall be a Pydantic model with `text:
  str` and `metadata: dict[str, Any]`.
- **ORCH-R61** `GatewayConnector` shall be an async Protocol with
  `submit_voice_event(session_key, voice_event, *, budget_ms=12000)
  -> GatewayReply` returning a structured reply (CONV-R40).
  The Protocol is provider-agnostic; concrete implementations
  dispatch on `gateway_provider`.
- **ORCH-R62** `GatewayHttpConnector` shall `POST` to
  `{base_url}/v1/chat/completions` for *both* providers. Headers
  and body are provider-specific (ORCH-R63 / ORCH-R67); response
  parsing and error handling are shared (ORCH-R64 / ORCH-R65).
- **ORCH-R63** When `gateway_provider == "openclaw"` the request
  shall include headers:
   - `Authorization: Bearer <gateway_token>`,
   - `x-openclaw-session-key: <session_key>` (per-call session
     routing — the dynamic header),
   - `x-openclaw-message-channel: <message_channel>` (default
     `telegram`),
   - `x-openclaw-model: <override>` only when configured.
  The body shall follow the OpenAI-compatible shape
  `{"model": agent_target, "messages": [{"role":"user",
  "content": "<envelope>"}]}` where `<envelope>` is the literal
  prefix `[VOICE_INTERCOM_API] ` followed by `voice_event.text`,
  followed by an `[VOICE_INTERCOM_INSTRUCTION:]` block (ORCH-R6A)
  and an OpenClaw-specific addendum forbidding the receiving
  session from invoking local OpenClaw TTS tools (`speak.py`,
  exec-based TTS) or replying with `NO_REPLY`.
- **ORCH-R64** Response handling shall be identical for both
  providers: HTTP `401/403` shall raise `GatewayAuthError`;
  `404/409` shall raise `GatewaySessionError`; other `>= 400`
  shall raise `GatewayError("HTTP_<status>", detail)`. The error
  body shall never be discarded: every error's `detail` is
  `http <status>` plus the upstream `error.code` / `error.message`
  (or a body excerpt), and it shall be logged at WARNING. Secrets
  (the bearer token) shall never be logged. A
  timeout (asyncio or aiohttp) shall raise `GatewayTimeout`.
  Transport errors shall raise `GatewayError("TRANSPORT", ...)`.
- **ORCH-R65** On HTTP 200, regardless of provider, the connector
  shall extract `payload["choices"][0]["message"]["content"]`,
  validate it is a string, strip any leading `[[reply_to_…]]`
  artifact, then run the conversation-marker pipeline (CONV-R10..R13,
  CONV-R51) and return an `GatewayReply`. Missing/non-string
  content (including an empty `choices` list) shall raise
  `GatewayError("BAD_RESPONSE", ...)`.
- **ORCH-R66** `build_voice_event(au, room, when)` shall produce a
  `VoiceEvent` whose:
   - `text` follows the template
     `[<Speaker> via voice, tone: <t>, background: <b>[ (<d>)],
     actions: <a>, scene: <s>]: <transcript>`. When `speaker`
     resolves to `"unknown"`, the leading tag becomes
     `[Voice user, …]:`. The `actions` clause is omitted when no
     actions are detected; the `(detail)` is omitted when blank.
   - `metadata` carries the structured tuple:
     `speaker, tone, scene, background={type, detail}, actions[],
     transcript, room_id, room_name, captured_at` (ISO-8601). The
     orchestrator does not currently send metadata over the wire,
     but ORCH-R66 locks the in-process shape so a richer connector
     can use it without touching the builder. Both providers
     receive the same `voice_event.text`; only the body wrapping
     differs (ORCH-R63 vs ORCH-R67).
- **ORCH-R67** When `gateway_provider == "hermes"` the request
  shall include headers:
   - `Authorization: Bearer <gateway_token>`,
   - `x-hermes-session-key: <session_key>` — scopes the agent's
     **memory** (a stable per-channel identifier the deployment binds
     to a memory scope); it does NOT select the live session,
   - `x-hermes-session-id` shall NOT be sent: Hermes refuses to bind
     a messaging-owned session from the API server (HTTP 409
     `permission_denied`); the selected chat is context only
     (ORCH-R6C),
   - `Content-Type: application/json`.
  No `x-openclaw-*` header shall be sent. `message_channel` is ignored
  (the Hermes Gateway does not consume it).
- **ORCH-R68** When `gateway_provider == "hermes"` the request body
  shall be `{"model": "hermes-agent", "messages":
  [<history…>, {"role":"user", "content":
  "<voice_event.text>\n\n<instruction>"}]}`
  where `<history…>` is the optional context of ORCH-R6C (absent
  when there is none) and `<instruction>` is the same `[VOICE_INTERCOM_INSTRUCTION:]`
  block produced by ORCH-R6A. The `model` field is the literal
  cosmetic identifier `"hermes-agent"` — the Hermes API server
  selects the actual LLM server-side, so `backend_model_override`
  is not consumed by this provider.
  Unlike OpenClaw, no `[VOICE_INTERCOM_API]` prefix and no
  OpenClaw-specific tool-restriction addendum is added; the
  Hermes deployment may layer additional system-level prompting
  on top.
- **ORCH-R69** The connector shall reuse the same `_parse_response`
  logic for both providers. The `[VOICE_CONTINUE]` marker detection
  and stripping (CONV-R10..R13, CONV-R51) shall apply uniformly:
  any provider whose LLM emits the marker triggers conversation
  mode in the orchestrator.
- **ORCH-R6A** A shared helper `voice_intercom_instruction()` (in
  `gateway/connector.py`)
  shall return the provider-agnostic instruction text appended to
  every outbound request body (both OpenClaw and Hermes). The
  helper shall, at minimum, instruct the receiving agent to:
   - return its reply as plain text only;
   - not invoke its own TTS tooling (the voice intercom handles
     playback);
   - emit the literal `[VOICE_CONTINUE]` token anywhere in the
     reply when it wants the microphone re-opened for one more
     turn (conversation mode, CONV-R42).
  Because both providers share this helper, the `[VOICE_CONTINUE]`
  protocol works identically regardless of `gateway_provider`.
- **ORCH-R6B** Hermes context-session resolution. Before each chat
  completion the Hermes connector shall list sessions by
  `GET {base_url}/api/sessions?source=<hermes_session_source>&limit=50`
  (Bearer auth, accepting either a `data` or `sessions` array) and
  resolve the live session `id` whose chat is the context of the voice
  turn, trying in order:
  1. **By `session_key`** (primary, automatic): the most-recently-active
     live session whose Hermes `session_key` ends with the
     `chat_id:thread_id` suffix of Otto's `gateway.session_key` (e.g.
     Otto `telegram:-1001234567890:1` matches Hermes
     `agent:main:telegram:group:-1001234567890:1`). This is robust to
     chat_type/prefix differences and needs no manual pick, so a group
     chat resolves automatically and follows the chat across new
     conversations. Requires Hermes to expose `session_key` in the
     sessions list.
  2. **By picked `id`** (`gateway.hermes_session_id`), if it names a live
     session — the operator's Control Web Console pick.
  3. **By picked `title`** (`gateway.hermes_session_title`): the
     most-recently-active live session with that title (covers Hermes
     rotating the id for a new conversation).
  The resolved `id` selects the transcript read by ORCH-R6C (it is
  never sent as `x-hermes-session-id`);
  `hermes_session_source` defaults to `telegram`. When there is nothing
  to match on (no `session_key`, no picked id, no title) no lookup
  happens. A failed lookup (transport error, non-2xx) or no matching live
  session shall **degrade to memory-only** (log a warning with the
  returned sessions, read no chat context) rather than fail the turn. The
  fetch, matchers (`find_session_id_by_session_key` / `_by_id` /
  `_by_title`), and `session_options` (console dropdown) live in
  `gateway/hermes.py`; the console picker endpoint
  (`GET /api/hermes/sessions`) is wired by `main` so `webadmin` stays
  core-only (WEB-R1).
- **ORCH-R6C** Hermes read-only chat context. The voice turn shall be
  answered *with the context of* the session resolved by ORCH-R6B, as
  if Otto were a participant of that chat; the reply is returned to
  Otto (spoken). The chat-completion call shall not write to that
  session (posting an exchange back is ORCH-R6E):
  1. It reads the newest `gateway.hermes_context_messages` rows
     (default 40; `0` disables) with
     `GET {base_url}/api/sessions/<id>/messages?limit=<n>&order=latest&inline_images=false`
     (Bearer auth).
  2. `build_history` keeps only `user` / `assistant` rows with visible
     text (tool rows, `display_kind` rows and empty rows are dropped),
     orders them by `timestamp` and merges same-role neighbours.
  3. Recent voice exchanges (at most 6, at most 30 minutes old, kept in
     memory per `session_key`) are appended, so a conversation-mode
     follow-up knows what was just said by voice.
  4. The history is sent as the leading `messages` of the chat
     completion; it starts with a `user` turn, and a trailing `user`
     turn is folded into the voice turn so roles strictly alternate.
  A failed or refused transcript read shall degrade to a turn without
  chat context (warning logged with the upstream error detail), never
  fail the turn. A voice exchange whose ORCH-R6E post is already in
  the transcript shall not be replayed from memory as well (step 3
  skips it), so the model sees each exchange once.
- **ORCH-R6D** Voice memory outlives reloads. The recent voice exchanges
  of ORCH-R6C.3 shall be held by a `VoiceMemory` that the App creates
  once per process and hands to every `GatewayHttpConnector` it builds.
  A reload (`POST /api/config`, `/reload`, a console settings change)
  or a soft restart (`/control/restart`) rebuilds the connector but
  keeps the memory, so changing a setting mid-conversation does not
  make Otto forget what was just said. Only a restart of the server
  process starts with an empty memory.
- **ORCH-R6E** Post voice exchanges into the chat (Hermes only, off by
  default). When `gateway.hermes_post_voice` is true and
  `gateway.hermes_webhook_url` + `gateway.hermes_webhook_secret` are
  set, every answered voice turn (non-empty reply) shall produce exactly
  one post to that Hermes webhook route, in the background so the
  spoken reply is not delayed:
  1. Body: JSON `{"event_type": "otto_voice", "text", "chat_id",
     "thread_id", "speaker", "request", "answer"}`. `text` is
     `🎙 <speaker> (voice): <transcript>` + newline +
     `🔊 <hermes_post_assistant_name>: <answer>` (unknown speaker →
     `Someone`; the answer has `[VOICE_CONTINUE]` stripped).
     `chat_id` / `thread_id` come from a `telegram:<chat>[:<thread>]`
     `session_key` (thread `1`, a forum's General topic, is sent as
     none; any other key sends both empty).
  2. Signed like Hermes' generic webhook V2: `X-Webhook-Timestamp`
     (epoch seconds) and `X-Webhook-Signature-V2` = hex
     HMAC-SHA256(secret, `<timestamp>.<body>`).
  3. A refused or unreachable post is logged as a warning and never
     fails the turn. Posting on without a url or secret logs a warning
     and posts nothing.
  4. The route (`deliver_only: true`, `mirror_to_session: true`) makes
     Hermes post `text` to the chat and append it to the chat session as
     a `user` row headed `[Webhook delivery: <route>]`. `build_history`
     splits such a row back into a `user` request
     (`[<speaker> via voice]: <transcript>`) and an `assistant` answer.
  Only voice turns are posted; text-chat messages are already in the
  chat and are never re-posted. `/state.post_voice_to_chat` reports the
  setting; Home Assistant toggles it with
  `switch.otto_voice_post_voice_to_chat`.

### Turn signal sink (`TurnSignalSink`)

- **ORCH-R70** `TurnSignalSink` shall be a Protocol with six async
  methods: `notify_capture_started(*, wake_triggered: bool)`,
  `notify_processing_started()`, `notify_tts_started(text: str)`,
  `notify_turn_finished()`, `notify_turn_error(detail: str)`,
  `force_idle_reset()`. Each method's call site is enumerated in
  ORCH-R31..R35.
- **ORCH-R71** When no sink is wired (`signal_sink=None`), every
  notification shall be a no-op. The orchestrator shall never
  inspect the sink's return values; failures inside a sink method
  shall not be allowed to break the turn (implementations of the
  sink are responsible for swallowing their own errors).
- **ORCH-R72** A future surface (HA media_player, dashboard
  WebSocket, etc.) implementing `TurnSignalSink` shall require *no*
  changes to the orchestrator.

### ESPHome compatibility bridge (`esphome_bridge.py`)

This module is a migration aid for an existing Home Assistant Voice
PE device. It is *optional* and activated by `OTTO_ESPHOME_HOST`.

- **ORCH-R80** The bridge shall connect to the configured ESPHome
  device via `aioesphomeapi` using the documented host, port,
  password, and noise-PSK. It shall use `ReconnectLogic` so the
  bridge survives device restarts.
- **ORCH-R81** The bridge shall open a UDP datagram listener on a
  free local port and forward every received datagram as a PCM16
  frame to the orchestrator via the injected `on_frame(satellite_id,
  bytes)` callback. The chosen UDP port shall be returned from the
  ESPHome `voice_assistant_start` handshake so the device knows
  where to send audio.
- **ORCH-R82** The bridge shall ignore device-side wake-word starts
  (i.e. `wake_word_phrase` non-empty in `_handle_start`). Server
  ownership of the wake decision is required so that pre-roll
  extraction and the canonical state machine remain authoritative.
- **ORCH-R83** The bridge shall implement `TurnSignalSink` so that
  it can be passed as `signal_sink=` to the `Orchestrator`. Its
  notifications shall be translated to the corresponding ESPHome
  `voice_assistant_event` types:
   - `notify_capture_started(wake_triggered=True)` →
     `RUN_START`, `STT_START`, `STT_VAD_START`. When
     `wake_triggered=False` the bridge shall NOT emit those events
     (ambient streams must not flash the listening LEDs).
   - `notify_processing_started()` → `STT_VAD_END` (if listening),
     `STT_END("processing...")`, `INTENT_START`.
   - `notify_tts_started(text)` → close listening/intent if open,
     then `TTS_START(text=...)`.
   - `notify_turn_finished()` and `notify_turn_error(detail)` → close
     any open phase events then emit `TTS_END` and `RUN_END`.
   - `force_idle_reset()` → same close-up routine, even if no turn
     is in flight (idempotent).
- **ORCH-R84** After every turn close (success, error, abort, or
  forced reset) the bridge shall re-arm ambient streaming on the
  device by toggling the discovered ambient-record switch (or
  pressing the voice-assistant button as fallback). This is required
  because the Voice PE otherwise stays visually stuck after a turn.
- **ORCH-R85** Bridge failures (entity discovery, event send, UDP
  listener) shall be logged at WARNING but shall not propagate to
  the orchestrator.

### Test-message injection

- **ORCH-R90** `Orchestrator.inject_understanding(au, *, satellite_id)`
  shall run a *simulated* `AudioUnderstanding` through the real
  pipeline, used by the Control Web Console test-message flow. It shall
  return `False` without side effects when the state machine is not
  `IDLE` (never clobbering an in-flight turn); otherwise it shall drive
  `IDLE→WAKE_HIT→CAPTURING→PROCESSING` and run the shared
  `_process_understanding` path (the same directed/intelligible filter,
  voice-event build, gateway, TTS, playback, and cooldown as a real
  capture) on a background task, returning `True`. Conversation
  follow-up shall be **disabled** for an injected turn (there is no live
  microphone on the synthetic satellite), so a `[VOICE_CONTINUE]` reply
  ends the chain at `IDLE` instead of opening a follow-up capture.
  Unexpected exceptions in the background turn shall be recovered to
  `IDLE` (same `_recover_from_exception` path as a real turn).
- **ORCH-R91** `Orchestrator.end_capture(satellite_id)` shall
  force-finalize an in-flight capture for `satellite_id` — sealing the
  streamed audio and running the turn on its own task, exactly as the
  frame path does when a capture completes naturally — and return
  `False` when there is no matching active capture in `CAPTURING`. It is
  the companion to `start_capture` (which opens a capture without
  wake-word detection) used by the Control Web Console microphone
  injection: `start_capture("console-mic", force=…)`, stream PCM16
  frames via `on_audio_frame`, then `end_capture("console-mic")`. This
  exercises the whole pipeline (capture, understanding, gateway, TTS,
  playback) except wake-word detection. `start_capture`'s `force` flag
  (default `False`) makes the resulting turn skip the directed/
  intelligible drop, so a test utterance reaches the agent even when the
  AU marks it `is_directed_at_assistant=false`. The flag rides the
  capture markers and is reset on detach/fail so it never leaks into a
  later wake-triggered turn. Because the mic streams only while
  recording, the console drops the mic satellite's ring buffer between
  sessions via `Orchestrator.drop_satellite(satellite_id)` (forgets the
  ring + wake engine) so the next session's pre-roll starts clean
  instead of replaying the stale tail of the previous utterance.

### Conversation mode

A "conversation mode" is the ability of the LLM (via the gateway
connector, either provider) to
request that the microphone re-open immediately after the assistant
finishes speaking, so the user can continue talking without saying the
wake word again. The signal is in-band: a literal `[VOICE_CONTINUE]`
token in the gateway reply text. Companion docs: `docs/state-machine.md
§Conversation mode`, `docs/contracts/gateway-connector.md
§Conversation continuation`.

- **CONV-R10** The orchestrator shall recognize the literal token
  `[VOICE_CONTINUE]` (case-sensitive, exact match) anywhere in the
  gateway reply text as the conversation-continue signal.
- **CONV-R11** The marker shall be stripped from the reply text
  *before* it is passed to `tts.synthesize(...)`. The user must never
  hear the marker itself.
- **CONV-R12** A reply that is *only* `[VOICE_CONTINUE]` (i.e. empty
  after stripping and trimming whitespace) shall be treated as
  `NO_REPLY` (soft-end the turn) and shall **not** trigger a
  follow-up capture.
- **CONV-R13** When the reply contains both `NO_REPLY` and
  `[VOICE_CONTINUE]`, `NO_REPLY` shall win: the marker is stripped
  for cleanliness but no follow-up capture is opened.
- **CONV-R20** A new direct state-machine transition
  `COOLDOWN → CAPTURING` shall be honoured (added to the table in
  `core.state` and `docs/state-machine.md`). It is taken **only** on
  the conversation-continue path; the normal `COOLDOWN → IDLE`
  remains the default.
- **CONV-R21** The follow-up capture shall be suppressed when the
  state machine has `muted == True` or no satellite is currently
  connected (`satellite_connected == False`). In either case the
  orchestrator shall log `conversation suppressed (<reason>)` at
  INFO and route `COOLDOWN → IDLE` as normal.
- **CONV-R22** The state machine shall expose
  `conversation_depth: int` (see CORE-R28). The orchestrator shall
  call `state.increment_conversation_depth()` immediately after
  transitioning `COOLDOWN → CAPTURING` for a follow-up turn. Any
  transition into `IDLE` shall reset the counter to `0` (handled in
  `state.transition()` per CORE-R28).
- **CONV-R30** After a successful playback in `_respond()` the
  orchestrator shall, in this order:
   1. `notify_turn_finished()` and `state.transition(COOLDOWN)`
      (unchanged from ORCH-R34);
   2. `await asyncio.sleep(playback.cooldown_seconds)` (unchanged —
      protects against TTS tail);
   3. if conversation-continue was signalled by the connector AND
      `state.snapshot().conversation_depth + 1 <=
      conversation.max_consecutive_turns` AND the gate in CONV-R21
      admits: skip the call to `cooldown_gate.force_block()`, open
      a fresh `CaptureSession` for the original `satellite_id` with
      a *zero-byte* prebuffer, transition `COOLDOWN → CAPTURING`,
      call `state.increment_conversation_depth()`, and call
      `signal_sink.notify_capture_started(wake_triggered=True)`
      (per CONV-R60);
   4. otherwise take the existing path: `force_block()` →
      `transition(IDLE)` → `force_idle_reset()`.
- **CONV-R31** When the chain breaks because
  `conversation_depth + 1 > conversation.max_consecutive_turns`
  the orchestrator shall log `conversation chain limit reached
  (depth=<n>)` at INFO and route `COOLDOWN → IDLE` normally.
- **CONV-R32** The follow-up capture shall reuse the existing
  per-satellite `RingBuffer` and `WakeWordEngine` (no resource
  churn). The wake engine's `feed()` continues to be called; its
  emissions are ignored while a `CaptureSession` is in flight (this
  is already the behaviour per ORCH-R20).
- **CONV-R33** If the follow-up capture seals as `TOO_SHORT` (user
  said nothing) the orchestrator shall route to `IDLE` via
  `ERROR(reason="conversation_too_short")` and shall call
  `notify_turn_finished()` (NOT `notify_turn_error`) — this is a
  normal end-of-conversation, not a fault. The `IDLE` transition
  resets `conversation_depth` to `0` per CORE-R28.
- **CONV-R34** If the follow-up capture's AU returns
  `is_directed_at_assistant == False` or
  `is_intelligible_speech == False` the orchestrator shall behave
  exactly as for a normal-turn dropped non-command (record + soft-end
  via `ERROR("not_directed_or_unintelligible") → IDLE` with
  `notify_turn_finished()`). The conversation chain ends.
- **CONV-R40** `GatewayHttpConnector.submit_voice_event` shall
  return `GatewayReply(text: str, conversation_continue: bool)`
  instead of a bare `str`. `text` is the marker-stripped speakable
  reply; `conversation_continue` is `True` iff the original payload
  contained `[VOICE_CONTINUE]` per CONV-R10..R13.
- **CONV-R41** The `GatewayConnector` Protocol shall be updated to
  return `GatewayReply`. `submit_voice_event` keeps its name and
  budget; only the return type changes. This is a breaking interface
  change relative to ORCH-R61; orchestrator code and tests are
  updated in lockstep.
- **CONV-R42** The outbound `[VOICE_INTERCOM_INSTRUCTION: ...]`
  block (the shared `voice_intercom_instruction()` helper in
  `gateway/connector.py`, appended by both provider builders per
  ORCH-R6A) shall additionally
  instruct the LLM that emitting the literal `[VOICE_CONTINUE]`
  token in its reply will keep the microphone open for one more
  turn. The exact wording is implementation detail; the requirement
  is that the instruction is sent.
- **CONV-R51** When `conversation.enabled == False` the
  marker-detection path in CONV-R10..R13 shall still run (so the
  marker is stripped from the spoken text and the user never hears
  it) but the connector shall force `conversation_continue = False`
  in the returned `GatewayReply`.
- **CONV-R60** The follow-up capture shall use
  `signal_sink.notify_capture_started(wake_triggered=True)` so the
  ESPHome bridge emits the standard listening events (RUN_START /
  STT_START / STT_VAD_START) and the device LEDs light up — the
  user gets the same "I'm listening" indicator as after a wake
  word. This intentionally overrides what would naively be
  `wake_triggered=False` (since no wake event happened) because the
  *user-facing* semantics of conversation mode is "the assistant is
  listening to you again". Bridge code is unchanged.
