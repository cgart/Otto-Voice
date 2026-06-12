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

All three are bound on `0.0.0.0` inside the container.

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
5. Drop `ok_nabu.onnx` into `models/wakeword/`. The openWakeWord pip
   package inside the container ships pre-trained models
   (`ok_nabu`, `alexa`, `hey_jarvis`, …) you can copy out — see
   `models/wakeword/README.md` for the exact `docker compose cp`
   command. If you use a phrase other than the default `ok_nabu`,
   update `wakeword.model_path` / `wakeword.phrase_id` in the HA
   integration.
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
  devices cannot reach. `MediaConfig.advertise_address` is the code
  seam for overriding this, but it is **not yet exposed** as a
  runtime-config or env knob in v1 — another reason host networking
  is the supported mode.
- Use `pychromecast.discovery` with explicit IP list rather than
  zeroconf scanning.
- Forward UDP 5353 with `--add-host` and a mDNS reflector. Not
  recommended; switch to host mode if at all possible.

## Logs

- File: `/logs/otto-voice.jsonl` (structured JSON).
- Rotation: 10 × 10 MB (handled by `logging.handlers`).
- Levels: `INFO` default; `DEBUG` only when `OTTO_DEBUG=1` is set in
  `.env` and explicitly DOES NOT include raw audio bytes.

## Backup

The only stateful thing is `/config/runtime.json`. Back it up if you
want restart survival without re-running the HA flow.
