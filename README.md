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
   the reply is **spoken only** — nothing is posted into the chat.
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
  integration provides the config flow, settings editor and credential
  storage, exposes the entities required by the spec, and mirrors live
  state via the WS coordinator.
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
  audio understanding, the **Hermes agent gateway** for the actual
  reply, and the configured TTS backend (ElevenLabs / Gemini TTS;
  Piper runs locally).

The same diagram is maintained as ASCII art in
`docs/architecture.md §1`; the PNG is generated from
`docs/images/architecture_diagram.py`.

Configuration, secrets and runtime controls are edited through the
**Otto Voice** Home Assistant custom integration
(`custom_components/otto_voice/`); the server's persisted `runtime.json`
remains the single source of truth for effective runtime settings.

Important implementation note:

- Hermes routing uses the documented Hermes OpenAI-compatible API.
  The connector always uses the Hermes request builders, resolves the
  configured chat session for read-only context, scopes agent memory
  with the session key, and retains recent voice exchanges across
  configuration reloads.
- For migration/testing, the server can also attach to an existing
  ESPHome Voice PE via `OTTO_ESPHOME_*` env vars and reuse the current
  Home Assistant Voice PE audio path as a compatibility bridge.
- In that bridge mode, Otto keeps the Voice PE in ambient-streaming
  mode, ignores device-side wake-triggered starts, runs wake detection
  on the server, caps post-wake capture at 10 seconds by default, and
  explicitly resets Voice PE LED phases when a turn returns to idle.

## Home Assistant integration

The Otto Voice server and the Home Assistant integration must run the same
release version.

### Install with HACS

1. In HACS, open **Custom repositories** and add
   `https://github.com/cgart/Otto-Voice` with the type **Integration**.
2. Install **Otto Voice**, then restart Home Assistant.
3. Open **Settings > Devices & services > Add integration** and select
   **Otto Voice**.

### Manual install

Copy `custom_components/otto_voice` into `/config/custom_components/`, restart
Home Assistant, then add **Otto Voice** under **Settings > Devices & services**.

## Home Assistant settings editor

The integration is an editor of the server config, not a second copy.
On first install, an unconfigured server (or a `GET /config` 404) receives
the full `POST /bootstrap` payload. On every later HA start or entry reload,
HA checks `GET /state` and sends only non-empty HA-owned credentials via a
partial `POST /reload`; if there are none, it skips the POST. It does not
reset the server's models, timeouts, prompts, home routing, session key or
other runtime fields from stale entry data. Pushed paths are logged at INFO
without values.

Hermes is the fixed agent gateway; initial setup and the Connection
options flow go directly to the connection details.

The options menu separates **Connection** from **Conversation**, **Audio
understanding**, **Home routing**, **Playback**, and **Wake word**. Connection
keeps credentials and connection defaults in `entry.data`; saving reloads the
entry and also merges the submitted non-secret connection values. Every other
section reads live values from `GET /config` and submits only its own partial
`POST /reload` payload. Those section values are not written to `entry.data`
and do not reload the entry.

Connection also edits the Otto Voice server URL (validated with
`GET /healthz` before saving) and the optional ESPHome satellite host,
port, UDP port, mDNS timeout, password, Noise PSK and satellite ID.
Initial setup leaves the server's environment/default bridge settings
untouched when the host is empty. Options pre-fill host, port, UDP port,
mDNS timeout and satellite ID from `GET /config`;
only non-empty ESPHome secrets join the HA-owned startup credential
merge, and empty secret fields are omitted on save so existing server
secrets survive.

For `.local` satellite names, the bridge resolves via mDNS only and passes
literal addresses to aioesphomeapi, preventing a stale system-DNS answer
from being dialled. The configurable `esphome.mdns_timeout_s` (default 3
seconds, env override `OTTO_ESPHOME_MDNS_TIMEOUT_S`) bounds the mDNS wait;
an empty result logs a WARNING and falls back to normal DNS. Every
reconnect resolves again, and successful connections log the actual
address and whether it came from `mdns`, `dns`, or `literal`. See
[`docs/contracts/ha-integration.md`](docs/contracts/ha-integration.md) and
[`docs/contracts/local-control-api.md`](docs/contracts/local-control-api.md)
for the wire contract, secret redaction and accepted-change logging.

## Quick links

- `docs/architecture.md` — system architecture
- `docs/state-machine.md` — runtime state machine
- `docs/contracts/*.md` — wire contracts (audio transport, control API,
  control web console, AU backend, gateway connector and Hermes
  gateway, ESPHome bridge, TTS, HA integration)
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

## Contributing

Read [AGENTS.md](AGENTS.md) for privacy, development, integration, and Git rules.

## Upgrading to 0.2.0

OpenClaw is removed and Hermes is the only agent gateway. Server and HA
migrations automatically remove obsolete provider fields from persisted
configuration, old bootstrap/reload payloads, and config-entry data and
options; no manual key cleanup is required.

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
migration path to an existing Home Assistant Voice PE setup: Hermes
gateway integration is wired, Gemini AU timeout logging is present, and
the ESPHome bridge now re-arms ambient streaming and closes LED phases
explicitly after each turn.
