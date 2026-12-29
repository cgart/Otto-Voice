# Contract: Control Web Console (operator browser → voice server)

Implemented by: `server/otto_voice/webadmin/` (`WEB-R*` requirements in
`server/otto_voice/webadmin/README.md`).

Base URL: `http://<voice-server-host>:8768`
Content-Type: `application/json` for all `/api/*` requests/responses
(except `GET /`, which returns `text/html`).
Auth (v1): none enforced by default — LAN-trust assumption, same as the
Control API. Do not expose this port outside the trusted LAN; it can
read secrets-bearing config slots (returned **redacted**) and change
runtime behaviour.

The console is an independent operator surface. It mirrors the Home
Assistant control plane and adds two operator affordances HA does not
expose: **per-subsystem log visibility** and **switching any runtime
parameter at once**. It never touches the audio path and reuses the
same reload/restart/test callbacks as the Control API, so changes made
here are identical to changes made from Home Assistant.

## Subsystems

Log records are classified into these stable labels (see
`webadmin.subsystem_of` / `SUBSYSTEMS`):

| Label                 | Source loggers (prefix)                                  |
|-----------------------|----------------------------------------------------------|
| `audio_processing`    | `otto_voice.capture.*`                                   |
| `ingest`              | `otto_voice.core.ingest`                                 |
| `orchestration`       | `otto_voice.orchestration.*` (minus the backends below)  |
| `audio_understanding` | `otto_voice.orchestration.backends.audio_understanding.*`|
| `gateway`             | `otto_voice.orchestration.backends.gateway.*` (Hermes)           |
| `media_server`        | `otto_voice.media_server.*`                              |
| `core`                | `otto_voice.core.*` (config, state, api, …)              |
| `webadmin`            | `otto_voice.webadmin.*`                                  |
| `external`            | any non-Otto logger (aiohttp, asyncio, SDKs)             |

Raw audio bytes are never logged anywhere in the system, so the
in-memory buffer only ever holds metadata strings. The `gateway` lane
additionally records, at `INFO`, the prompt text sent to the agent and
the reply text received — so a turn can be audited from the console —
but never the bearer token or session key.

HTTP request lines from aiohttp's access logger (health check, HA
polling, the console's own `/api/logs` reload) are captured in the
`external` lane at `DEBUG` for successful responses, so routine requests
do not drown out the console's default `INFO+` view; error responses
(status `>= 400`) stay at `INFO` (see `core.accesslog.DebugAccessLogger`).

## Endpoints

### `GET /`
Serves the bundled single-page console (`text/html`). The page talks
only to the `/api/*` endpoints and `GET /api/ws` on the same origin; no
build step or external assets.

### `GET /api/health`
Returns `200 {"status": "ok"}`.

### `GET /api/state`
Returns the runtime snapshot (same shape as Control API `GET /state`,
see `docs/state-machine.md §Snapshot`), merged with a few console-only
status fields:
- `ha_connected` — whether Home Assistant currently holds the control
  API's `/events` WebSocket.
- `cast_available` — whether the selected output device appeared in the
  most recent cast-discovery scan. Otto already polls the LAN for cast
  devices on an interval (`_discover_loop` → `pychromecast`), so this
  reuses that ongoing probe as a reachability signal rather than opening
  a separate per-device connection.

The console's left-pane **status panel** renders these alongside the
state machine status, satellite/microphone, audio-capture activity,
configured/degraded, and mute.

### `GET /api/subsystems`
Returns `{"subsystems": ["audio_processing", "ingest", …]}`.

### `GET /api/parameters`
Returns a flat, self-describing list of every `RuntimeConfig`
parameter, derived from the Pydantic model:
```json
{
  "parameters": [
    {"path": "tts.backend", "type": "enum",
     "options": ["elevenlabs", "gemini", "piper"], "default": "elevenlabs",
     "optional": false, "secret": false,
     "help": "Text-to-speech backend for the spoken reply: …"},
    {"path": "gateway.hermes_session_id", "type": "str", "optional": true,
     "secret": false, "default": null, "widget": "hermes_session",
     "help": "Console-picked Hermes session used as read-only context fallback."},
    {"path": "gateway.gateway_token", "type": "str",
     "optional": false, "secret": true,
     "help": "Bearer token authenticating the voice server … Secret."}
  ]
}
```
`type` is one of `enum` / `int` / `float` / `str` / `bool`. Numeric
bounds appear as `minimum` / `maximum` / `exclusive_minimum` /
`exclusive_maximum` when the field defines them. Every parameter carries
a `help` string (shown as a `?` hover tooltip in the console). Custom
`widget` and `hidden` metadata control specialized editing: the Hermes
session picker writes `gateway.hermes_session_id` and
`gateway.hermes_session_title` together, while
`gateway.hermes_session_source` filters the available sessions and
`gateway.hermes_context_messages` controls how much read-only history is
sent.

### `GET /api/config`
Returns the persisted effective config with secrets masked:
```json
{ "config": { "gateway": { "gateway_token": "***", … }, … },
  "configured": true }
```
Returns `{"config": null, "configured": false}` when nothing is
persisted yet. Secret slots (`api_key`, `gateway_token`) are masked to
`"***"` when set, left empty when unset. `session_key` is a routing key,
not a credential, so it is shown normally.

### `GET /api/hermes/sessions`
Returns live Hermes sessions for the console picker, most-recently-active
first, plus the currently selected id:
```json
{
  "sessions": [
    {"id": "session-123", "title": "Family chat", "label": "Family chat",
     "last_active": "2026-06-13T10:00:00+00:00"}
  ],
  "selected": "session-123"
}
```
The lookup uses `gateway.hermes_session_source` as its source filter.
Selecting a row persists both `gateway.hermes_session_id` and
`gateway.hermes_session_title`. Returns `409 UNCONFIGURED` when no config
exists, `400 UNSUPPORTED` when session lookup is not wired, or
`502 HERMES_UNREACHABLE` when the gateway lookup fails.

### `GET /api/secret`
Reveals one secret value on demand (the console's per-field "eye"
toggle), since `GET /api/config` masks secrets. Query parameter `path`
must reference a secret leaf (`api_key`, `gateway_token`):
```json
{ "path": "gateway.gateway_token", "value": "the-real-token" }
```
Returns `400` for a missing path or a non-secret leaf, `409` when the
server is unconfigured, and `404` for an unknown path. Restricted to
secret leaves so it cannot be used as a generic config reader.

### `POST /api/config`
Switches one or more runtime parameters. Two accepted body shapes:

- a single leaf: `{"path": "tts.backend", "value": "piper"}`
- a partial config object: `{"conversation": {"max_consecutive_turns": 3}}`

The payload is deep-merged onto the persisted config, **persisted to
`/config/runtime.json`** (so it is re-used on the next restart), and
re-applied through the shared reload handler. Response:
```json
{ "accepted": true, "configured": true, "degraded": false }
```
Errors: `400 {"error":{"code":"BAD_REQUEST"}}` for a non-object/empty
body or an empty `path`; `400 {"error":{"code":"INVALID_CONFIG"}}` when
the resulting config fails `RuntimeConfig` validation (e.g. an
out-of-range value). Each accepted change emits one INFO line with the
changed dotted leaf paths only (never their values), using the same
`changed_paths` helper as the local control API.

### `GET /api/logs`
Query parameters (all optional):
- `subsystem` — exact subsystem label (see table above).
- `level` — minimum level as a number (`30`) or name (`WARNING`); an
  unrecognised name disables the level filter.
- `limit` — max entries returned (default `200`; `0` → none).

Response:
```json
{ "logs": [
    {"seq": 41, "ts": "2026-06-13T10:00:00+00:00", "level": "INFO",
     "levelno": 20, "logger": "otto_voice.media_server.server",
     "subsystem": "media_server", "message": "media server on …"}
  ],
  "cursor": 41 }
```
A non-integer `limit` returns `400`.

### `GET /api/test_template`
Returns the default detection-format template and placeholder for the
test-message flow, so the console can pre-fill the editable template:
```json
{ "template": "{\n  \"speaker\": \"unknown\",\n  \"heard\": \"[text]\", … }",
  "placeholder": "[text]" }
```

### `POST /api/control/{name}`
Mirrors the Control API `POST /control/{name}` endpoints exactly:
`mute`, `volume`, `profile`, `output_device`, `test_announcement`,
`test_turn`, `restart`, `reload`. Same request bodies, same responses,
same `409 {"error":{"code":"UNCONFIGURED"}}` guard on everything except
`restart`, same `UNSUPPORTED` / `INVALID_PROFILE` / `NO_CONFIG` codes.
`test_turn` additionally accepts an optional `prompt_template` (the
detection-format JSON the typed `text` is substituted into) and returns
`{"accepted": bool, "detail": str}`: the message is injected as a
simulated speech-detection result and **runs through the real state
machine** (gateway → TTS → cast), not a bypass. See
`docs/contracts/local-control-api.md` for the per-endpoint shapes.

### `GET /api/ws`
Upgrades to a websocket. The first message is
`{"type":"state","payload":<snapshot>}`. Thereafter the server streams:
- `{"type":"logs","payload":[<entry>, …]}` — new log entries since the
  last delivered `seq` (incremental tail), and
- `{"type":"state","payload":<snapshot>}` — periodic state refreshes.

The stream terminates cleanly when the client disconnects.

### `GET /api/mic`
Upgrades to a websocket for streaming the browser microphone into the
pipeline. The console captures the mic, downsamples to PCM16/16 kHz/mono,
and streams binary frames here. On connect the server opens a capture
**as if a wake word had fired** (no browser-side wake detection) and
replies `{"type":"started"}`; if the server is busy/not idle or mic
injection is unavailable it replies `{"type":"error","detail":...}` and
closes. Each binary frame is fed as audio; a text `"stop"` message (or
closing the socket) force-seals the capture, after which the turn runs
through capture → understanding (Gemini) → agent → TTS → cast. This
exercises the whole pipeline except wake-word detection — progress is
visible on `/api/ws` (state) and in the logs. A `?force=1` query
parameter runs the turn even when the analyzer marks the speech as not
directed at the assistant (the console's "reply even if not addressed to
Otto" checkbox), so a test utterance always reaches the agent.

## Error envelope

All errors use `{"error":{"code":"<CODE>","detail":"<text>"}}`, the same
envelope as the Control API.
