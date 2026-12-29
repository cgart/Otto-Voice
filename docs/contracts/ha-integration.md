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
5. HA pushes the configuration it owns with `POST /reload`, which
   deep-merges it onto the server's current config (a full apply on a
   fresh server). Settings only the Control Web Console manages (e.g.
   the Hermes webhook url/secret) therefore survive HA restarts.
6. HA opens `WS /events`. Coordinator now mirrors server state into
   entities.

If the user deletes the integration, HA does NOT wipe server-side
secrets automatically; user can call `POST /reload` with empty config
to clear them, or use the runbook.

## Required HA entities (spec §15.6)

### `switch`
- `switch.otto_voice_mute` → toggles mute via `POST /control/mute`.
- `switch.otto_voice_post_voice_to_chat` → posts each voice exchange
  into the chat (`gateway.hermes_post_voice`, ORCH-R6E). State comes
  from `/state.post_voice_to_chat`; a toggle is applied with a partial
  `POST /reload {"gateway": {"hermes_post_voice": <bool>}}` and kept in
  the entry options so HA re-sends it on its next config push. The
  Hermes webhook url/secret themselves are set in the Control Web
  Console.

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
- They are pushed to the server only via `POST /bootstrap` (which is
  HTTPS in user installs that proxy with TLS; plain HTTP within trusted
  LAN per clarifications).
- They are **never** mirrored into entities, attributes, or logs.

## Required config-flow fields (spec §15.5)

- `voice_server_base_url` (string, e.g. `http://otto-voice:8766`)
- `gateway_provider` (select: `openclaw` / `hermes`, flow default `hermes`) — selects which agent gateway the connector talks to. The flow always sends the selection explicitly; the server-side `GatewayConfig` default stays `openclaw` for backward compatibility (CORE-R19). Wire-format details: [`gateway-openclaw.md`](gateway-openclaw.md), [`gateway-hermes.md`](gateway-hermes.md).
- `gateway_base_url` (string)
- `gateway_token` (password) — Bearer auth for either provider.
- `gateway_session_key` (password) — sent as `x-openclaw-session-key` (OpenClaw) or `x-hermes-session-key` (Hermes); routes the turn to the named agent session on the gateway.
- `gateway_agent_target` (string, default `openclaw/default`) — **OpenClaw provider only.** Sent as the OpenAI-compatible body `model` field; OpenClaw routes it to the agent. Ignored by Hermes (which uses `gateway_backend_model_override` for the body `model` instead).
- `gateway_message_channel` (string, default `telegram`) — **OpenClaw provider only.** Sent as `x-openclaw-message-channel`; pins the synthetic channel context the target session expects. Ignored by Hermes.
- `gateway_backend_model_override` (string) — **OpenClaw provider only, optional** (sent as `x-openclaw-model` when non-empty; forces a specific underlying LLM without changing the session). Not consumed by Hermes: its API server selects the actual LLM server-side and the connector always sends the cosmetic `"hermes-agent"` as the body `model`.
- `audio_understanding_backend` (select: `gemini`)
- `speech_synthesis_backend` (select: `elevenlabs`/`gemini`/`piper`)
- `gemini_api_key` (password, conditional)
- `elevenlabs_api_key` (password, conditional)
- `default_output_device` (select, populated from server discovery)
- `default_volume_profile` (select)

A second *reconfigure* flow allows updating any of these in place.
Saving it triggers an immediate config-entry reload, which re-runs
`POST /bootstrap` — the new settings reach the server right away
(no manual integration reload needed).

Both flows present the gateway settings in two steps: a provider
selection first, then a details form that only shows the fields
relevant to the chosen provider (`gateway_agent_target`,
`gateway_message_channel` and `gateway_backend_model_override` are
OpenClaw-only and hidden for Hermes).
