# `otto_voice.core` — base infrastructure

## Purpose

`core` holds the modules every other component depends on. It owns:

- the **runtime configuration** model (Pydantic) and the on-disk store,
- the **state machine** that the rest of the system observes,
- the **WebSocket audio ingest** server that satellites stream into,
- the **HTTP control API** that Home Assistant talks to,
- the **volume profile registry** + selector protocol,
- the **internal event dataclasses** passed between components,
- the **PCM⇄WAV codec helper**.

Nothing in `core` imports from `capture`, `orchestration`, or
`media_server`. That direction is enforced by file location: if a
`from ..capture` or `from ..media_server` ever appears here, it's a
layering bug.

## Public API (what to import)

```python
from otto_voice.core import (
    # config
    RuntimeConfig, ConfigStore,
    GatewayConfig, AudioUnderstandingConfig, TtsConfig,
    AudioConfig, SilenceConfig, WakeWordConfig, PlaybackConfig, RoomConfig,
    GeminiAuConfig, GeminiTtsConfig, ElevenLabsTtsConfig, PiperTtsConfig,

    # state
    StateMachine, RuntimeState, StateSnapshot, IllegalTransition,

    # audio ingress
    IngestServer, IngestConfig,

    # control plane
    ControlApi,

    # profiles
    VolumeProfile, PROFILES, get_profile, profile_for_loudness,
    PROFILE_SCENES, scene_for_profile,
    ProfileSelector, ManualProfileSelector, AutoProfileSelector,
    SelectionContext,

    # event types
    WakeEvent, CaptureClip, PlaybackEvent, SatelliteConnection,

    # codec helper
    pcm16_to_wav,
)
```

## Contracts implemented

| Module        | Contract document                                    |
|---------------|------------------------------------------------------|
| `api.py`      | `docs/contracts/local-control-api.md`                |
| `ingest.py`   | `docs/contracts/audio-transport.md` (server side)    |
| `state.py`    | `docs/state-machine.md`                              |
| `config.py`   | `docs/contracts/ha-integration.md` (bootstrap shape) |
| `profiles.py` | spec §13 + `docs/extensibility.md` (v3 selector seam)|

## Internal modules

| File             | What it does |
|------------------|--------------|
| `api.py`         | `aiohttp` REST + WS for HA. `/healthz`, `/state`, `/bootstrap`, `/reload`, every `/control/*`, `WS /events`. Validates payloads, writes to `ConfigStore`, calls `on_bootstrap` / `on_restart` / `on_test_announcement` callbacks supplied by `main.App`. |
| `config.py`      | Pydantic `RuntimeConfig` (with `GatewayConfig`, `AudioUnderstandingConfig`, `TtsConfig`, `AudioConfig`, `WakeWordConfig`, `RoomConfig`, …). `ConfigStore` persists JSON to `/config/runtime.json` mode `0600`. `required_secrets()` lists which secret slots are missing for the active backends so HA can show the `degraded` sensor. |
| `events.py`      | Dataclasses passed between components: `WakeEvent`, `CaptureClip`, `PlaybackEvent`, `SatelliteConnection`. |
| `ingest.py`      | WebSocket server on port 8765. Single-satellite admission, `hello` handshake, PCM16 frame validation, server→client status messages. Hands raw frames to a `FrameHandler` callback. |
| `profiles.py`    | `silent / quiet / normal / loud` volume profiles + `ProfileSelector` Protocol. v1 ships `ManualProfileSelector` which always returns the configured default; v3 swaps in an automatic selector without touching anyone's wiring. |
| `state.py`       | `RuntimeState` enum + `StateMachine` with explicit transition table (`docs/state-machine.md`). Snapshot serializer (`as_json`) drives `/state` and the WS push. Listeners for change broadcast. |
| `wav.py`         | `pcm16_to_wav(pcm, sample_rate, channels)` codec helper. Used by both `orchestration` (Gemini AU input) and `media_server` (TTS output transcode). Lives here so neither caller depends on the other. |

## How `core` interplays with the rest

```
                      +---------------------+
                      |       core          |
                      |---------------------|
                      |  config             |
                      |  state              |
       HA <—REST/WS—> |  api                |
                      |  ingest <—UDP/WS——- | <— Voice PE / WS satellite
                      |  profiles           |
                      |  events             |
                      |  wav                |
                      +----+-----+----+-----+
                           |     |    |
            +--------------+     |    +--------------+
            v                    v                   v
       capture/             orchestration/      media_server/
   (owns RingBuffer +   (drives state machine,  (consumes RoomCfg + TTS
    feeds WakeEvent +   publishes events,       cfg, calls pcm16_to_wav)
    CaptureClip)        consults profiles)
```

- `capture` owns the `RingBuffer` and reads only the `events` types
  from core.
- `orchestration` drives `StateMachine`, consults `RuntimeConfig` and
  `PROFILES`, constructs per-satellite `RingBuffer` instances from
  `capture`, calls `pcm16_to_wav` indirectly via the AU adapter.
- `media_server` calls `pcm16_to_wav` for the TTS-bytes → WAV step
  before piping to ffmpeg.

`main.App` is the only top-level orchestration point that holds
references to `ConfigStore`, `StateMachine`, `IngestServer`, and
`ControlApi` simultaneously and wires their callbacks together.

## Requirements

These requirements specify *what* `core` must provide so a
re-implementation interoperates with the other Otto Voice packages
without code changes elsewhere. Each item carries a stable ID; tests
and design docs reference these. "Shall" is normative; "may" is
permissive.

Companion documents: `docs/architecture.md`,
`docs/state-machine.md`, `docs/contracts/{audio-transport,
local-control-api, ha-integration}.md`.

### Layering

- **CORE-R1** `core` shall not import from `otto_voice.capture`,
  `otto_voice.orchestration`, or `otto_voice.media_server`. Any such
  import is a layering bug.
- **CORE-R2** `core` shall expose every type listed in §"Public API
  (what to import)" via `otto_voice.core` so callers do not have to
  reach into submodules.

### Runtime configuration & persistence (`config.py`)

- **CORE-R10** `RuntimeConfig` shall carry exactly these top-level
  sections: `gateway`, `esphome`, `audio_understanding`, `tts`,
  `playback`, `audio`, `wakeword`, `room`, `conversation`. Adding
  sections is a breaking change.
- **CORE-R87** `RuntimeConfig.esphome` (`EsphomeBridgeConfig`) shall
  configure the optional ESPHome Voice PE bridge with `host` (default
  `""` = disabled), `port` (default `6053`, `[1, 65535]`), `password`,
  `noise_psk`, and `satellite_id` (default `"otto_ai_assistant"`).
  `main.App` shall (re)build the bridge from this section on every
  bootstrap/reload: an empty `host` leaves any env-configured
  (`OTTO_ESPHOME_*`) bridge untouched; a non-empty `host` activates runtime
  configuration, with unset fields falling back to the corresponding env
  vars. The bridge restarts only when the effective settings change so
  unrelated reloads do not bounce the connection.
- **CORE-R11** `RuntimeConfig` shall validate via Pydantic. Unknown
  fields are accepted (forward compat) but unknown enum values for
  `audio_understanding.backend` (`"gemini"`) and `tts.backend`
  (`"elevenlabs" | "gemini" | "piper"`) shall fail validation.
- **CORE-R12** `audio.ring_buffer_seconds` shall be in `[5.0, 15.0]`,
  `audio.prebuffer_seconds` in `[0.0, 10.0]`, and
  `audio.max_utterance_seconds` in `[5, 60]`. Out-of-range values
  shall fail validation.
- **CORE-R13** Defaults shall match `architecture.md §6` (live
  values): `audio.max_utterance_seconds=10`, `audio.prebuffer_seconds=2.5`,
  `playback.cooldown_seconds=2.0`, `audio.silence.fixed_threshold=520.0`,
  `audio.silence.silence_duration_ms=1500`,
  `audio.silence.smoothing_alpha=0.2`,
  `wakeword.confidence_threshold=0.5`, `playback.default_profile="normal"`,
  `conversation.enabled=True`, `conversation.max_consecutive_turns=8`.
- **CORE-R18** `conversation.enabled` shall be a boolean (default
  `True`). `conversation.max_consecutive_turns` shall be an integer in
  `[1, 50]` (default `8`); out-of-range values shall fail Pydantic
  validation.
- **CORE-R14** `RuntimeConfig.required_secrets()` shall return the
  list of secret slot names (dotted paths into the config) that are
  unset for the *currently selected* backends. The set of slots
  considered shall include at minimum:
  `audio_understanding.gemini.api_key`,
  `tts.<active>.api_key` (only for cloud backends; Piper is local and
  contributes nothing), `gateway.gateway_token`, `gateway.session_key`.
  `gateway.backend_model_override` is never required: the Hermes API
  server selects the actual LLM server-side and treats the body
  `model` as cosmetic (see ORCH-R68), and OpenClaw uses the override
  only as an optional header.
- **CORE-R19** `GatewayConfig.gateway_provider` shall be a
  `Literal["openclaw", "hermes"]` (default `"openclaw"` for
  backward compatibility). It selects which upstream Gateway the
  connector talks to (ORCH-R62..R69). Unknown values shall fail
  Pydantic validation.
- **CORE-R15** `ConfigStore.save()` shall persist the JSON
  representation of `RuntimeConfig.model_dump()` to its target path
  with file mode `0600` (owner-only read/write) using a write-then-rename
  sequence so a crash mid-write never leaves a corrupt file.
- **CORE-R16** `ConfigStore.load()` shall return `None` (not raise)
  when the file does not exist, when its JSON is malformed, or when
  it fails Pydantic validation. The caller is expected to start in
  `UNCONFIGURED`.
- **CORE-R17** `ConfigStore.apply(payload)` shall validate the
  payload, persist the validated config (CORE-R15), and return the
  resulting `RuntimeConfig`. Validation failure shall raise.

### State machine (`state.py`)

- **CORE-R20** `RuntimeState` shall have exactly the eight states
  `UNCONFIGURED, IDLE, WAKE_HIT, CAPTURING, PROCESSING, RESPONDING,
  COOLDOWN, ERROR` with string values matching the names.
- **CORE-R21** `StateMachine.transition(target, *, reason=None)` shall
  raise `IllegalTransition` if `target` is not in the allowed set
  for the current state. The allowed set shall match
  `docs/state-machine.md` "Transition table" exactly. The current
  table is: `UNCONFIGURED→{IDLE, UNCONFIGURED}`,
  `IDLE→{WAKE_HIT, IDLE, UNCONFIGURED}`,
  `WAKE_HIT→{CAPTURING, ERROR}`,
  `CAPTURING→{PROCESSING, ERROR}`,
  `PROCESSING→{RESPONDING, ERROR}`,
  `RESPONDING→{COOLDOWN, ERROR}`,
  `COOLDOWN→{IDLE, CAPTURING}`,
  `ERROR→{IDLE, UNCONFIGURED}`.
  The `COOLDOWN→CAPTURING` edge exists exclusively for conversation
  mode (CONV-R20).
- **CORE-R22** When `target == ERROR` and `reason` is non-empty,
  `transition` shall record `reason` so it appears in
  `StateSnapshot.last_error`.
- **CORE-R23** `StateMachine.can_accept_wake()` shall return `True`
  iff the current state is `IDLE` and `muted` is `False`.
- **CORE-R24** `StateMachine.set_muted(muted)` shall update the
  muted flag without changing `state`. Mute does not interrupt an
  in-flight turn (per §14 / state-machine.md "Mute handling rule").
- **CORE-R25** `StateMachine.snapshot()` shall return a
  `StateSnapshot` whose JSON shape is `state-machine.md` §Snapshot.
  `snapshot().as_json()["uptime_seconds"]` shall be a non-negative
  integer derived from the time the machine was constructed.
- **CORE-R26** `StateMachine.add_listener(fn)` shall register a
  synchronous callable invoked with a fresh `StateSnapshot` after
  every state, flag, or recorder change. Exceptions raised by a
  listener shall not break the state machine or affect other
  listeners.
- **CORE-R27** `StateMachine.set_volume(v)` shall clamp `v` to
  `[0, 100]`. `set_volume_profile(name)` shall accept any string;
  validation against `PROFILES` is the API layer's responsibility
  (CORE-R44).
- **CORE-R29** `StateMachine.force_idle()` shall bypass the transition
  table and set the state to `IDLE` when `configured` is `True`
  (else `UNCONFIGURED`), resetting `conversation_depth` to `0`. This
  is the recovery hatch used by `/control/restart` (CORE-R75) so a
  server wedged in any mid-turn state can always be recovered.
- **CORE-R28** `StateMachine` shall expose `conversation_depth: int`
  via the snapshot. The orchestrator shall increment it via
  `increment_conversation_depth()` immediately after taking the
  `COOLDOWN → CAPTURING` follow-up edge (per CONV-R30). Any
  transition into `IDLE` (from any source state) shall reset
  `conversation_depth` to `0` inside `transition()` so a fresh wake
  always starts at depth 0.

### Volume profiles (`profiles.py`)

- **CORE-R30** `PROFILES` shall ship the four named profiles
  `silent`, `quiet`, `normal`, `loud`, each as a frozen
  `VolumeProfile(name, volume, speaking_policy, interruption_allowed)`.
  Numeric volumes shall be `0`, `20`, `50`, `85` respectively;
  `silent.interruption_allowed` shall be `False`; all others `True`.
  These are the *default* playback volumes — the active volume per
  profile is configurable via `playback.profile_volumes`
  (`ProfileVolumesConfig`, same defaults), so an operator can retune how
  loud each profile plays.
- **CORE-R31** `get_profile(name)` shall return the profile dataclass
  for `name` or raise `KeyError` for unknown names.
- **CORE-R32** `ProfileSelector` shall be an async Protocol with
  `select(ctx: SelectionContext) -> str`. `SelectionContext` shall
  carry at minimum `default_profile`, `user_selected_profile`,
  `measured_loudness`, `quiet_max`, `normal_max`, `last_scene_summary`,
  `room_id` (the v3 automatic selector consumes the loudness fields;
  see `docs/extensibility.md`).
- **CORE-R33** `ManualProfileSelector` shall return
  `ctx.user_selected_profile` (the operator's runtime profile choice),
  falling back to `ctx.default_profile` when no runtime profile has
  been selected.
- **CORE-R34** `profile_for_loudness(rms, *, quiet_max, normal_max)`
  shall map an ambient loudness (int16 RMS) to a profile name using
  ascending thresholds: `< quiet_max → "quiet"`,
  `< normal_max → "normal"`, else `"loud"`. `"silent"` is never
  auto-selected (it is an explicit manual choice only).
- **CORE-R35** `AutoProfileSelector` (spec §13 v3) shall return
  `profile_for_loudness(ctx.measured_loudness, …)` using the context
  thresholds, falling back to `ctx.user_selected_profile` (then
  `ctx.default_profile`) when `measured_loudness is None` (no sample
  yet). The ambient loudness itself is produced by `LoudnessMonitor`
  (`capture/loudness.py`, CAP-R36).
- **CORE-R36** `PROFILE_SCENES` / `scene_for_profile(name)` shall map
  the three auto-selectable levels to human scenario labels —
  `quiet → "night"`, `normal → "day"`, `loud → "party"` — and return
  `""` for any other profile (e.g. `silent`, never auto-selected).

### Internal events (`events.py`)

- **CORE-R40** `core.events` shall define the dataclasses
  `WakeEvent`, `CaptureClip`, `PlaybackEvent`, `SatelliteConnection`
  with the exact fields documented in this README's "Internal
  modules" table. These dataclasses are the only payloads passed
  between components on the in-process bus.
- **CORE-R41** `WakeEvent.timestamp`, `PlaybackEvent.timestamp`, and
  `SatelliteConnection.timestamp` shall default to a UTC
  `datetime.now()` when unspecified.

### Audio ingest WebSocket server (`ingest.py`)

Implements `docs/contracts/audio-transport.md`.

- **CORE-R50** `IngestServer.serve()` shall start a WebSocket server
  bound to `(IngestConfig.host, IngestConfig.port)` and accept
  connections on path prefix `/v1/audio`. Any other path shall be
  closed with WS code `1003` ("unknown path").
- **CORE-R51** The first message after connect shall be a JSON text
  frame whose `type == "hello"`. Any other content shall close the
  connection with code `1003` (binary before hello) or `1008`
  (timeout / bad hello). The server shall time out the hello after
  5 seconds.
- **CORE-R52** On hello accept, the server shall send
  `{"type":"hello_ack","accepted":true,"server_version":"<x>"}` and
  then accept binary frames. On hello reject, it shall send
  `{"type":"hello_ack","accepted":false,"reason":"<r>"}` then close.
- **CORE-R53** Only one satellite connection shall be admitted at a
  time in v1. ANY secondary connection — including a duplicate of the
  same `satellite_id` — shall be rejected with
  `reason: "single_satellite_v1"` and closed with code `1008`. The
  single-satellite gate shall be the *only* code path removed to
  enable v2 multi-source ingest.
- **CORE-R53a** When the `hello` payload carries a `format` object,
  the server shall reject anything other than PCM16 / configured
  sample rate / mono with
  `{"type":"hello_ack","accepted":false,"reason":"unsupported_format"}`
  and close `1003`. A missing or non-dict `format` is accepted as-is
  (the satellite is assumed conformant).
- **CORE-R54** Binary frames shall be PCM16-LE mono at
  `IngestConfig.sample_rate_hz` (default 16000). The server shall
  reject any frame whose byte length is not a multiple of 2 with
  `{"type":"error","code":"FRAME_NOT_PCM16"}` and any frame larger
  than `max_frame_bytes` with
  `{"type":"error","code":"FRAME_TOO_LARGE"}`. Rejection shall not
  close the connection.
- **CORE-R55** `max_frame_bytes` shall be derived as
  `sample_rate_hz * max_frame_ms/1000 * 2` (default 200 ms = 6400
  bytes). The WS message buffer shall accept up to
  `2 * max_frame_bytes` to give the upstream library headroom.
- **CORE-R56** Text frames received after `hello` shall be
  silently ignored (status flow is server→client only).
- **CORE-R57** For every accepted binary frame the server shall
  invoke `await on_frame(satellite_id, pcm16_bytes)`. For every
  accept/disconnect it shall invoke
  `await on_connection(satellite_id, connected: bool)`. The server
  shall not impose ordering between `on_connection(False)` and the
  last `on_frame` of a session beyond what the WS protocol requires.
- **CORE-R58** The server shall send WebSocket pings every
  `ping_interval` seconds and consider the connection dead if a pong
  is not received within `ping_timeout` seconds (defaults: 10 s, 5 s).
- **CORE-R59** `IngestServer.stop()` shall cause `serve()` to return
  cleanly after closing the underlying server.

### Local control API (`api.py`)

Implements `docs/contracts/local-control-api.md`.

- **CORE-R70** `ControlApi.start()` shall bind an `aiohttp` server
  to the configured host/port and register routes for: `GET /healthz`,
  `GET /state`, `POST /bootstrap`, `POST /reload`, `POST /control/mute`,
  `POST /control/profile`, `POST /control/output_device`,
  `POST /control/volume`, `POST /control/test_announcement`,
  `POST /control/restart`, and `GET /events` (WebSocket).
- **CORE-R71** `GET /healthz` shall return `200 {"status":"ok"}`
  unconditionally as long as the asyncio loop is alive.
- **CORE-R72** `GET /state` shall return the current
  `StateMachine.snapshot().as_json()` shape (CORE-R25). It is the
  authoritative status surface read by Home Assistant.
- **CORE-R73** `POST /bootstrap` shall accept a full effective
  `RuntimeConfig` JSON body, validate via `ConfigStore.apply()`, and
  on success invoke the injected `on_bootstrap(cfg)` callback exactly
  once before responding. The response shall be
  `{"accepted":true,"configured":<bool>,"degraded":<bool>}`.
- **CORE-R74** `POST /reload` shall (a) when the body is non-empty,
  **deep-merge** the payload onto the current config
  (`ConfigStore.apply_partial`; nested dicts merge key-by-key, other
  values replace) so partial payloads like
  `{"tts": {"backend": "piper"}}` work — falling back to full-config
  validation when no base config exists yet; (b) when the body is
  empty or absent, reload the persisted config and re-apply via
  `on_bootstrap`; (c) return `400 {"error":{"code":"NO_CONFIG"}}`
  when no persisted config exists and the body is empty; and (d)
  respond with the same shape as `/bootstrap`
  (`{"accepted":true,"configured":<bool>,"degraded":<bool>}`).
- **CORE-R75** Every `POST /control/*` endpoint **except**
  `/control/restart` shall return
  `409 {"error":{"code":"UNCONFIGURED"}}` when the state machine is in
  `UNCONFIGURED`. `/control/restart` shall always be honoured so HA can
  recover a stuck server: the restart handler force-resets the state
  machine via `StateMachine.force_idle()` (CORE-R29) before
  re-applying the persisted config.
- **CORE-R76** `POST /control/mute` shall accept `{"muted": <bool>}`,
  call `state.set_muted()`, and respond `200 {"muted": <bool>}`.
  Missing/invalid body shall return `400 {"error":{"code":"BAD_REQUEST"}}`.
- **CORE-R77** `POST /control/profile` shall accept
  `{"profile": "<name>"}`. Unknown profile names (i.e. not in
  `core.profiles.PROFILES`) shall return
  `400 {"error":{"code":"INVALID_PROFILE"}}`. On success it shall call
  `state.set_volume_profile(name)` and respond
  `200 {"profile": "<name>"}`. The orchestrator (ORCH-R34) reads the
  *current* profile from the snapshot when emitting playback, so this
  endpoint is the canonical write surface for the active profile.
- **CORE-R78** `POST /control/output_device` shall accept
  `{"device": "<name>"}`, store it via `state.set_output_device()`,
  and respond `200 {"device": "<name>"}`.
- **CORE-R79** `POST /control/volume` shall accept `{"volume": <int>}`
  in `[0,100]`. Out-of-range values shall return `400`. On success it
  shall call `state.set_volume(v)` (which clamps per CORE-R27) and
  respond `200 {"volume": v}`.
- **CORE-R80** `POST /control/test_announcement` shall accept
  `{"text": "<str>"}` (defaulting to `"Otto announcement test."` if
  the body is unparsable) and invoke the injected `on_test(text)`
  callback. The response shall be `200 {"queued": true}` regardless
  of synthesis outcome.
- **CORE-R81** `POST /control/restart` shall invoke the injected
  `on_restart()` callback and respond `200 {"restarting": true}`.
- **CORE-R86** `POST /control/test_turn` shall accept
  `{"text": "<non-empty string>", "prompt_template": "<optional str>"}`
  and run a text test turn through the injected handler. The handler
  injects the text as a *simulated speech-detection result* and runs it
  through the orchestrator's **state machine** (the same
  `IDLE→…→PROCESSING→RESPONDING→COOLDOWN→IDLE` path as a real voice
  turn — gateway → agent → TTS → cast); only wake/capture/AU are
  bypassed. The response is the handler's result dict
  `{"accepted": <bool>, "detail": "<str>"}` (`accepted` is false when
  the server is not configured, the rendered template is not valid
  `AudioUnderstanding` JSON, or a turn is already in flight). Missing/
  empty `text` shall return 400; an unconfigured server shall return
  409; an API instance without a wired handler shall return 400 with
  code `UNSUPPORTED`.
- **CORE-R82** `GET /events` shall upgrade to a WebSocket. The first
  message sent on a new connection shall be
  `{"type":"state","payload": <snapshot>}`. The connection shall use
  a 15 s heartbeat. Every subsequent state-machine listener fire
  shall be broadcast as the same `{"type":"state","payload": ...}`
  shape to every connected client; failures sending to one client
  shall not affect the others.
- **CORE-R83** All error responses shall use the envelope
  `{"error":{"code":"<CODE>","detail":"<text>"}}` per
  `local-control-api.md` §"Error envelope".
- **CORE-R84** The WS `/events` stream shall additionally broadcast a
  `{"type":"conversation","payload":{"phase":"continue"|"end","depth":<int>}}`
  event when the orchestrator either takes the conversation-continue
  edge (`phase="continue"`, `depth = new conversation_depth`) or
  terminates a multi-turn chain (`phase="end"`, `depth = 0`). The
  broadcast surface used is the same one as `state` events
  (CORE-R82); failure delivering to one client shall not affect
  others. The orchestrator emits these via a public method
  `ControlApi.broadcast_conversation(phase, depth)` so it does not
  need to construct WebSocket frames itself.
- **CORE-R85** `ControlApi.broadcast_event(event_type, payload)` shall
  push `{"type": <event_type>, "payload": <payload>}` to every
  connected `/events` client. The orchestrator uses it for the
  documented `wake`, `transcript`, `playback`, and `error` event
  types (see `local-control-api.md §WS /events`); `broadcast_conversation`
  (CORE-R84) delegates to it. Calls outside a running event loop
  shall be silent no-ops.

### PCM ⇄ WAV codec (`wav.py`)

- **CORE-R90** `pcm16_to_wav(pcm, sample_rate_hz=16000, channels=1)`
  shall return a self-contained byte string containing the standard
  PCM16-LE WAV (RIFF) container around the input bytes, with header
  fields (byte rate, block align, bits per sample = 16) computed from
  the arguments.
- **CORE-R91** The function shall be pure: no I/O, no allocation
  beyond the returned `bytes`. It accepts arbitrary even-length input
  (`len(pcm) % 2 == 0`); it does not validate but the WAV `data`
  size field reflects whatever was passed.
