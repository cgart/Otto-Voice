# Otto Voice

Home voice server for an omnipresent assistant ("Otto").

## Project goal

Otto is a **seamless, omnipresent home voice assistant**: one always-on
microphone in the room, streaming continuously to a home server, that
only ever speaks up when the family actually addresses it — and when it
does, it answers as an agent that already knows everything.

The flow this project implements end to end:

1. A Home Assistant Voice PE device streams its microphone to the Otto
   Voice server **continuously** (ambient streaming — no button, no
   device-side wake handling).
2. The **server** detects the wake word, then records until silence,
   prepending a few seconds of pre-wake audio from a rolling buffer so
   nothing said before the trigger is lost.
3. The sealed clip goes to a multimodal AI (Gemini) for **full audio
   understanding**: it returns a structured JSON analysis — verbatim
   transcript, who spoke, tone, background sounds, acoustic scene, and
   crucially whether the speech was *directed at the assistant* at all.
   Overheard family conversation that wasn't meant for Otto is silently
   dropped here; nothing is stored.
4. Turns that pass the filter are answered by the agent **with the
   context of a known, pre-existing agent session** — in the primary
   deployment, a Telegram group chat where a Hermes agent bot already
   runs. It is as if Otto were sitting in that chat: the agent answers
   a spoken question knowing everything recently discussed there, but
   the reply is spoken. Optionally (`gateway.hermes_post_voice`) each
   voice exchange — the transcribed request and Otto's answer — is also
   posted into the chat as one message, so the family sees it and later
   text or voice turns there have it in context.
5. The agent's reply is synthesized to speech (ElevenLabs / Gemini
   TTS / local Piper) and played on the room's Chromecast / Google
   Nest device. If the agent asks to keep listening
   (`[VOICE_CONTINUE]`), the microphone re-opens without a new wake
   word — a natural back-and-forth conversation.

Home Assistant is deliberately **control plane only**: a custom
integration owns configuration, secrets, and runtime controls
(mute, volume, output device), but never touches the audio path.

## Specification

The normative v1 specification lives **in the source tree**: each
software unit's README carries stable requirement IDs that tests and
docs reference —
`server/otto_voice/core/README.md` (`CORE-R*`),
`server/otto_voice/capture/README.md` (`CAP-R*`),
`server/otto_voice/orchestration/README.md` (`ORCH-R*`, `CONV-R*`),
`server/otto_voice/media_server/README.md` (`MS-R*`),
`server/otto_voice/webadmin/README.md` (`WEB-R*`).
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
  hosts four independently-bound services on the LAN:
  - control API on **8766** (REST + WS) for Home Assistant,
  - audio ingest on **8765** (WebSocket) for satellites,
  - media HTTP on **8767** (one-shot MP3 URLs the cast device pulls),
  - control web console on **8768** (HTTP + WS) for an operator
    browser — per-subsystem logs and live switching of any runtime
    parameter.
- **Audio pipeline** — ring buffer, openWakeWord, silence
  end-pointing and capture feed the **Orchestrator**: the
  state-machine driver that also builds voice events and runs
  conversation mode (dashed loop — a `[VOICE_CONTINUE]` marker in
  the agent reply re-opens the microphone without a new wake word).
- **Home Assistant** — control plane only. The `otto_voice` custom
  integration owns the config flow + secrets, exposes the entities
  required by the spec, and mirrors live state via the WS coordinator.
- **Control Web Console** (`webadmin`, port 8768) — a second control
  plane for an operator browser: it shows recent log output from every
  subsystem (audio processing, ingest, orchestration, audio
  understanding, gateway, media server, …) and lets you switch any
  runtime parameter, persisted so the change survives a restart. Also
  control plane only — it never touches the audio path.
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
  control web console, AU backend, gateway connector [OpenClaw /
  Hermes], ESPHome bridge, TTS, HA integration)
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

Requires **Python 3.11** exactly — `openwakeword`'s `tflite-runtime` dependency
has no wheels for Python 3.12+.

```sh
cd server
python3.11 -m venv .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/pytest -q
```

## Status

v1 is in active implementation. The current branch reflects the live
migration path to an existing Home Assistant Voice PE setup: OpenClaw
Gateway integration is wired, Gemini AU timeout logging is present, and
the ESPHome bridge now re-arms ambient streaming and closes LED phases
explicitly after each turn.
