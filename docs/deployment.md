# Otto Voice Server — Deployment

Spec reference: §20.

## Topology

- One VM (or any Linux host) running Docker.
- One Home Assistant instance reachable on the same LAN.
- One Chromecast / Google Nest device reachable on the same LAN.
- One satellite microphone (modified Voice Assistant PE) reachable on
  the same LAN.

## Required volumes

| Volume on host | Mount point in container | Purpose |
|----------------|--------------------------|---------|
| `./config`     | `/config`                | persisted runtime config + secrets (mode 0600) |
| `./logs`       | `/logs`                  | rotated log files |
| `./models`     | `/models` (read-only)    | wake-word ONNX models, etc. |

## Networking

`network_mode: host` is the supported mode for v1 because:
- Chromecast discovery requires multicast (`224.0.0.251`) which Docker
  bridge networking does not propagate without extra effort.
- Cast devices need to reach the media server on a LAN-routable address.
- It avoids one round of NAT for low-latency audio.

If host networking is unavailable (e.g. on macOS), see "Bridge mode
notes" below.

## Ports (host)

| Port | Service              | Direction                         |
|------|----------------------|-----------------------------------|
| 8765 | Audio ingest WS      | satellite → server                |
| 8766 | Local control API    | HA → server                       |
| 8767 | Media server         | cast device → server              |
| 8768 | Control Web Console  | operator browser → server         |

All four are bound on `0.0.0.0` inside the container. The Control Web
Console (8768) exposes per-subsystem logs and live parameter switching;
like the control API it assumes LAN trust — do not expose it to an
untrusted network.

### Console HTTPS (for the microphone injection)

The console can stream your browser microphone into the pipeline (the
"Speak (use mic)" button on the Test message tab). Browsers only allow
microphone access on a **secure context** — `https://` or
`http://localhost`. On a plain `http://<LAN-IP>:8768` origin the mic is
blocked. To use it on the LAN, set `OTTO_WEBADMIN_TLS=1`: the console is
then served over HTTPS with a self-signed certificate (auto-generated as
`webadmin-cert.pem` / `webadmin-key.pem` under the `/config` volume, so
it is stable across restarts). Your browser will show a one-time
"untrusted certificate" warning — accept it, after which the origin is
secure and the mic works. To use a CA-issued certificate instead, drop
your own `webadmin-cert.pem` / `webadmin-key.pem` into `/config`. Without
TLS you can still use the mic by browsing to `http://localhost:8768`
(e.g. via an SSH tunnel to the host).

## Healthcheck

`docker/healthcheck.sh` runs `curl -fsS http://localhost:8766/healthz`.
Healthcheck:
- interval 15 s
- timeout 5 s
- retries 3
- start_period 30 s

## Bootstrap procedure

1. `git clone <repo>`
2. `cp .env.example .env` and adjust ports if defaults clash.
3. `mkdir -p config logs models/wakeword`
4. `docker compose up -d` (the server starts `UNCONFIGURED`; the
   wake-word model can be added before or after first start).
5. Wake-word model: the repo ships a custom **"ok otto"** openWakeWord
   model at `models/wakeword/ok_otto.onnx`, which is the default
   (`wakeword.model_path` / `wakeword.phrase_id`), so no copy step is
   needed. To use a different phrase, drop another openWakeWord `.onnx`
   (or `.tflite`) into `models/wakeword/` and update
   `wakeword.model_path` / `wakeword.phrase_id`. See
   `models/wakeword/README.md` for training/alternatives. Tune
   `wakeword.confidence_threshold` at deploy time (~0.3 is a good start
   for the shipped model).
6. In Home Assistant: install the `custom_components/otto_voice/`
   integration (copy the directory into `<ha_config>/custom_components/`
   or add the repo to HACS).
7. *Settings → Devices & Services → Add Integration → Otto Voice* and
   complete the config flow. HA will push `/bootstrap` and the server
   transitions to `IDLE`.
8. Press `button.otto_voice_test_announcement` in HA to confirm
   end-to-end.

## Updating

- `git pull` and `docker compose up -d --build`.
- The `/config` and `/models` volumes are preserved across rebuilds.

## Bridge mode notes (non-default)

If you must use bridge networking:
- The media server normally autodetects the host's outbound LAN IP
  (see MS-R12 in `server/otto_voice/media_server/README.md`); under
  bridge networking this detects the *container* IP, which cast
  devices cannot reach. Set `OTTO_ADVERTISE_ADDRESS=<host LAN IP>` in
  `.env` to pin the address cast devices fetch TTS clips from.
- Use `pychromecast.discovery` with explicit IP list rather than
  zeroconf scanning.
- Forward UDP 5353 with `--add-host` and a mDNS reflector. Not
  recommended; switch to host mode if at all possible.

## Logs

- File: `/logs/otto-voice.jsonl` (structured JSON).
- Rotation: 10 × 10 MB (handled by `logging.handlers`).
- **Container stdout** is capped by the compose `logging:` block
  (`json-file`, `max-size: 10m`, `max-file: 5` → ≤ 50 MB). Docker's
  default json-file driver is *unbounded*, so without this a runaway
  logging burst from a dependency can fill the host disk. If you run the
  image outside this compose file, pass
  `--log-opt max-size=10m --log-opt max-file=5` yourself.
- Levels: `INFO` default; `DEBUG` only when `OTTO_DEBUG=1` is set in
  `.env` and explicitly DOES NOT include raw audio bytes.
- Live view: the Control Web Console (`http://<host>:8768`) shows the
  most recent `OTTO_LOG_BUFFER_SIZE` records (default 2000) from every
  subsystem in the browser, filterable by subsystem and level, without
  needing shell access to the `/logs` volume.
- The `gateway` lane logs the **prompt text** sent to the agent and the
  **reply text** received (at `INFO`), so voice turns can be audited
  from the console. Bearer tokens and session keys are never logged, and
  raw audio bytes never pass through logging at all.

## Backup

The only stateful thing is `/config/runtime.json`. Back it up if you
want restart survival without re-running the HA flow.
