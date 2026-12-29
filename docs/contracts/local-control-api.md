# Contract: Local control API (HA → voice server)

Spec reference: §17.

Base URL: `http://<voice-server-host>:8766`
Content-Type: `application/json` for all requests/responses.
Auth (v1): none enforced by default; an optional `Authorization:
Bearer <token>` may be configured and validated.

## Endpoints

### `GET /healthz`
Returns `200 {"status": "ok"}` if the asyncio loop is alive.
Used by Docker healthcheck.

### `GET /state`
Returns the runtime snapshot (see `docs/state-machine.md` §Snapshot).

### `GET /config`
Returns the current effective config as a top-level JSON object (the
`RuntimeConfig.model_dump()` shape). Every leaf named `api_key`,
`gateway_token`, `password`, or `noise_psk` is replaced by `null`.
A sibling top-level `secrets_set` object maps each secret leaf's dotted
path to `true` when its original value was non-empty and `false` otherwise:
```json
{
  "gateway": { "gateway_token": null, "session_key": "..." },
  "audio_understanding": { "gemini": { "api_key": null } },
  "esphome": { "password": null, "noise_psk": null },
  "secrets_set": {
    "gateway.gateway_token": true,
    "audio_understanding.gemini.api_key": false,
    "esphome.password": false,
    "esphome.noise_psk": false
  }
}
```
The response contains the full config, not only the fields shown above.
Secret values are never returned. If no config exists, the endpoint returns
`404 {"error":{"code":"NO_CONFIG","detail":"no persisted config"}}`.

### `POST /bootstrap`
Body: full effective configuration.
```json
{
  "gateway": {
    "base_url": "https://hermes.example",
    "gateway_token": "...",
    "session_key": "telegram:-1001234567890:1",
    "timeout_ms": 12000,
    "hermes_session_id": null,
    "hermes_session_title": null,
    "hermes_session_source": "telegram",
    "hermes_context_messages": 40
  },
  "audio_understanding": {
    "backend": "gemini",
    "gemini": { "api_key": "...", "model": "gemini-2.5-pro" }
  },
  "tts": {
    "backend": "elevenlabs",
    "elevenlabs": { "api_key": "...", "voice_id": "..." }
  },
  "playback": {
    "default_device": "Living Room speaker",
    "default_profile": "normal",
    "profile_enabled": true,
    "profile_volumes": { "silent": 0, "quiet": 20, "normal": 50, "loud": 85 },
    "auto_volume": {
      "enabled": false,
      "measure_interval_seconds": 30.0,
      "report_interval_seconds": 30.0,
      "thresholds": { "quiet_max": 500.0, "normal_max": 2000.0 }
    },
    "cooldown_seconds": 2.0,
    "min_clip_ms": 1500
  },
  "audio": {
    "ring_buffer_seconds": 8,
    "prebuffer_seconds": 2.5,
    "min_speech_ms": 300,
    "max_utterance_seconds": 10,
    "max_frame_ms": 200,
    "silence": {
      "fixed_threshold": 520,
      "speech_peak_threshold": 1500,
      "silence_ratio": 0.20,
      "silence_duration_ms": 1500,
      "smoothing_alpha": 0.2
    }
  },
  "wakeword": {
    "model_path": "/models/wakeword/ok_nabu.onnx",
    "phrase_id": "ok_nabu",
    "confidence_threshold": 0.5,
    "cooldown_seconds": 2.0
  },
  "room": { "id": "living_room", "name": "Living Room" },
  "conversation": {
    "enabled": true,
    "max_consecutive_turns": 8
  }
}
```
Server validates → persists → transitions toward `IDLE`.
Responses: `200 {"accepted": true, "configured": true, "degraded": <bool>}`
or `400` with the standard error envelope
(`{"error": {"code": "INVALID_CONFIG", "detail": "..."}}`).

### `POST /reload`
Body: `{}` to reload the persisted file, or a partial config to
**deep-merge** onto the current one (nested dicts merge key-by-key,
all other values replace — see CORE-R74). Example:
`{"tts": {"backend": "piper"}}` switches the TTS backend while
preserving everything else. Same response shape as `/bootstrap`.

#### Upgrade compatibility
Older full or partial payloads may contain removed gateway provider fields.
`ConfigStore` drops those fields before validation and persistence. Loading a
persisted file applies and saves the same cleanup. Each migrated payload emits
one INFO entry listing only the dropped dotted key names; selecting the removed
provider also emits a WARNING, and the Hermes connector is used.

#### Accepted-change logging
Each accepted `POST /bootstrap` and `POST /reload` emits exactly one
accepted-change INFO line containing only the dotted leaf paths whose values
changed, for example `config reload from <peer>: changed=['gateway.timeout_ms']`.
The web console's `POST /api/config` emits the equivalent line. Added and
removed objects are reported by their leaf paths; an accepted request that
changes nothing reports `changed=[]`. Config values and secret values are
never included in these messages.

### `POST /control/mute`
Body `{"muted": true|false}` → `200 {"muted": ...}`.

### `POST /control/profile`
Body `{"profile": "normal"}` → `200 {"profile": ...}`.

### `POST /control/output_device`
Body `{"device": "Living Room speaker"}` → `200 {"device": ...}`.

### `POST /control/volume`
Body `{"volume": 45}` (0–100) → `200 {"volume": ...}`.

### `POST /control/test_announcement`
Body `{"text": "Hello from Otto"}` — synthesize via current TTS and play
via current cast device, bypassing the AU/gateway pipeline. Useful for
end-to-end smoke test from HA.

### `POST /control/test_turn`
Body `{"text": "what time is it?", "prompt_template": "<optional>"}` —
injects the text as a *simulated speech-detection result* and runs it
through the **real state machine** (the same
`IDLE→…→PROCESSING→RESPONDING→COOLDOWN→IDLE` path as a real voice turn:
gateway → agent reply → TTS → cast). Only wake word, capture, and AU
are bypassed. The typed text is substituted into the detection-format
JSON template (`prompt_template`, or the server default) at the
`[text]` placeholder, then parsed into the canonical
`AudioUnderstanding`, so the operator can vary tone / directedness /
speaker, etc. The call returns immediately (the turn runs on a
background task); response `{"accepted": <bool>, "detail": "<str>"}`
where `accepted` is false when the server is not configured
(`not_configured`), the rendered template fails validation
(`invalid_template:*`), or a turn is already in flight (`busy`).
Progress is observable on `WS /events` and in the gateway logs.

### `POST /control/restart`
Body `{}` → graceful restart of the asyncio loop. Container itself
stays up; orchestrator/state are re-initialized.

### `WS /events`
Server pushes JSON events:
- `{"type":"state","payload": <state-snapshot>}`
- `{"type":"wake","payload":{"phrase":"ok_nabu","confidence":0.91,"timestamp":"..."}}`
- `{"type":"transcript","payload":{"transcript":"...","speaker":"...","scene":"..."}}`
- `{"type":"playback","payload":{"phase":"start"|"end"|"fail"}}`
- `{"type":"loudness","payload":{"rms":<float>,"profile":"quiet"|"normal"|"loud","scene":"night"|"day"|"party"}}`
  emitted on each ambient room-loudness report (at most once per
  `playback.auto_volume.report_interval_seconds` while IDLE) with the
  profile that loudness maps to and its scenario label. Lets an operator
  tune the thresholds.
- `{"type":"conversation","payload":{"phase":"continue"|"end","depth":<int>}}`
  emitted when the orchestrator opens a follow-up conversation turn
  (`phase="continue"`, `depth = new conversation_depth`) or when a
  multi-turn chain finishes (`phase="end"`, `depth = 0`). See
  `docs/state-machine.md §Conversation mode`.
- `{"type":"error","payload":{"code":"...","detail":"..."}}`

HA coordinator subscribes once and updates entity states from these.

The state snapshot pushed via `state` events also carries
`conversation_depth: int` (0 when no chain is in progress).

## HTTP status codes (semantics)

| Code | Meaning |
|------|---------|
| 200  | OK |
| 400  | Validation error (bad payload). |
| 404  | `GET /config` found no persisted config (`NO_CONFIG`). |
| 409  | Server is `UNCONFIGURED` and request requires configured state. |
| 503  | Reserved. Not emitted in v1: `ERROR` is transient (the orchestrator immediately routes back to `IDLE`), so controls stay available. |

## Error envelope

```json
{ "error": { "code": "INVALID_PROFILE", "detail": "unknown profile 'super_loud'" } }
```
