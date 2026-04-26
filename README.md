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
                                          Gemini multimodal AU ─► OpenClaw ─► reply text
                                                                                │
                                                                                ▼
                                                                          ElevenLabs/Gemini/Piper TTS
                                                                                │
                                                                                ▼
                                                                          Chromecast / Nest playback
```

Configuration, secrets and runtime controls are owned by the
**Otto Voice** Home Assistant custom integration (`custom_components/otto_voice/`).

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
