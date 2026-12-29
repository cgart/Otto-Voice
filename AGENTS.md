# AGENTS.md

## 1. Privacy: no personal or installation data, ever

**HARD RULE: this public repository must never contain personal or installation data.**
Never commit or push:
- Real names of people, family members, or users; email addresses other than the
  maintainer's in `LICENSE` or the maintainer's Git author identity.
- Phone numbers, postal addresses, or place names identifying an installation.
- Real chat, user, or session IDs (Telegram or any other service).
- Real hostnames, domain names, LAN/public IP addresses, or MAC addresses.
- Usernames, home directories, or absolute paths belonging to a specific machine.
- Room or device names from a real home.
- API keys, tokens, passwords, encryption keys, or certificates.
- Log excerpts, recordings, transcripts, or config dumps from a real installation.

Apply this to code, comments, tests, fixtures, docs, help text, translations,
commit messages, branch names, PR titles/descriptions, and issue text. Do not
copy suspected sensitive material into a report; identify its location only.

Use neutral placeholders: people `Alex` and `Sam`; RFC 5737 IPs `192.0.2.x`,
`198.51.100.x`, and `203.0.113.x`; hostnames `voice-satellite.local`,
`homeassistant.local`, `example.lan`, and `example.com`; Telegram IDs
`123456789` and `-1001234567890`; secrets `***` or obviously fake values.
Loopback `127.0.0.1` and bind address `0.0.0.0` are also allowed.

Keep installation-specific deploy directories, real `.env` files, certificates,
and a real installation's `runtime.json` outside this repository.

Before every commit, stage explicit paths and run this copy-pasteable check;
fix every finding and stage the fixes before repeating it:

```sh
git diff --cached --check && ./scripts/check-pii.sh
```

The script scans staged additions for non-allowlisted IPv4 addresses, email
addresses, chat-like digit runs, machine-specific home paths, and common secret
patterns. It exits non-zero and prints only locations/categories, never matched
values. Allowlisted are the placeholders above, `LICENSE`, and the configured
maintainer Git email. To scan every tracked text file instead, run:

```sh
./scripts/check-pii.sh --all
```

## 2. Repository layout

- `server/` — Python 3.11 project, runtime package, and tests.
- `server/otto_voice/core/` — Pydantic config/persistence, state, ingest, control API, events, profiles.
- `server/otto_voice/capture/` — ring buffer, wake word, silence, capture, loudness.
- `server/otto_voice/orchestration/` — turn orchestration, ESPHome bridge, AU/gateway/home backends.
- `server/otto_voice/media_server/` — TTS backends, one-shot media HTTP, Chromecast playback.
- `server/otto_voice/webadmin/` — operator console, logs, parameter metadata, TLS, test turns.
- `server/tests/` — pytest fixtures, Home Assistant stubs, and unit/contract-style tests.
- `custom_components/otto_voice/` — HA config/options flows, API client, entities, payloads, translations.
- `docs/` — architecture, state machine, deployment, runbook, extensibility, traceability.
- `docs/contracts/` — normative wire, backend, control-plane, and HA integration contracts.
- `scripts/` — maintainer release automation and the pre-commit privacy check.
- `docker/` — Python 3.11 image and healthcheck; Compose file is at the root.
- `models/wakeword/` — versioned openWakeWord ONNX model and model notes.
- `hacs.json` — minimal HACS metadata; `.env.example` contains placeholders only.

## 3. Development setup and checks

Use Python 3.11 (`requires-python = ">=3.11,<3.12"`) and `uv` from `server/`:

```sh
cd server
uv sync --python 3.11 --extra dev
uv run --python 3.11 --extra dev pytest -p no:cacheprovider --no-cov tests/unit
```

**The full unit suite above must pass before every commit. Add tests for every
new behaviour and regression tests for every bug fix.**

`pyproject.toml` also enables branch coverage with a 100% gate. That gate
currently fails on `origin/main` at about 96.85%; this is pre-existing, so the
required pre-commit command is the `--no-cov` run above. The target for new code
is full coverage of every new/changed line; do not weaken the coverage config.

Ruff and strict mypy are configured. When touching Python, run the applicable
configured checks as well, and keep new/changed lines clean:

```sh
uv run --python 3.11 --extra dev ruff check otto_voice tests
uv run --python 3.11 --extra dev mypy otto_voice
```

Both tools already report findings on `origin/main`; they are not clean gates.
Do not broaden a focused change to repair unrelated existing findings.

## 4. How to write code against this repo

- Use Python 3.11 and asyncio throughout. Keep ingest/frame handling cheap;
  run each turn in its own task and coordinate with queues/events.
- Never block the event loop. Offload synchronous SDK/Chromecast work with
  `asyncio.to_thread` and use asyncio subprocess APIs for external programs.
- Put runtime settings in nested Pydantic models in `core/config.py`, with
  defaults/`default_factory` and `Field` bounds. Wire implementations in
  `main.py`; keep package dependencies in the direction shown in architecture.
- Preserve `runtime.json` compatibility: new fields need defaults, and changed
  field semantics need a migration in `ConfigStore.load()` plus an old-payload
  test. Partial reloads use `deep_merge`; persistence stays atomic and mode 0600.
- Add AU backends under `orchestration/backends/audio_understanding/`, gateway
  providers under `orchestration/backends/gateway/`, and TTS backends under
  `media_server/backends/tts/`, implementing their existing async Protocols.
  Preserve the `Player`, `ProfileSelector`, and `TurnSignalSink` seams described
  in `docs/extensibility.md` and the package READMEs.
- Use stdlib `logging.getLogger(__name__)` with lazy `%s` arguments. Never log
  raw audio, credentials, session keys, or config values; accepted changes log
  dotted paths only through `changed_paths`/`payload_leaf_paths`.
- Keep control-API redaction through `SECRET_LEAF_NAMES`/`redacted_config` and
  web-console redaction through `SECRET_FIELD_NAMES`/`redact` plus `PARAM_META`.
  Update each affected surface deliberately and test that secrets never leak.
- Update every affected contract in `docs/contracts/`, normative requirement IDs
  in the package READMEs, architecture/state docs, and
  `docs/spec-traceability.md`. Regenerate the architecture PNG when its source
  diagram changes. Keep tests linked to the relevant requirement IDs.

## 5. Home Assistant integration rules

- Keep `strings.json`, `translations/en.json`, and `translations/de.json` in
  sync. Every field, menu, and error key used by `config_flow.py` must exist in
  all three, including corresponding `data_description` entries where used.
- Never hand-edit the manifest `version`; `scripts/release.sh` owns release
  bumps. Keep `custom_components/otto_voice/manifest.json` and
  `server/pyproject.toml` at the same version. Keep `hacs.json` minimal.
- Send full `POST /bootstrap` only to an unconfigured server (including the
  documented `GET /config` 404 case), never to replace a configured server.
- On a configured server, startup sends only non-empty HA-owned credentials by
  partial `POST /reload`, or skips the request. Empty secret fields stay omitted.
- Options requests contain only the section the user edits. Connection saves
  contain only connection/HA-owned fields; all other sections read live config
  and submit only their own partial payload. Never push a stale full config.

## 6. Git and PR workflow

- Use conventional commits (for example, `fix(core): ...` or `docs: ...`).
  Keep one focused change per PR and squash locally to one focused commit.
- Stage explicit paths, not `git add .`. Never commit `server/uv.lock`, `dist/`,
  `build/`, other build artefacts/caches, `.env`, or any `runtime.json`.
- Before committing, require both the full `--no-cov` unit suite and
  `./scripts/check-pii.sh` on the final staged diff to pass.
- Do not push, tag, or release unless the maintainer explicitly asks. Releases
  are performed only by the maintainer through `scripts/release.sh`.
