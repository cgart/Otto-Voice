# Spec → Architecture traceability

**Where the spec lives.** The normative v1 requirements are maintained
*in the source tree*, as stable requirement IDs inside each software
unit's README:

- `server/otto_voice/core/README.md` — `CORE-R*`
- `server/otto_voice/capture/README.md` — `CAP-R*`
- `server/otto_voice/orchestration/README.md` — `ORCH-R*`, `CONV-R*`
- `server/otto_voice/media_server/README.md` — `MS-R*`
- `server/otto_voice/webadmin/README.md` — `WEB-R*` (Control Web
  Console: per-subsystem logs + runtime-parameter switching; a v1.x
  operator-tooling extension beyond the original spec §-numbered set)

Tests and design docs reference those IDs. The `§N` numbering used
throughout this document (and in the "Spec reference" headers of the
other docs) refers to the *original v1 specification* from which those
per-package requirements were transposed; the table below maps each
original section to the architecture artifact and implementation
module that satisfies it. Inconsistencies and assumed defaults are
flagged at the bottom.

| Spec § | Topic | Architecture artifact | Implementation module | Verified by |
|--------|-------|------------------------|------------------------|-------------|
| §1 | Purpose | `architecture.md §1, §2` | (whole project) | end-to-end test |
| §2 | Scope (in/out) | `architecture.md §10` | (n/a) | inspection |
| §3.1 | AU backend def | `contracts/audio-understanding-backend.md` | `backends/audio_understanding/*` | unit + contract |
| §3.2 | TTS backend def | `contracts/tts-backend.md` | `backends/tts/*` | unit + contract |
| §3.3 | Gateway connector def (OpenClaw / Hermes) | `contracts/gateway-connector.md` | `backends/gateway/*` | unit + contract |
| §3.4 | HA control plane | `contracts/ha-integration.md` | `custom_components/otto_voice/*` | manual + integration |
| §4 | High-level architecture | `architecture.md §1–§3` | `orchestrator.py` | inspection |
| §5 | Required end-to-end flow | `state-machine.md` | `orchestrator.py` | E2E test |
| §6.1 | Mic transport (WS) | `contracts/audio-transport.md` | `ingest.py` | contract test |
| §6.2 | PCM16/16k/mono/20ms | `contracts/audio-transport.md` | `ingest.py` framing | unit |
| §6.3 | Ring buffer 8 s, 5–15 | `architecture.md §2 #2` | `ringbuffer.py` | unit |
| §7.1 | Wake on server | `architecture.md §2 #3` | `wakeword.py` | inspection |
| §7.2 | Wake event metadata + dedupe | `state-machine.md` Drivers, Cooldown | `wakeword.py`, `orchestrator.py` | unit |
| §7.3 | Multi-word phrase | (config default = ok_nabu) | `models/wakeword/` | manual |
| §8.1 | Capture window defaults | `contracts/local-control-api.md` /bootstrap | `capture.py` | unit |
| §8.2 | Silence detector | `architecture.md §2 #4` | `silence.py` | unit (multiple) |
| §8.3 | Endpointing rule | `state-machine.md` guards | `capture.py` | unit |
| §9.1–9.3 | AU role + fields | `contracts/audio-understanding-backend.md` | `backends/audio_understanding/base.py` | contract |
| §9.4 | Decision rule | `state-machine.md` guard `PROCESSING → RESPONDING` | `orchestrator.py` | unit |
| §9.5 | Gemini recommended | `contracts/audio-understanding-backend.md` | `backends/audio_understanding/gemini.py` | manual |
| §10.1–10.3 | Agent-backend responsibility + connector model + session | `contracts/gateway-connector.md` | `backends/gateway/connector.py` (+ `openclaw.py` / `hermes.py`) | unit + contract |
| §10.4 | Voice-event format | `contracts/gateway-connector.md` | `backends/gateway/event_builder.py` | unit |
| §10.5 | Suggested API behavior | `contracts/gateway-connector.md` | (assumption documented) | inspection |
| §11 | TTS backends | `contracts/tts-backend.md` | `backends/tts/*` | unit |
| §12.1 | Output device | `architecture.md §2 #13` | `playback.py` | unit (mocked) |
| §12.2 | Output controls | `contracts/local-control-api.md` /control/* | `api.py` | unit |
| §12.3 | Playback observability | `architecture.md §2 #13` events | `playback.py` | unit |
| §12.4 | Cooldown (default 2 s) | `state-machine.md` | `orchestrator.py` | unit |
| §13 | Volume profiles (+ automatic loudness-driven selection) | `architecture.md §2 #14`, `extensibility.md v3` | `profiles.py`, `capture/loudness.py` | unit |
| §14 | Mute | `state-machine.md` Mute rule | `state.py`, `orchestrator.py` | unit |
| §15.1–15.4 | HA control plane + secrets | `contracts/ha-integration.md` | `custom_components/otto_voice/config_flow.py` | manual |
| §15.5 | HA fields | `contracts/ha-integration.md` config-flow fields | `config_flow.py` | manual |
| §15.6 | HA entities (full list) | `contracts/ha-integration.md` Required entities | `*.py` per platform | manual |
| §15.7 | HA transport REST + WS | `contracts/local-control-api.md` | `api.py`, `coordinator.py` | contract |
| §16 | Secrets handling | `contracts/ha-integration.md`, `architecture.md §6` | `config.py` (mode 0600) | unit |
| §17 | Runtime API endpoints | `contracts/local-control-api.md` | `api.py` | contract |
| §18 | State machine | `state-machine.md` | `state.py` | unit (every transition) |
| §19 | Privacy + data handling | `architecture.md §2 #2`, `deployment.md` Logs | `ringbuffer.py`, logging config | inspection |
| §20 | Containerization | `deployment.md` | `docker-compose.yml`, `docker/Dockerfile` | smoke |
| §21 | Extensibility v2/v3 | `extensibility.md` | (interfaces) | inspection |
| §22.1–22.5 | Tests | this table | `server/tests/**` | CI |

## Self-consistency check

I went through every spec line looking for contradictions with the
architecture. Findings:

### A. Confirmed consistent

- Wake-word location (server, §7.1) is consistent with central
  prebuffer extraction (§6.3) — same component.
- "One active TTS backend at runtime" (§11.3) is consistent with the
  HA `select.speech_synthesis_backend` design.
- "Profile selection is manual only" (§13.3) was the v1 baseline
  (`ManualProfileSelector`); the v3 seam in `extensibility.md` is now
  filled by `AutoProfileSelector` (room-loudness driven, opt-in via
  `playback.auto_volume.enabled`).
- "Voice server may start UNCONFIGURED" (§15.2) is consistent with
  the state-machine `UNCONFIGURED` state and the `409` semantics on
  control endpoints.
- "Idle audio not persisted" (§19) is consistent with memory-only
  ring buffer and the explicit logging rule excluding raw audio.

### B. Defaults that the spec leaves open — chosen here, surfaced for confirmation

| Topic | Source | Chosen default | Why |
|-------|--------|----------------|-----|
| Wake-word engine (§25) | open | openWakeWord | only viable open-source + custom-trainable option per clarifications. |
| Mic transport framing (§25) | open | binary frames, JSON `hello` once | matches §6.1 recommendation; minimal overhead. |
| Gemini model (§25) | open | `gemini-2.5-pro` | strongest audio understanding; configurable via `/bootstrap`. |
| Max post-wake capture (§25) | open | `10s` | lowers Gemini timeout pressure in the live Voice PE bridge while preserving enough room for short natural utterances. |
| OpenClaw payload (§25) | open | `POST /v1/chat/completions` with `x-openclaw-session-key` | matches documented Gateway API and the already-working local voice-intercom integration style. |
| Chromecast adapter (§25) | open | `pychromecast` | confirmed by user. |
| Secret persistence (§25) | open | persist to `/config/runtime.json` mode 0600 | option B per clarifications. |
| HA push semantics (§25) | open | synchronous-acked, no version vector in v1 | simpler; revisit if multi-HA in v2. |

### C. Issues found / decisions worth a second look

1. **Spec §10.4 says "transcript, speaker, tone, background, action,
   scene, room/device id, local timestamp" must be in the voice
   event.** The architecture matches, but the message is intentionally
   shaped as a voice-style user turn plus `[VOICE_INTERCOM_API]`
   envelope because that is the known-good pattern for this OpenClaw
   instance. Structured metadata is still retained in-process and can be
   added to a future richer connector if needed.

2. **Spec §14: "active playback interruption is optional in v1".** I
   chose to **not** interrupt on mute toggle in v1 (turn-in-flight
   continues, next turn is blocked). Documented in
   `state-machine.md` Mute handling rule.

3. **Spec §6.2 frame size "approximately 20 ms".** I allow any
   multiple of 20 ms up to `max_frame_ms` (200 ms default) on the
   wire; the wake detector and silence detector internally re-window
   to whatever they need. Avoids forcing the satellite to ship at
   exactly 20 ms cadence.

4. **Spec §15.6 lists `select.output_device` whose options must be
   discovered.** Cast discovery is asynchronous and races with HA
   coordinator startup. Mitigation: HA `select.output_device` shows
   the configured value plus discovered devices; coordinator polls
   `/state.discovered_devices` every 30 s and updates the option set.

5. **Spec §22.4 requires E2E covering Chromecast playback.** Real
   Chromecast in CI is impractical; I'll mock the cast layer at the
   `Player` interface boundary in tests, and provide a manual smoke
   procedure in the runbook for live verification.

6. **Spec §11.4 "audio in a format suitable for playback routing to
   Chromecast / Nest".** I picked MP3 specifically, which is stricter
   than the spec; documented in `contracts/tts-backend.md`. Removing
   this restriction in v2 means giving the cast adapter a list of
   acceptable mimes.

7. **Current migration path uses an ESPHome compatibility bridge that is
   intentionally not the final architecture.** The bridge exists to let
   Otto Voice coexist with the current Home Assistant Voice PE device,
   but it still preserves the intended long-term direction: wake
   detection on the server, prebuffer on the server, and Home Assistant
   as control plane rather than the audio-processing brain.

If any of these (1)–(7) is wrong for your setup, say so before
implementation begins; otherwise these become the contract.

### D. Items deferred to runbook / open questions

- Exact wake-word training procedure (uses upstream openWakeWord
  notebook; documented in `models/wakeword/README.md`).
- HA → server migration when both sides update simultaneously
  (deferred to v2 with a config-version field).
