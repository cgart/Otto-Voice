# Otto Voice

Home voice server for an omnipresent assistant ("Otto"). Implements the
v1 specification described in `docs/architecture.md` and traced in
`docs/spec-traceability.md`.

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
  Home Assistant Voice PE audio path as a compatibility bridge.
- In that bridge mode, Otto keeps the Voice PE in ambient-streaming
  mode, ignores device-side wake-triggered starts, runs wake detection
  on the server, caps post-wake capture at 10 seconds by default, and
  explicitly resets Voice PE LED phases when a turn returns to idle.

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

v1 is in active implementation. The current branch reflects the live
migration path to an existing Home Assistant Voice PE setup: OpenClaw
Gateway integration is wired, Gemini AU timeout logging is present, and
the ESPHome bridge now re-arms ambient streaming and closes LED phases
explicitly after each turn.
