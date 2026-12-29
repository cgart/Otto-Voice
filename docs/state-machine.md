# Otto Voice Server — State Machine

Spec reference: §18.

## States

| State            | Meaning |
|------------------|---------|
| `UNCONFIGURED`   | Process is up but has no validated config. Only `/healthz`, `/state`, `/bootstrap` accepted. No audio is processed even if a satellite is connected. |
| `IDLE`           | Listening: ingest active, ring buffer rolling, wake detector running, no active session. |
| `WAKE_HIT`       | A wake event has fired. Transitional; the orchestrator immediately opens a capture session. |
| `CAPTURING`      | Active utterance is being assembled (prebuffer + live frames) until silence/timeout. |
| `PROCESSING`     | Capture finished. Audio-understanding backend call is in flight; on success, voice event built and gateway call is in flight. |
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
PROCESSING ──au_ok AND gateway_reply_empty_or_NO_REPLY──▶ ERROR (soft end, no TTS)
PROCESSING ──au_ok AND gateway_ok──▶ RESPONDING
PROCESSING ──au_fail OR gateway_fail──▶ ERROR

RESPONDING ──playback_ended──▶ COOLDOWN
RESPONDING ──playback_failed──▶ ERROR

COOLDOWN ──cooldown_elapsed AND NOT conversation_continue──▶ IDLE
COOLDOWN ──cooldown_elapsed AND conversation_continue──▶ CAPTURING   (conversation mode)

ERROR ──recovered──▶ IDLE
ERROR ──unrecoverable_config_error──▶ UNCONFIGURED
```

The `COOLDOWN → CAPTURING` edge is taken **only** for conversation
mode (see *Conversation mode* below). It bypasses both the wake-word
detector and the `IDLE` transit, so the user does not have to say the
wake word again to continue speaking.

## Guards

| Transition | Guard |
|------------|-------|
| `IDLE → WAKE_HIT` | `not muted` AND `confidence ≥ wakeword.confidence_threshold` AND the `CooldownGate` admits (≥ `wakeword.cooldown_seconds` since the last admitted wake or `force_block()`) |
| `CAPTURING → PROCESSING (silence)` | `smoothed_energy < threshold for ≥ silence_duration` AND `total_speech_duration ≥ min_speech` |
| `CAPTURING → PROCESSING (timeout)` | `now - capture_start ≥ audio.max_utterance_seconds` |
| `PROCESSING → RESPONDING` | `is_intelligible_speech` AND `is_directed_at_assistant` AND `gateway_reply.text` non-empty |

## Side effects per transition (reference)

| Transition                       | Side effects |
|----------------------------------|--------------|
| `UNCONFIGURED → IDLE`            | mark `degraded` if any backend missing secrets; emit status event. |
| `IDLE → WAKE_HIT`                | snapshot ring buffer (prebuffer extraction); emit `last_wake_timestamp`. |
| `WAKE_HIT → CAPTURING`           | open capture session with prebuffer prepended; start silence detector; call `signal_sink.notify_capture_started(wake_triggered=…)`. |
| `CAPTURING → PROCESSING`         | seal audio clip; close capture session; record duration; call `signal_sink.notify_processing_started()`. |
| `PROCESSING → RESPONDING`        | publish `last_transcript`, `last_speaker`, `last_scene_summary`; call `signal_sink.notify_tts_started(reply_text)`. |
| `RESPONDING → COOLDOWN`          | start cooldown timer (default 2 s); call `signal_sink.notify_turn_finished()`. |
| `COOLDOWN → IDLE`                | clear cooldown; force-block the wake gate one more interval; resume wake processing; call `signal_sink.force_idle_reset()`; reset `conversation_depth = 0`. If the chain ended after at least one follow-up turn, broadcast `{type:"conversation",phase:"end",depth:0}`. |
| `COOLDOWN → CAPTURING` (conversation continue) | open a fresh capture session for the same satellite with a *zero-byte* prebuffer; do NOT call `cooldown_gate.force_block()`; call `state.increment_conversation_depth()`; call `signal_sink.notify_capture_started(wake_triggered=True)` so the bridge re-flashes the listening LEDs as if a wake had fired; broadcast `{type:"conversation",phase:"continue",depth:<n>}`. |
| `* → ERROR`                      | log structured error; increment error counter; preserve cause for `/state.last_error`; call `signal_sink.notify_turn_error(detail)`. **Exception — soft ends:** the turns that route through `ERROR` only because a direct `→ IDLE` edge does not exist (`not_directed_or_unintelligible`, `no_reply`, `conversation_too_short`) call `signal_sink.notify_turn_finished()` instead of `notify_turn_error()` — they are legitimate non-commands, not faults (see ORCH-R33/R34, CONV-R33 in `server/otto_voice/orchestration/README.md`). |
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
- Mute also blocks the conversation-continue follow-up
  (`COOLDOWN → CAPTURING`): if the user mutes between the assistant's
  reply and the cooldown elapsing, the orchestrator falls back to the
  normal `COOLDOWN → IDLE` path. See *Conversation mode* below.

## Conversation mode

The LLM (via the gateway connector) may request that the microphone
re-open immediately after the assistant finishes speaking. This is the
"conversation mode" — it lets the user continue the dialogue without
saying the wake word again.

### Signal

- The agent reply contains the literal token `[VOICE_CONTINUE]`
  (case-sensitive, exact match) anywhere in the text.
- The connector strips the marker before returning, so the user never
  hears it.
- A reply that is *only* `[VOICE_CONTINUE]` (empty after stripping) is
  treated as `NO_REPLY` — soft-end, no follow-up.
- If both `NO_REPLY` and `[VOICE_CONTINUE]` are present, `NO_REPLY`
  wins.

### Effect on the state machine

After a successful playback, the orchestrator goes through the normal
`RESPONDING → COOLDOWN` transition and waits `playback.cooldown_seconds`
to let the TTS tail die down. Then:

- If the LLM signalled continuation AND the user is not muted AND the
  satellite is still connected AND `conversation_depth + 1 ≤
  conversation.max_consecutive_turns`: take the new
  `COOLDOWN → CAPTURING` edge with a zero-byte prebuffer (no wake
  event happened, so there is no audio to splice in), set
  `wake_triggered=True` on the signal sink so the listening LEDs
  light up, increment `conversation_depth`, and broadcast a
  `{type:"conversation",phase:"continue",depth:<n>}` event.
- Otherwise: take the normal `COOLDOWN → IDLE` edge, reset
  `conversation_depth` to `0`, and (if the depth was non-zero)
  broadcast a `{type:"conversation",phase:"end",depth:0}` event.

### Limits and exits

- The chain ends gracefully when the user stays silent (capture seals
  as `TOO_SHORT`); the orchestrator routes through
  `ERROR(reason="conversation_too_short") → IDLE` and calls
  `notify_turn_finished()` (not `_error`) since this is the natural
  end of the conversation.
- The chain ends when the next AU result comes back as
  `is_directed_at_assistant=False` or `is_intelligible_speech=False`,
  same as a normal-turn dropped non-command.
- Any backend or playback error inside a follow-up turn falls back to
  the normal error path (`* → ERROR → IDLE`, `notify_turn_error`).
- A configurable safety cap `conversation.max_consecutive_turns`
  (default 8, range `[1,50]`) prevents an unbounded chain.

### Configuration

```yaml
conversation:
  enabled: true                 # set false to globally disable
  max_consecutive_turns: 8      # safety cap on chain length
```

When `conversation.enabled = False`, the marker is still stripped from
the spoken reply (so users never hear it) but the connector forces
`conversation_continue = False` and the orchestrator never takes the
follow-up edge.

## Drivers (which component triggers which transitions)

| Component       | Drives transitions |
|-----------------|--------------------|
| `api.py` (HA)   | `UNCONFIGURED ↔ *` via bootstrap/reload; `* → IDLE` via `/control/restart`. |
| `wakeword.py`   | `IDLE → WAKE_HIT` (orchestrator subscribes). |
| `capture.py`    | `WAKE_HIT → CAPTURING`, `CAPTURING → PROCESSING`. |
| `orchestrator.py` | `PROCESSING → RESPONDING`, `RESPONDING → COOLDOWN`, `COOLDOWN → IDLE`, `COOLDOWN → CAPTURING` (conversation mode), all `→ ERROR`. Also exposes `start_capture(satellite_id)` so an upstream bridge (e.g. `esphome_bridge.py`) can drive `IDLE → WAKE_HIT → CAPTURING` without a server-side wake event. |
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
  "discovered_devices": ["Living Room speaker", "Kitchen display"],
  "volume": 45,
  "volume_profile": "normal",
  "last_wake_timestamp": "2026-04-26T10:11:12.345Z",
  "last_transcript": "what's the weather in Berlin",
  "last_speaker": "Alex",
  "last_scene_summary": "kitchen, dishwasher running",
  "last_error": null,
  "conversation_depth": 0,
  "post_voice_to_chat": false,
  "uptime_seconds": 12345
}
```

`discovered_devices` is the current cast-device list maintained by the
periodic Zeroconf rescan (`playback.discover_loop()`); the HA
`select.output_device` options are populated from it (see
`docs/contracts/ha-integration.md`).

`conversation_depth` is `0` whenever the system is idle. While a
conversation chain is in progress, the value increments by 1 each
time the user re-engages without a wake word (i.e. on every
`COOLDOWN → CAPTURING` follow-up edge). It is reset to `0` on every
transition into `IDLE`.

## Test obligations

(Already enumerated in spec §22.1; the implementation table is in
`server/tests/unit/test_state_machine.py`.)

- Every transition listed above has at least one passing test.
- Every guard has both a positive and a negative test.
- Mute is tested both during `IDLE` and during `CAPTURING`.
- `degraded` flag is tested with one missing secret per backend kind.
