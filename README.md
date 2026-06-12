# Otto Voice

Home voice server for an omnipresent assistant ("Otto").

The normative v1 specification lives **in the source tree**: each
software unit's README carries stable requirement IDs that tests and
docs reference —
`server/otto_voice/core/README.md` (`CORE-R*`),
`server/otto_voice/capture/README.md` (`CAP-R*`),
`server/otto_voice/orchestration/README.md` (`ORCH-R*`, `CONV-R*`),
`server/otto_voice/media_server/README.md` (`MS-R*`).
`docs/architecture.md` describes the overall design and
`docs/spec-traceability.md` maps the original spec sections to those
artifacts.

## System architecture

![Otto Voice architecture](docs/images/architecture.png)

What the diagram shows (numbers trace one voice turn end to end):

- **Microphone source** — a Home Assistant Voice PE (ESPHome firmware)
  is the only mic in v1. It streams PCM audio either via the optional
  ESPHome compatibility bridge (current migration path) or via the
  long-term WebSocket transport on port 8765.
- **Otto Voice server** — single Docker container, host networking,
  hosts three independently-bound services on the LAN:
  - control API on **8766** (REST + WS) for Home Assistant,
  - audio ingest on **8765** (WebSocket) for satellites,
  - media HTTP on **8767** (one-shot MP3 URLs the cast device pulls).
- **Audio pipeline** — ring buffer, openWakeWord, silence
  end-pointing and capture feed the **Orchestrator**: the
  state-machine driver that also builds voice events and runs
  conversation mode (dashed loop — a `[VOICE_CONTINUE]` marker in
  the agent reply re-opens the microphone without a new wake word).
- **Home Assistant** — control plane only. The `otto_voice` custom
  integration owns the config flow + secrets, exposes the entities
  required by the spec, and mirrors live state via the WS coordinator.
- **Cast output** — the Orchestrator publishes a TTS clip to the
  internal media HTTP server, then `pychromecast` tells the
  Chromecast / Google Nest device to play that LAN URL.
- **Agent & AI services** — the only outbound traffic: Gemini for
  audio understanding, the **Agent Gateway** (OpenClaw or Hermes,
  selected by `gateway_provider`) for the actual reply, and the
  configured TTS backend (ElevenLabs / Gemini TTS; Piper runs
  locally).

The same diagram is maintained as ASCII art in
`docs/architecture.md §1`; the PNG is generated from
`docs/images/architecture_diagram.py`.

Configuration, secrets and runtime controls are owned by the
**Otto Voice** Home Assistant custom integration
(`custom_components/otto_voice/`).

Important implementation note:

- OpenClaw routing uses the documented Gateway OpenAI-compatible API
  with explicit session routing headers, and wraps voice turns in the
  same `[VOICE_INTERCOM_API]` style that already works with the local
  OpenClaw instance.
- For migration/testing, the server can also attach to an existing
  ESPHome Voice PE via `OTTO_ESPHOME_*` env vars and reuse the current
  Home Assistant Voice PE audio path as a compatibility bridge.
- In that bridge mode, Otto keeps the Voice PE in ambient-streaming
  mode, ignores device-side wake-triggered starts, runs wake detection
  on the server, caps post-wake capture at 10 seconds by default, and
  explicitly resets Voice PE LED phases when a turn returns to idle.

## Quick links

- `docs/architecture.md` — system architecture
- `docs/state-machine.md` — runtime state machine
- `docs/contracts/*.md` — wire contracts (audio transport, control API,
  AU backend, gateway connector [OpenClaw / Hermes], ESPHome bridge,
  TTS, HA integration)
- `docs/spec-traceability.md` — spec → architecture mapping & self-consistency
- `docs/deployment.md` — Docker / volumes / ports / networking
- `docs/extensibility.md` — v2 / v3 forward-compat notes
- `docs/runbook.md` — first-time bring-up + troubleshooting

## Repository layout

```
server/                     Python 3.11 runtime (asyncio)
custom_components/otto_voice/  Home Assistant integration
models/wakeword/            ONNX wake-word models (gitignored)
docker/                     Dockerfile, healthcheck
docs/                       architecture + contracts + runbook
docker-compose.yml
.env.example
```

## Running tests

```sh
cd server
pip install -e '.[dev]'
pytest -q
```

## Status

v1 is in active implementation. The current branch reflects the live
migration path to an existing Home Assistant Voice PE setup: OpenClaw
Gateway integration is wired, Gemini AU timeout logging is present, and
the ESPHome bridge now re-arms ambient streaming and closes LED phases
explicitly after each turn.
