# `otto_voice.webadmin` — Control Web Console

## Purpose

`webadmin` is a standalone operator console for the Otto Voice server.
It is a sibling of `main.py`: a thin top-level surface that depends only
on `core` and never participates in the audio path. It gives an operator
a browser-based way to do everything the Home Assistant custom
integration can do **plus** two things HA does not expose:

- **Per-subsystem log visibility** — recent log output from every
  subsystem (audio processing, ingest, orchestration, audio
  understanding, gateway, media server, …), filterable by subsystem and
  level, available both as a polled REST endpoint and a streaming
  websocket.
- **Switch any runtime parameter** — the full `RuntimeConfig` tree is
  introspected into a flat list of parameter descriptors, and a single
  endpoint sets any leaf at runtime. Changes are persisted through the
  same `ConfigStore` the rest of the system uses, so they are **reused
  on the next server restart** (CORE-R15 / CORE-R16).

The console is served on its own port (default **8768**,
`OTTO_WEBADMIN_PORT`). It reuses the *same* callbacks `main.App` wires
into the Home Assistant `ControlApi`, so the two control surfaces stay
in lock step and the console never reaches into the orchestrator
directly.

This component is the implementation of
`docs/contracts/control-web-console.md`.

## Public API (what to import)

```python
from otto_voice.webadmin import (
    # HTTP server
    WebAdminServer,

    # log capture
    LogRingBuffer, LogCaptureHandler, install_log_capture,
    subsystem_of, SUBSYSTEMS,

    # parameter introspection / redaction
    describe_parameters, redact, nest_path, SECRET_FIELD_NAMES,
)
```

## Internal modules

| File          | What it does |
|---------------|--------------|
| `server.py`   | `aiohttp` server. Serves the console HTML, the JSON control/config/log API, and the websocket stream. Mirrors `core.api` `/control/*` semantics under `/api/control/*` and adds `/api/config`, `/api/parameters`, `/api/hermes/sessions` (session picker), `/api/logs`, `/api/subsystems`, `/api/ws`. |
| `logbuffer.py`| `LogRingBuffer` (bounded, thread-safe), `LogCaptureHandler` (root-logger handler feeding the buffer), `subsystem_of` (logger-name → subsystem label), `install_log_capture` (idempotent install). |
| `params.py`   | `describe_parameters` (Pydantic model → flat parameter descriptors), `redact` (mask secret leaves), `nest_path` (dotted path → nested dict). |
| `console.py`  | `CONSOLE_HTML`: a dependency-free single-page console served at `GET /`. |

## Requirements

These requirements specify *what* `webadmin` must provide. Each item
carries a stable `WEB-R*` ID referenced by the tests in
`server/tests/unit/test_requirements_webadmin.py`. "Shall" is normative.

Companion document: `docs/contracts/control-web-console.md`.

### Layering & exports

- **WEB-R1** `webadmin` shall depend only on `otto_voice.core`. It shall
  not import from `capture`, `orchestration`, or `media_server`, and no
  other package shall import `webadmin` except `main`. It never touches
  the audio path.
- **WEB-R2** The package shall export `WebAdminServer`, `LogRingBuffer`,
  `LogCaptureHandler`, `install_log_capture`, `subsystem_of`,
  `SUBSYSTEMS`, `describe_parameters`, `redact`, `nest_path`, and
  `SECRET_FIELD_NAMES` from `otto_voice.webadmin`.

### Log capture (`logbuffer.py`)

- **WEB-R10** `subsystem_of(logger_name)` shall classify an
  `otto_voice.*` logger into exactly one subsystem label, matching the
  most specific prefix first: gateway and audio-understanding backends
  (under `orchestration`) classify as `gateway` /
  `audio_understanding`; `capture` as `audio_processing`;
  `core.ingest` as `ingest`; `media_server` / `orchestration` /
  `webadmin` / `core` to their own labels. Any non-Otto logger
  classifies as `external`.
- **WEB-R11** `LogRingBuffer` shall be a bounded FIFO of structured
  entries. `append` shall stamp each entry with a strictly increasing
  `seq` and evict the oldest entry once `capacity` is exceeded.
  `last_seq()` shall return the highest assigned `seq`.
- **WEB-R12** `SUBSYSTEMS` shall be a stable, duplicate-free ordered
  list of the subsystem labels (including `external`) surfaced by the
  console.
- **WEB-R13** `LogRingBuffer.tail(limit, *, subsystem, min_levelno)`
  shall return the matching entries oldest-first within a window of the
  most-recent `limit` entries: `limit == 0` yields an empty list, a
  negative `limit` disables windowing, and `subsystem` / `min_levelno`
  filter by exact subsystem and minimum numeric level.
- **WEB-R14** `LogRingBuffer.since(cursor)` shall return every retained
  entry whose `seq` is strictly greater than `cursor`, oldest-first.
- **WEB-R15** `LogCaptureHandler.emit` shall append a
  `{seq, ts, level, levelno, logger, subsystem, message}` entry derived
  from the `LogRecord` (timestamp in UTC ISO-8601, message fully
  formatted). It shall never raise out of `emit`. Raw audio bytes are
  never logged anywhere, so only metadata is captured.
- **WEB-R16** `install_log_capture(buffer, *, root=None)` shall attach a
  single `LogCaptureHandler` to the root logger, first removing any
  previously installed `LogCaptureHandler` (idempotent across `App`
  rebuilds) while preserving unrelated handlers.

### Parameter introspection (`params.py`)

- **WEB-R30** `describe_parameters(model_cls)` shall return a flat list
  of descriptors — one per scalar/enum leaf — with a dotted `path`
  (recursing into nested and optional Pydantic models), an `optional`
  flag for `T | None` fields (both `typing.Union` and PEP 604 spellings),
  and a `secret` flag.
- **WEB-R31** A descriptor's `type` shall be `enum` for `Literal`
  fields (with an `options` list), otherwise `int` / `float` / `str` /
  `bool` (unknown scalar types fall back to `str`). Numeric
  `Field(...)` constraints shall surface as `minimum` / `maximum` /
  `exclusive_minimum` / `exclusive_maximum`, and a `default` shall be
  included when the field defines one.
- **WEB-R32** `SECRET_FIELD_NAMES` shall be `{api_key, gateway_token, hermes_webhook_secret}`
  (credentials only — `session_key` is a session *routing* key, not a
  credential, and is shown normally). `redact(value)` shall deep-copy
  `value`, masking any dict key in that set whose value is truthy while
  leaving empty/unset secrets and all non-secret values intact.
- **WEB-R33** `nest_path(path, value)` shall convert a dotted `path`
  plus `value` into the equivalent nested dict.
- **WEB-R34** `describe_parameters` shall attach operator metadata from
  `PARAM_META` to each descriptor whose path is registered: a `help`
  string describing what the setting configures, a `provider`
  (`"openclaw"` / `"hermes"`) **only** when the setting affects a single
  gateway provider, and optionally a `widget` (custom control id) or
  `hidden` flag. Settings used by both providers shall carry no
  `provider` key. The console renders `help` as a hover `?` tooltip,
  `provider` as a per-setting highlight, skips `hidden` descriptors, and
  renders the matching custom control for a `widget`. The Hermes session
  picker uses `widget: "hermes_session"` on `gateway.hermes_session_id`
  (and `hidden: true` on `gateway.hermes_session_title`, set together by
  the picker).

### HTTP server (`server.py`)

- **WEB-R40** `WebAdminServer.start()` shall bind an `aiohttp` server to
  the configured host/port and register: `GET /`, `GET /api/health`,
  `GET /api/state`, `GET /api/subsystems`, `GET /api/parameters`,
  `GET /api/config`, `GET /api/hermes/sessions`, `GET /api/secret`,
  `POST /api/config`, `GET /api/logs`, `GET /api/test_template`, every
  `POST /api/control/*`, `GET /api/ws`, and `GET /api/mic`. `stop()`
  before `start()` shall be a no-op.
- **WEB-R53** `GET /api/hermes/sessions` shall back the console session
  picker (ORCH-R6B). It shall return `409` when unconfigured, `400
  NOT_HERMES` when the selected provider is not `hermes`, `400
  UNSUPPORTED` when no fetch handler is wired, `502 HERMES_UNREACHABLE`
  when the handler reports failure, else `{"sessions": [...], "selected":
  <hermes_session_id>}`. The gateway call is delegated to the injected
  `on_hermes_sessions` handler (wired by `main`) so this module imports
  no orchestration code (WEB-R1).
- **WEB-R41** `GET /` shall serve the bundled single-page console as
  `text/html`.
- **WEB-R42** `GET /api/health` shall return `200 {"status":"ok"}`.
- **WEB-R43** `GET /api/state` (and the websocket `state` frames) shall
  return the `StateMachine.snapshot().as_json()` shape (CORE-R25),
  merged with any fields from an injected `extra_status` callable —
  used to surface `ha_connected` (whether the control API holds a live
  `/events` client) and `cast_available` (whether the selected output
  device appeared in the most recent cast-discovery scan). The console's
  status panel reads these.
- **WEB-R44** `GET /api/subsystems` shall return
  `{"subsystems": [...]}` (WEB-R12).
- **WEB-R45** `GET /api/parameters` shall return
  `{"parameters": [...]}` from `describe_parameters(RuntimeConfig)`.
- **WEB-R46** `GET /api/config` shall return
  `{"config": <redacted dump>, "configured": true}` for the persisted
  config (using the in-process config or loading from disk), or
  `{"config": null, "configured": false}` when none exists. Secrets are
  masked per WEB-R32.
- **WEB-R47** `POST /api/config` shall accept either a single
  `{"path": "<dotted>", "value": <v>}` leaf or a partial nested config
  object, deep-merge it onto the persisted config, persist the result
  (so it survives a restart), and re-apply via the injected reload
  handler, responding `{"accepted":true,"configured":<bool>,
  "degraded":<bool>}`. A non-object/empty body or empty `path` shall
  return `400 BAD_REQUEST`; a value failing `RuntimeConfig` validation
  shall return `400 INVALID_CONFIG`.
- **WEB-R48** `GET /api/logs` shall return
  `{"logs": [...], "cursor": <last_seq>}` honouring `subsystem`,
  `limit`, and `level` query parameters, where `level` accepts a
  numeric string or a level name and an unrecognised name disables the
  level filter. A non-integer `limit` shall return `400`.
- **WEB-R49** Each `POST /api/control/{mute,volume,profile,
  output_device,test_announcement,test_turn}` shall mirror the
  corresponding `core.api` `/control/*` endpoint exactly, including the
  `409 UNCONFIGURED` guard, validation errors, and the `UNSUPPORTED`
  test-turn path. `test_turn` shall forward the optional
  `prompt_template` and return the handler's
  `{"accepted": bool, "detail": str}` result (CORE-R86).
  `POST /api/control/restart` shall always be honoured.
  `POST /api/control/reload` shall match `core.api` `/reload`
  (deep-merge partial bodies, reload persisted config on an empty body,
  `400 NO_CONFIG` when nothing is persisted).
- **WEB-R50** `GET /api/ws` shall upgrade to a websocket whose first
  message is `{"type":"state","payload":<snapshot>}`, then stream new
  log entries as `{"type":"logs","payload":[...]}` (tracked by `seq`
  cursor) and periodic `{"type":"state",...}` updates, terminating
  cleanly when the client disconnects.
- **WEB-R51** All error responses shall use the envelope
  `{"error":{"code":"<CODE>","detail":"<text>"}}`.
- **WEB-R56** `WebAdminServer.start()` shall serve over HTTPS when given
  an `ssl_context`, else HTTP. `main.App` shall build that context from a
  self-signed cert/key under the config dir
  (`webadmin-cert.pem` / `webadmin-key.pem`, generated on first use by
  `ensure_self_signed_cert`; operator-supplied files are reused as-is)
  when `OTTO_WEBADMIN_TLS=1`. HTTPS makes the browser a secure context,
  which the microphone injection (WEB-R55) requires on a LAN IP.
- **WEB-R55** `GET /api/mic` shall upgrade to a websocket for streaming
  the operator's browser microphone into the pipeline. On connect it
  shall call the injected `on_mic_start(force, wake)`; when that returns
  falsy, or no mic handlers are wired, it shall send
  `{"type":"error","detail":...}` and close. On success it shall send
  `{"type":"started"}`, forward each binary frame via `on_mic_frame`,
  and on a text `"stop"` message or socket close call `on_mic_stop`. Two
  query flags shape the run, both defaulting to off:
   - `?force=1` runs the turn even on non-directed/unintelligible speech
     (console "reply even if not addressed to Otto").
   - `?wake=1` routes the frames through real wake-word detection (the
     operator must say the wake phrase) instead of capturing immediately
     (ORCH-R38) — exercising the full external-device path including
     wake detection. With `wake` off, the whole pipeline is driven
     except wake-word detection (ORCH-R91).
- **WEB-R52** `GET /api/secret?path=<dotted>` shall return
  `{"path":<path>,"value":<unredacted value>}` for a secret leaf
  (last path segment in `SECRET_FIELD_NAMES`), powering the console's
  per-field "eye" reveal. A missing path or a non-secret leaf shall
  return `400`; an unconfigured server `409`; an unknown path `404`. It
  is restricted to secret leaves so it cannot serve as a generic
  config-read bypass.
- **WEB-R54** `GET /api/test_template` shall return
  `{"template": <DEFAULT_TEST_TEMPLATE>, "placeholder": "[text]"}` — the
  default detection-format JSON template and the placeholder token — so
  the console can pre-fill the editable template for the test-message
  flow. The server substitutes the typed message into the template
  (JSON-escaped) before parsing it into an `AudioUnderstanding` and
  injecting it (CORE-R86 / ORCH-R90).

### Wiring (`main.py`)

- **WEB-R60** `main.App` shall install the log-capture handler on the
  root logger and start a `WebAdminServer` (default port 8768,
  `OTTO_WEBADMIN_PORT`; buffer size `OTTO_LOG_BUFFER_SIZE`) wired with
  the same `on_reload` / `on_restart` / `on_test_announcement` /
  `on_test_turn` callbacks as the Home Assistant `ControlApi`, so both
  control surfaces apply changes identically.
