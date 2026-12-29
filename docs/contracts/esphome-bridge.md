# Contract: ESPHome compatibility bridge (Voice PE ↔ server)

Normative requirements: ORCH-R80..R85 in
`server/otto_voice/orchestration/README.md`. Companion docs:
`docs/architecture.md §2 #19–#20`, `docs/state-machine.md`
(signal-sink side effects), `docs/runbook.md §Testing with an
existing Home Assistant Voice PE`.

The bridge (`orchestration/esphome_bridge.py`) is an **optional
migration aid**: it lets Otto Voice use an unmodified Home Assistant
Voice PE as its microphone instead of the long-term WebSocket
transport (`audio-transport.md`). It is intentionally not the final
architecture (see `spec-traceability.md §C.7`) but preserves the
long-term direction: wake detection, prebuffer, and the state machine
stay on the server.

## Activation (config or environment variables)

The bridge can be configured through runtime config, environment variables,
or both (CORE-R87):

- **Control Web Console / Home Assistant / config** — the `esphome`
  section of `RuntimeConfig` (a console tab next to *gateway* and the
  HA connection options). Setting `esphome.host` activates the bridge on
  the next reload; `main.App._apply_esphome_bridge` rebuilds the bridge
  only when the effective settings change.
- **Environment variables** (legacy / bootstrap default) — used when
  `esphome.host` is empty, and as fallbacks for unset runtime fields when
  it is set. The environment-only bridge is activated when
  `OTTO_ESPHOME_HOST` is set (read in `main.py`).

### Field precedence

A non-empty runtime `esphome.host` does **not** replace the other bridge
settings wholesale. Each field is resolved independently in this order:

1. the runtime value, if supplied and non-empty (non-zero `udp_port`, or an
   explicitly supplied numeric field; model defaults are fallbacks);
2. the corresponding `OTTO_ESPHOME_*` environment variable;
3. the field default shown below.

Thus an empty runtime `password` or `noise_psk` retains the environment
secret, and `udp_port: 0` retains `OTTO_ESPHOME_UDP_PORT`. If neither runtime
nor environment supplies a value, port `6053`, satellite ID
`otto_ai_assistant`, mDNS timeout `3.0`, and the other defaults below apply.
An empty runtime host continues to leave an environment-configured bridge
untouched.

| Config field | Env var | Default | Purpose |
|--------------|---------|---------|---------|
| `esphome.host` | `OTTO_ESPHOME_HOST` | `""` = no config override | ESPHome device host/IP; empty preserves environment/default bridge settings. |
| `esphome.port` | `OTTO_ESPHOME_PORT` | `6053` | ESPHome native API port. |
| `esphome.mdns_timeout_s` | `OTTO_ESPHOME_MDNS_TIMEOUT_S` | `3.0` | Seconds to wait for mDNS-only resolution of `.local` names before normal-DNS fallback. |
| `esphome.udp_port` | `OTTO_ESPHOME_UDP_PORT` | `0` = OS picks a random ephemeral port | Local UDP port the bridge listens on for device audio. Set a fixed port (e.g. `6055`, outside the OS ephemeral range) when the satellite is behind a firewall rule. |
| `esphome.password` | `OTTO_ESPHOME_PASSWORD` | `""` | ESPHome API password, if any. |
| `esphome.noise_psk` | `OTTO_ESPHOME_NOISE_PSK` | `""` | ESPHome noise-encryption PSK (must equal the device `api.encryption.key`). |
| `esphome.satellite_id` | `OTTO_ESPHOME_SATELLITE_ID` | `otto_ai_assistant` | The `satellite_id` the bridged audio is attributed to. |

## Transport

- Control: `aioesphomeapi` connection to the device with
  `ReconnectLogic` (survives device restarts).
- Audio: the bridge opens a local UDP datagram port and returns it
  from the ESPHome `voice_assistant_start` handshake; the device then
  streams PCM16-LE / 16 kHz / mono datagrams to that port. Every
  datagram is forwarded as a frame to the same orchestrator entry
  point the WebSocket ingest uses (`on_frame(satellite_id, bytes)`).

### Address resolution and reconnects

- Literal IP addresses are passed through unchanged and logged as
  `literal`. Hostnames not ending in `.local` retain aioesphomeapi's
  existing resolution behaviour and are logged as `dns`.
- For a `.local` name, the bridge uses the client's zeroconf manager and
  aioesphomeapi's mDNS-only resolver. It passes the returned literal
  address list to `APIClient`, so the library's IP fast path is used and
  the system DNS result is never raced or dialled. Resolution waits at
  most `esphome.mdns_timeout_s` (default 3 seconds).
- If mDNS returns no addresses or fails, the bridge logs a WARNING and
  falls back to normal DNS. A successful connection logs the actual
  address at INFO with its source: `mdns`, `dns`, or `literal`.
- Address resolution runs immediately before every
  `start_resolve_host()` attempt. Reconnections therefore re-resolve
  instead of reusing an earlier address. Changing `esphome.host` through
  `/reload` stops the old bridge and starts a new one when the effective
  settings change; identical settings remain a no-op.

## Behavioral rules

- **Server-side wake stays authoritative.** Device-side
  wake-word starts (`wake_word_phrase` non-empty) are ignored; the
  bridge keeps the device in ambient-streaming mode and Otto runs
  openWakeWord on the server, so pre-roll extraction and the
  canonical state machine apply identically to both transports.
- **Listening LEDs only on real turns.** LED/listening animations are
  emitted only for turns Otto itself classifies as wake-triggered
  (`notify_capture_started(wake_triggered=True)`); ambient streaming
  must not flash the LEDs.
- **Hard turn close + re-arm.** On every turn close (success, error,
  abort, or forced idle reset) the bridge emits any remaining
  voice-assistant end events and `RUN_END`, then re-arms ambient
  streaming by toggling the discovered ambient-record switch (or
  pressing the voice-assistant button as fallback). Without this the
  Voice PE can remain visually stuck in a processing/TTS phase.
- **Failures stay local.** Bridge failures (entity discovery, event
  send, UDP listener) are logged at WARNING and never propagate into
  the orchestrator's turn handling.

## Turn lifecycle → ESPHome event mapping

The bridge implements the orchestrator's `TurnSignalSink` Protocol
(architecture §2 #20) and translates each notification into ESPHome
`voice_assistant_event` types:

| `TurnSignalSink` call | ESPHome events emitted |
|---|---|
| `notify_capture_started(wake_triggered=True)` | `RUN_START`, `STT_START`, `STT_VAD_START` |
| `notify_capture_started(wake_triggered=False)` | (none — ambient streams must not flash LEDs) |
| `notify_processing_started()` | `STT_VAD_END` (if listening), `STT_END`, `INTENT_START` |
| `notify_tts_started(text)` | close listening/intent if open, then `TTS_START(text=…)` |
| `notify_turn_finished()` / `notify_turn_error(detail)` | close any open phase events, then `TTS_END`, `RUN_END` |
| `force_idle_reset()` | same close-up routine, idempotent even with no turn in flight |

Conversation-mode follow-up turns deliberately call
`notify_capture_started(wake_triggered=True)` even though no wake
event fired, so the user gets the same "I'm listening" LEDs
(CONV-R60).
