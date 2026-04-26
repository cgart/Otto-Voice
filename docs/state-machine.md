# Otto Voice Server — State Machine

Spec reference: §18.

## States

| State            | Meaning |
|------------------|---------|
| `UNCONFIGURED`   | Process is up but has no validated config. Only `/healthz`, `/state`, `/bootstrap` accepted. No audio is processed even if a satellite is connected. |
| `IDLE`           | Listening: ingest active, ring buffer rolling, wake detector running, no active session. |
| `WAKE_HIT`       | A wake event has fired. Transitional; the orchestrator immediately opens a capture session. |
| `CAPTURING`      | Active utterance is being assembled (prebuffer + live frames) until silence/timeout. |
| `PROCESSING`     | Capture finished. Audio-understanding backend call is in flight; on success, voice event built and OpenClaw call is in flight. |
| `RESPONDING`     | TTS synthesis + Chromecast playback in flight (until cast device returns to IDLE). |
| `COOLDOWN`       | Brief window after playback during which wake events are ignored to prevent self-triggering. |
| `ERROR`          | Something failed (backend, cast, parse, validation). After error handling, returns to `IDLE` (or `UNCONFIGURED` for permanent config errors). |

## Auxiliary flags (orthogonal to the state)

These are independent booleans tracked in the runtime snapshot:

- `muted` — when `True`, wake events are dropped on the floor; the
  state stays in `IDLE`.
- `degraded` — `True` when one or more selected backends are missing
  required secrets. Surfaced via `/state` and HA `sensor.server_status`.

## Transition table

```
UNCONFIGURED ──bootstrap_ok──▶ IDLE
UNCONFIGURED ──bootstrap_fail──▶ UNCONFIGURED   (with /state.last_error set)

IDLE ──wake_event AND NOT muted──▶ WAKE_HIT
IDLE ──reload_ok──▶ IDLE
IDLE ──reload_fail──▶ UNCONFIGURED              (only if config now invalid)

WAKE_HIT ──open_capture──▶ CAPTURING            (synchronous, immediate)

CAPTURING ──silence_detected──▶ PROCESSING
CAPTURING ──hard_timeout──▶ PROCESSING
CAPTURING ──min_speech_unmet──▶ ERROR           (no useful audio)
CAPTURING ──ws_disconnect──▶ ERROR

PROCESSING ──au_returns AND not_intelligible──▶ ERROR (turn discarded, soft error)
PROCESSING ──au_returns AND not_directed──▶ ERROR     (turn discarded, soft error)
PROCESSING ──au_ok AND openclaw_reply_empty_or_NO_REPLY──▶ ERROR (soft end, no TTS)
PROCESSING ──au_ok AND openclaw_ok──▶ RESPONDING
PROCESSING ──au_fail OR openclaw_fail──▶ ERROR

RESPONDING ──playback_ended──▶ COOLDOWN
RESPONDING ──playback_failed──▶ ERROR

COOLDOWN ──cooldown_elapsed──▶ IDLE

ERROR ──recovered──▶ IDLE
ERROR ──unrecoverable_config_error──▶ UNCONFIGURED
```

## Guards

| Transition | Guard |
|------------|-------|
| `IDLE → WAKE_HIT` | `not muted` AND `confidence ≥ wake_threshold` AND `time_since_last_cooldown_exit > 0` |
| `CAPTURING → PROCESSING (silence)` | `smoothed_energy < threshold for ≥ silence_duration` AND `total_speech_duration ≥ min_speech` |
| `CAPTURING → PROCESSING (timeout)` | `now - capture_start ≥ hard_utterance_timeout` |
| `PROCESSING → RESPONDING` | `is_intelligible_speech` AND `is_directed_at_assistant` AND `openclaw_reply.text` non-empty |

## Side effects per transition (reference)

| Transition                       | Side effects |
|----------------------------------|--------------|
| `UNCONFIGURED → IDLE`            | mark `degraded` if any backend missing secrets; emit status event. |
| `IDLE → WAKE_HIT`                | snapshot ring buffer (prebuffer extraction); emit `last_wake_timestamp`. |
| `WAKE_HIT → CAPTURING`           | open capture session with prebuffer prepended; start silence detector; call `signal_sink.notify_capture_started(wake_triggered=…)`. |
| `CAPTURING → PROCESSING`         | seal audio clip; close capture session; record duration; call `signal_sink.notify_processing_started()`. |
| `PROCESSING → RESPONDING`        | publish `last_transcript`, `last_speaker`, `last_scene_summary`; call `signal_sink.notify_tts_started(reply_text)`. |
| `RESPONDING → COOLDOWN`          | start cooldown timer (default 2 s); call `signal_sink.notify_turn_finished()`. |
| `COOLDOWN → IDLE`                | clear cooldown; resume wake processing; call `signal_sink.force_idle_reset()`. |
| `* → ERROR`                      | log structured error; increment error counter; preserve cause for `/state.last_error`; call `signal_sink.notify_turn_error(detail)`. |
| `ERROR → IDLE`                   | call `signal_sink.force_idle_reset()` so any external attached device (ESPHome bridge, etc.) returns to a clean visual state. |

The signal-sink calls are no-ops when no sink is wired (default), and
are the bridge's only contract back into the orchestrator. See
`docs/architecture.md §2 #20`.

In ESPHome bridge mode, any return to `IDLE` also triggers a bridge-side
"hard turn close": emit the remaining end events (`STT_VAD_END`,
`INTENT_END`, `TTS_END`, `RUN_END`) as needed, pause briefly, then
re-arm ambient streaming.

## Mute handling rule

- `muted = true` does NOT change the active state. It only blocks the
  `IDLE → WAKE_HIT` transition.
- If muted is set during `CAPTURING`, the in-flight turn continues; the
  next turn is the one that gets blocked. (Matches spec §14: "active
  playback interruption is optional in v1".)

## Drivers (which component triggers which transitions)

| Component       | Drives transitions |
|-----------------|--------------------|
| `api.py` (HA)   | `UNCONFIGURED ↔ *` via bootstrap/reload; `* → IDLE` via `/control/restart`. |
| `wakeword.py`   | `IDLE → WAKE_HIT` (orchestrator subscribes). |
| `capture.py`    | `WAKE_HIT → CAPTURING`, `CAPTURING → PROCESSING`. |
| `orchestrator.py` | `PROCESSING → RESPONDING`, `RESPONDING → COOLDOWN`, `COOLDOWN → IDLE`, all `→ ERROR`. Also exposes `start_capture(satellite_id)` so an upstream bridge (e.g. `esphome_bridge.py`) can drive `IDLE → WAKE_HIT → CAPTURING` without a server-side wake event. |
| `playback.py`   | emits playback-ended event consumed by orchestrator. |

## Snapshot shape (`/state` JSON)

```json
{
  "state": "IDLE",
  "configured": true,
  "degraded": false,
  "muted": false,
  "satellite_connected": true,
  "selected_backends": {
    "audio_understanding": "gemini",
    "tts": "elevenlabs"
  },
  "output_device": "Living Room speaker",
  "volume": 45,
  "volume_profile": "normal",
  "last_wake_timestamp": "2026-04-26T10:11:12.345Z",
  "last_transcript": "what's the weather in Berlin",
  "last_speaker": "Alex",
  "last_scene_summary": "kitchen, dishwasher running",
  "last_error": null,
  "uptime_seconds": 12345
}
```

## Test obligations

(Already enumerated in spec §22.1; the implementation table is in
`server/tests/unit/test_state_machine.py`.)

- Every transition listed above has at least one passing test.
- Every guard has both a positive and a negative test.
- Mute is tested both during `IDLE` and during `CAPTURING`.
- `degraded` flag is tested with one missing secret per backend kind.
