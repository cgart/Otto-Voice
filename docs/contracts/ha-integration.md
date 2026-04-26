# Contract: Home Assistant integration ↔ voice server

Spec reference: §15.

## Roles

- **HA integration** = control plane. Owns secrets and runtime config UI.
- **Voice server** = data plane. Holds the effective config and runs the
  audio pipeline.

## Bootstrap flow

1. User installs `custom_components/otto_voice` and runs *Add
   Integration → Otto Voice*.
2. Config flow asks for: voice server base URL.
3. HA hits `GET /healthz` to verify reachability, then `GET /state`.
4. Config flow then asks for backend selections + secrets via a
   *reconfigure* style flow (so secrets never appear as entities).
5. HA calls `POST /bootstrap` with the full effective configuration.
6. HA opens `WS /events`. Coordinator now mirrors server state into
   entities.

If the user deletes the integration, HA does NOT wipe server-side
secrets automatically; user can call `POST /reload` with empty config
to clear them, or use the runbook.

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
- `binary_sensor.otto_voice_connected` — server reachable.
- `binary_sensor.otto_voice_listening` — satellite is streaming + state ∈ {IDLE, WAKE_HIT, CAPTURING}.
- `binary_sensor.otto_voice_speaking` — state == RESPONDING.

## Secrets handling

- Secret fields in the config flow have `selector: { text: { type: password } }`.
- They are stored in HA's `config_entry.data` (not `options`), which HA
  handles as encrypted-at-rest with the HA storage subsystem.
- They are pushed to the server only via `POST /bootstrap` (which is
  HTTPS in user installs that proxy with TLS; plain HTTP within trusted
  LAN per clarifications).
- They are **never** mirrored into entities, attributes, or logs.

## Required config-flow fields (spec §15.5)

- `voice_server_base_url` (string, e.g. `http://otto-voice:8766`)
- `openclaw_base_url` (string)
- `openclaw_gateway_token` (password)
- `openclaw_session_key` (password)
- `openclaw_agent_target` (string, default `openclaw/default`) — sent as the OpenAI-compatible `model` field; OpenClaw routes it to the agent.
- `openclaw_message_channel` (string, default `telegram`) — sent as `x-openclaw-message-channel`; pins the synthetic channel context the target session expects.
- `openclaw_backend_model_override` (string, optional) — sent as `x-openclaw-model` when non-empty; lets you force a specific underlying LLM (e.g. `anthropic/claude-sonnet-4-6`) without changing the session.
- `audio_understanding_backend` (select: `gemini`)
- `speech_synthesis_backend` (select: `elevenlabs`/`gemini`/`piper`)
- `gemini_api_key` (password, conditional)
- `elevenlabs_api_key` (password, conditional)
- `default_output_device` (select, populated from server discovery)
- `default_volume_profile` (select)

A second *reconfigure* flow allows updating any of these in place.
