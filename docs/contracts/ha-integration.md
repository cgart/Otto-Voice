# Contract: Home Assistant integration ↔ voice server

Spec reference: §15.

## Roles

- **HA integration** = control plane and settings editor. It keeps the
  initial connection details and HA-owned credentials in the config entry.
- **Voice server** = data plane. Its persisted `runtime.json` is the single
  source of truth for the effective runtime config; HA does not maintain a
  second copy of the editable server settings.

## Startup and first-install flow

1. User installs `custom_components/otto_voice` and runs *Add
   Integration → Otto Voice*.
2. The config flow asks for the voice server base URL and checks
   `GET /healthz`, then asks for the Hermes gateway, other backends,
   credentials, and connection defaults.
3. During entry setup HA calls `GET /state`. For a configured server it
   also calls `GET /config` to confirm that a config exists.
4. If the server reports `configured == false`, or `GET /config` returns
   `404 NO_CONFIG`, HA calls `POST /bootstrap` with the full initial
   payload. This is the first-install path.
5. Otherwise HA calls `POST /reload` with only non-empty HA-owned
   credentials: `gateway.gateway_token`,
   `audio_understanding.gemini.api_key`, `tts.elevenlabs.api_key`,
   `tts.gemini.api_key` when Gemini TTS is selected, and non-empty
   `esphome.password` / `esphome.noise_psk`. If none is non-empty,
   HA skips the POST. Models, timeouts, prompts, home routing, session keys
   and all other server-side settings are not reset from entry data.
6. HA logs the pushed dotted paths without values and opens `WS /events`.
   The coordinator mirrors server state into entities.

## Config-entry upgrades

Version-1 config entries are migrated automatically to version 2. The
migration removes obsolete gateway provider fields from both `entry.data`
and `entry.options`, preserves every other field (including the ESPHome UDP
port and mDNS timeout), and requires no manual cleanup.

If the user deletes the integration, HA does not wipe the server config or
its secrets. Server-side removal is a separate administrative operation.

## Required HA entities (spec §15.6)

### `switch`
- `switch.otto_voice_mute` → toggles mute via `POST /control/mute`.

### `select`
- `select.otto_voice_audio_understanding_backend`
- `select.otto_voice_speech_synthesis_backend`
- `select.otto_voice_output_device` — populated from
  `GET /state.discovered_devices` (cast device list).
- `select.otto_voice_volume_profile` — silent / quiet / normal / loud.

### `number`
- `number.otto_voice_volume` — 0–100, step 1.

### `button`
- `button.otto_voice_reload_configuration` — `POST /reload`.
- `button.otto_voice_restart` — `POST /control/restart`.
- `button.otto_voice_test_announcement` — `POST /control/test_announcement`
- `text.otto_voice_test_message` — local draft for the test turn (not pushed to the server on its own)
- `button.otto_voice_send_test_message` — sends the draft via `POST /control/test_turn` (gateway → agent → TTS → cast)
  with the text from a service-call data field, or a default.

### `sensor`
- `sensor.otto_voice_server_status` — string: `unconfigured/idle/wake_hit/capturing/processing/responding/cooldown/error`.
- `sensor.otto_voice_active_session_state` — short label (idle / in turn).
- `sensor.otto_voice_current_output_device`
- `sensor.otto_voice_current_volume_profile`
- `sensor.otto_voice_last_transcript`
- `sensor.otto_voice_last_speaker`
- `sensor.otto_voice_last_scene_summary`
- `sensor.otto_voice_last_wake_timestamp` — `device_class: timestamp`.

### `binary_sensor`
- `binary_sensor.otto_voice_connected` — on iff the server is
  reachable (coordinator updates succeed) **and** a satellite is
  streaming (`/state.satellite_connected == true`). A satellite
  WS disconnect therefore flips this sensor off (see
  `audio-transport.md §Heartbeat`).
- `binary_sensor.otto_voice_listening` — satellite is streaming + state ∈ {IDLE, WAKE_HIT, CAPTURING} + not muted.
- `binary_sensor.otto_voice_speaking` — state == RESPONDING.

## Secrets handling

- Secret fields in the config flow have `selector: { text: { type: password } }`.
- They are stored in HA's `config_entry.data` (not `options`), which HA
  handles as encrypted-at-rest with the HA storage subsystem.
- They are pushed via `POST /bootstrap` on first install and via partial
  `POST /reload` on later starts or connection saves. Empty credentials are
  not pushed over an existing server value.
- They are **never** mirrored into entities, attributes, or logs. Startup
  and accepted-change logs contain dotted paths only.

## Required config-flow fields (spec §15.5)

- `voice_server_base_url` (string)
- `gateway_base_url` (string) — root of the Hermes API server. Wire-format details: [`gateway-hermes.md`](gateway-hermes.md).
- `gateway_token` (password) — Bearer auth for Hermes.
- `gateway_session_key` (password) — sent as `x-hermes-session-key`; scopes the agent's memory and supplies the `chat_id:thread_id` suffix used to resolve read-only chat context.
- `audio_understanding_backend` (select: `gemini`)
- `speech_synthesis_backend` (select: `elevenlabs`/`gemini`/`piper`)
- `gemini_api_key` (password, conditional)
- `elevenlabs_api_key` (password, conditional)
- `default_output_device` (select, populated from server discovery)
- `default_volume_profile` (select)
- `esphome_host` (optional string; empty preserves the server
  environment/default bridge settings)
- `esphome_port` (optional number, 1–65535, default 6053)
- `esphome_udp_port` (optional number, 0–65535, default 0 = server/env default)
- `esphome_mdns_timeout_s` (optional number, default 3.0 seconds)
- `esphome_password` (optional password; empty keeps the server's current value)
- `esphome_noise_psk` (optional password)
- `esphome_satellite_id` (optional string)

## Options menu

The options flow opens a menu with **Connection**, **Conversation**,
**Audio understanding**, **Home routing**, **Playback**, and **Wake word**.

- **Connection** retains the Hermes gateway details step and stores its
  values in `entry.data`. It edits the Otto Voice server URL and the
  ESPHome satellite host, port, UDP port, mDNS timeout, password, Noise PSK
  and satellite ID.
  Saving first validates the target server URL with `GET /healthz` (a
  failure shows `cannot_connect` and does not save), then reloads the
  entry, which merges only the non-empty credentials as described above.
  A following partial `POST /reload` applies the connection values and
  the `esphome` section. Empty ESPHome secret fields are omitted so the
  existing server secrets are kept. Host, port, UDP port, mDNS timeout and
  satellite ID are pre-filled from live `GET /config` values and are not
  pushed on later startups; only the two ESPHome secrets are HA-owned
  startup credentials.
- Every other section pre-fills exclusively from live `GET /config` values,
  never from `entry.data`. Submit sends only that section's partial
  `POST /reload` payload. These values are not written to `entry.data` and
  saving them does not reload the entry. A read or write failure shows
  `cannot_connect` on the form.

The conversation section edits `gateway.session_key`,
`gateway.timeout_ms` (default 12000 ms), `gateway.hermes_context_messages`
(default 40; `0` disables chat context; maximum 500),
`conversation.enabled`, and `conversation.max_consecutive_turns`. Audio
understanding edits the Gemini model, timeout and multiline prompt. Home
routing edits all listed routing, session, history, persona and pass-token
fields. Playback edits clip/cooldown values, profile volumes and automatic
volume; wake word edits confidence and cooldown. Number, boolean, text and
multiline selectors mirror the server models' types and bounds.

The initial flow presents the Hermes gateway base URL, bearer token,
and session key in one step. Connection presents the base URL and bearer
token; the session key remains editable in Conversation. The Control
Web Console also exposes `gateway.hermes_session_source` (default
`telegram`) and a session picker that persists `gateway.hermes_session_id`
and `gateway.hermes_session_title` as fallbacks for automatic context
resolution. See [`gateway-hermes.md`](gateway-hermes.md) for the resolution
order and read-only context behavior.
