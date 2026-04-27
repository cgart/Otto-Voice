# `otto_voice.core` — base infrastructure

## Purpose

`core` holds the modules every other component depends on. It owns:

- the **runtime configuration** model (Pydantic) and the on-disk store,
- the **state machine** that the rest of the system observes,
- the **rolling audio buffer** that the capture pipeline reads from,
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
    OpenClawConfig, AudioUnderstandingConfig, TtsConfig,
    AudioConfig, SilenceConfig, WakeWordConfig, PlaybackConfig, RoomConfig,
    GeminiAuConfig, GeminiTtsConfig, ElevenLabsTtsConfig, PiperTtsConfig,

    # state
    StateMachine, RuntimeState, StateSnapshot, IllegalTransition,

    # audio plumbing
    RingBuffer,
    IngestServer, IngestConfig,

    # control plane
    ControlApi,

    # profiles
    VolumeProfile, PROFILES, get_profile,
    ProfileSelector, ManualProfileSelector, SelectionContext,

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
| `config.py`      | Pydantic `RuntimeConfig` (with `OpenClawConfig`, `AudioUnderstandingConfig`, `TtsConfig`, `AudioConfig`, `WakeWordConfig`, `RoomConfig`, …). `ConfigStore` persists JSON to `/config/runtime.json` mode `0600`. `required_secrets()` lists which secret slots are missing for the active backends so HA can show the `degraded` sensor. |
| `events.py`      | Dataclasses passed between components: `WakeEvent`, `CaptureClip`, `PlaybackEvent`, `SatelliteConnection`. |
| `ingest.py`      | WebSocket server on port 8765. Single-satellite admission, `hello` handshake, PCM16 frame validation, server→client status messages. Hands raw frames to a `FrameHandler` callback. |
| `profiles.py`    | `silent / quiet / normal / loud` volume profiles + `ProfileSelector` Protocol. v1 ships `ManualProfileSelector` which always returns the configured default; v3 swaps in an automatic selector without touching anyone's wiring. |
| `ringbuffer.py`  | Lock-protected rolling PCM16 buffer (default 8 s, configurable 5–15 s). `extract_last(seconds)` returns the prebuffer at wake time. |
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
   satellite —————————|  ringbuffer         |
                      |  profiles           |
                      |  events             |
                      |  wav                |
                      +----+-----+----+-----+
                           |     |    |
            +--------------+     |    +--------------+
            v                    v                   v
       capture/             orchestration/      media_server/
   (reads ringbuffer    (drives state machine,  (consumes RoomCfg + TTS
    + emits WakeEvent + (publishes events,      cfg, calls pcm16_to_wav)
    CaptureClip)        consults profiles)
```

- `capture` reads `RingBuffer`, emits `WakeEvent`/`CaptureClip` from `events`.
- `orchestration` drives `StateMachine`, consults `RuntimeConfig` and
  `PROFILES`, calls `pcm16_to_wav` indirectly via the AU adapter.
- `media_server` calls `pcm16_to_wav` for the TTS-bytes → WAV step
  before piping to ffmpeg.

`main.App` is the only top-level orchestration point that holds
references to `ConfigStore`, `StateMachine`, `IngestServer`, and
`ControlApi` simultaneously and wires their callbacks together.
