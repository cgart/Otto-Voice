# Otto Voice — runbook

## First-time bring-up

1. `git clone <repo> && cd otto-voice`
2. `cp .env.example .env`
3. `mkdir -p config logs models/wakeword`
4. `docker compose up -d --build`
5. After first start, copy a wake-word model into `models/wakeword/`
   (see `models/wakeword/README.md`).
6. Install the HA custom component (copy `custom_components/otto_voice/`
   into `<ha_config>/custom_components/`, restart HA).
7. *Settings → Devices & Services → Add Integration → Otto Voice*.
8. After the flow completes, press the *Test announcement* button in
   HA. You should hear a short message on the configured cast device.

### Testing with an existing Home Assistant Voice PE

If you already have a Voice PE working with the legacy local
`voice-server.py`, you can migrate incrementally:

1. Stop the legacy `voice-server.py` so it releases the ESPHome voice-assistant subscription.
2. Start Otto Voice with these env vars set:
   - `OTTO_ESPHOME_HOST`
   - `OTTO_ESPHOME_PORT` (usually `6053`)
   - `OTTO_ESPHOME_MDNS_TIMEOUT_S` (default `3`; `.local` names use mDNS only before normal-DNS fallback)
   - `OTTO_ESPHOME_UDP_PORT` (default `0` = random ephemeral; set a fixed port such as `6055`, outside the OS ephemeral range, when the device sits behind a firewall rule)
   - `OTTO_ESPHOME_PASSWORD` (if any)
   - `OTTO_ESPHOME_NOISE_PSK`
   - `OTTO_ESPHOME_SATELLITE_ID`
3. Otto Voice will discover the Voice PE's ambient-recording switch (or
   fall back to the voice-assistant button) and keep the device in
   ambient-streaming mode.
4. Otto Voice ignores device-side wake-triggered starts and performs wake
   detection on the server instead.
5. The Voice PE streams audio into Otto Voice through the bridge, while
   Otto Voice performs AU, agent routing, TTS, cast playback, and LED
   phase control.

## Verifying state

```
curl -s http://localhost:8766/healthz
curl -s http://localhost:8766/state | jq .
```

`state` should be one of `IDLE`, `WAKE_HIT`, `CAPTURING`, `PROCESSING`,
`RESPONDING`, `COOLDOWN`, `ERROR`. If it stays `UNCONFIGURED`, the HA
push didn't land — re-run the integration setup.

## Common issues

| Symptom | Likely cause | Fix |
|---------|--------------|-----|
| HA says "Cannot connect" | wrong base URL / firewall | confirm `curl http://<server>:8766/healthz` works from HA |
| `state.degraded == true` | a backend is missing its API key | re-run the integration's *Reconfigure* and add the missing key |
| Cast device not in dropdown | mDNS not propagating | switch to host networking (default; see `docs/deployment.md §Networking`); discovery rescans every 30 s |
| TTS URL unreachable from cast device | wrong advertise address (bridge networking) | set `OTTO_ADVERTISE_ADDRESS=<host LAN IP>` in `.env` |
| Wake never triggers | wrong model file or threshold too high | check log line `wakeword loaded`, lower `confidence_threshold` |
| Voice PE LEDs stay stuck in processing/TTS | bridge and device lifecycle got out of sync | check for `idle_reset`, `turn_finished`, or `stop_abort_True` in the log; Otto Voice should emit `RUN_END` and then re-arm ambient streaming |
| TTS plays nothing | ffmpeg missing (Gemini/Piper) | `docker compose exec otto-voice ffmpeg -version` |
| Long silence after speaker stops | EMA smoothing dampens silence | increase `silence.silence_ratio` or decrease `silence_duration_ms` |
| Receiver rebooted (e.g. firmware update) — nothing plays, no error before restart | Stale Chromecast connection; play_media succeeds at the protocol level but the receiver never reaches PLAYING | Otto now detects the failure (WARNING log line `Cast playback failed on '<device>'`) and retries with a fresh connection once. Look for `Cast playback retry for '<device>'` (INFO) in the logs. If the retry also fails, the turn is aborted with `playback_failed:<reason>` and the voice event shows phase `fail`. A fresh process is no longer required. |

## Logs

```
docker compose logs -f otto-voice
tail -f logs/otto-voice.jsonl  # if persistent file logging is enabled
```

Logs never include raw audio bytes. Set `OTTO_DEBUG=1` and
`OTTO_LOG_LEVEL=DEBUG` only for diagnostics; never leave on in
production.

## Optional home routing

Otto can route pure home-control voice turns (lights, climate, locks, doors,
appliances, sensors, scenes) to a dedicated OpenAI-compatible "home agent"
endpoint, leaving everything else on the normal main gateway path.

Enable it in the Control Web Console or by setting `home_routing.enabled:
true` in `config/runtime.json`, then provide the credentials via the
environment:

```bash
OTTO_HOME_AGENT_KEY=your-key-here
```

The `home_routing.base_url` setting in `runtime.json` points at the agent root;
the connector calls `{base_url}/v1/chat/completions` and
`{base_url}/api/sessions`. For example:

```json
{
  "home_routing": {
    "enabled": true,
    "base_url": "https://home-agent.example.lan/profile-name",
    "model": "hermes-agent",
    "timeout_ms": 15000,
    "session_prefix": "voice-home-",
    "session_idle_s": 7000,
    "history_turns": 4,
    "followup_window_s": 600
  }
}
```

If `home_routing.enabled` is true but `base_url` or `OTTO_HOME_AGENT_KEY` is
missing, Otto logs a single warning and behaves as if home routing were off.

### Prompt assembly and preview

The AU prompt sent to Gemini is `audio_understanding.gemini.prompt` with the
literal `{history}` token replaced by the recent voice-turn list. If the
prompt does not contain `{history}`, it is sent unchanged. JSON braces
elsewhere are left untouched.

`home_routing.enabled` only controls whether the `route` field returned by
Gemini is used; the `{history}` placeholder is always filled so the operator
prompt can also drive follow-up routing context even when home routing is off.

Open `GET /api/effective_prompt_preview` in the Control Web Console (or query
it directly) to see the exact assembled prompt that Gemini would receive right
now. The response is:

```json
{"effective_prompt": "..."}
```

The assembled prompt is logged at `DEBUG` level only.

### What the log line means

Every turn emits a line like:

```
route decision: au=home final=home reason=home au_ms=1234.0 home_ms=456.0 main_ms=0.0
```

Fields:

* `au` — route returned by audio understanding (`home` or `main`).
* `final` — route actually used after fallback (`home` or `main`).
* `reason` — `home` when the home-agent path produced a non-pass reply; `pass`
  when the home agent returned the pass token; `error`/`timeout` when the home
  call failed and Otto fell back to the main gateway; `disabled` when home
  routing is off.
* `au_ms`, `home_ms`, `main_ms` — elapsed milliseconds in each leg.

The bearer key is never logged.

## Restart vs reload

- **Reload** (`POST /reload`): re-applies the persisted config without
  re-creating the asyncio loop. Fast. No audio interruption unless the
  ring-buffer size or wake model changed.
- **Restart** (`POST /control/restart`): drops the orchestrator and
  re-initializes. Active satellites must reconnect.
- **Container restart**: `docker compose restart otto-voice`. Used
  when bumping the image.

## Releasing

Releases are cut with `scripts/release.sh`. The script is fully generic: all
site-specific values come from command-line flags or environment variables.

The basic form builds a wheel locally (into `./dist/`) without publishing:

```bash
scripts/release.sh X.Y.Z
```

The release version must be plain semver (`X.Y.Z`) with no leading `v`.

### Flags and environment variables

| Flag | Environment variable | Default |
|------|------------------------|---------|
| `--publish-dir DIR` | `RELEASE_PUBLISH_DIR` | *(none)* |
| `--base-url URL` | `RELEASE_BASE_URL` | *(none)* |
| `--remote NAME` | `RELEASE_REMOTE` | `origin` |
| `--branch NAME` | `RELEASE_BRANCH` | `main` |
| *(n/a)* | `RELEASE_PYTHON` | `3.11` |
| `--no-tests` | *(n/a)* | *(run tests)* |
| `--no-push` | *(n/a)* | *(push tag)* |
| `--dry-run` | *(n/a)* | *(execute for real)* |

Flags override environment variables.

### Preconditions

The script aborts with a clear error if any of these are not met:

- you are on the release branch;
- the tracked working tree is clean (untracked files are ignored);
- `git fetch <remote>` succeeds and `HEAD == <remote>/<branch>`;
- the tag `vX.Y.Z` does not exist locally or on the remote;
- if publishing to `--publish-dir`, the target wheel does not already exist.

Published versions are immutable and are never overwritten.

### What the script does

1. Runs unit tests (`cd server && uv run --python $RELEASE_PYTHON pytest -q -p no:cacheprovider --no-cov tests/unit`) unless `--no-tests` is given.
2. Exports the tracked `server/` tree and integration `manifest.json` from the
   exact `HEAD` commit with `git archive`, sets both versions to the release
   version, and builds a wheel with `uv build --wheel` (falling back to
   `python -m build --wheel` if `uv` is not on `PATH`).
3. Applies the same server and integration version bumps, creating a
   `chore: release vX.Y.Z` commit if either file changed, and creates an
   annotated tag `vX.Y.Z` on the resulting `HEAD`. It publishes the wheel if
   requested and, unless `--no-push` is given, pushes the release branch and
   tag to the remote.
4. If `--publish-dir` is set, copies the wheel into `<publish-dir>/otto-voice/`:
   files are written via a temporary file and an atomic `mv`, with files set
   to `644` and the directory to `755`;
   `SHA256SUMS` is regenerated for all wheels present; and
   `LATEST` is written with the current wheel filename.

The resulting directory is a plain static file tree that works with any web
server or `pip --find-links`.

If publishing fails after the local tag has been created, the script deletes
the local tag and aborts. If the release push fails after the package has been
published, the script exits non-zero and prints the exact `git push` commands
that must be run manually to publish the release branch and tag.

Use `--dry-run` to run the preconditions, the versioned build, and print what
would be tagged and published, without changing tracked files, creating a
commit or tag, writing to the publish directory, or pushing.

### Serving the publish directory

Point any static web server at the publish directory. For example:

```bash
cd <publish-dir>
python -m http.server 8000
```

Clients can then install or fetch from it:

```bash
pip install otto-voice==0.1.0 \
  --find-links https://packages.example.lan/otto-voice \
  --no-index
```

## Backups

The only stateful artifact is `config/runtime.json`. Back it up if you
want restart survival without re-running the HA integration flow.

## End-to-end smoke (manual)

1. Speak "Okay Nabu, what time is it?" near the satellite mic.
2. Watch HA `binary_sensor.otto_voice_listening` turn off, then
   `…speaking` turn on.
3. Hear the synthesized reply on the configured cast device.
4. `sensor.otto_voice_last_transcript` updates.
5. For bridge mode, also test a sentence not directed at Otto and verify
   the Voice PE LEDs go dark again after Otto returns to `IDLE`.
