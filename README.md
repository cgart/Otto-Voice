# Otto Voice

Home voice server for an omnipresent assistant ("Otto"). Implements the
v1 specification in `docs/architecture.md` plus `otto_voice_server_v3_spec.md`.

End-to-end pipeline:

```
satellite mic ─► WebSocket ─► ring buffer ─► openWakeWord
                                              │ (wake)
                                              ▼
                                          capture + silence endpointing
                                              │
                                              ▼
                                          Gemini multimodal AU ─► OpenClaw Gateway ─► reply text
                                                                                │
                                                                                ▼
                                                                          ElevenLabs/Gemini/Piper TTS
                                                                                │
                                                                                ▼
                                                                          Chromecast / Nest playback
```

Configuration, secrets and runtime controls are owned by the
**Otto Voice** Home Assistant custom integration (`custom_components/otto_voice/`).

Important implementation note:

- OpenClaw routing uses the documented Gateway OpenAI-compatible API
  with explicit session routing headers, and wraps voice turns in the
  same `[VOICE_INTERCOM_API]` style that already works with the local
  OpenClaw instance.
- For migration/testing, the server can also attach to an existing
  ESPHome Voice PE via `OTTO_ESPHOME_*` env vars and reuse the current
  Home Assistant "Start Voice Assistant" button / voice-assistant
  pipeline as a compatibility bridge.

## Quick links

- `docs/architecture.md` — system architecture
- `docs/state-machine.md` — runtime state machine
- `docs/contracts/*.md` — wire contracts (audio transport, control API,
  AU backend, OpenClaw connector, TTS, HA integration)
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

v1 in development. See `docs/spec-traceability.md` §C for design
decisions awaiting confirmation.
