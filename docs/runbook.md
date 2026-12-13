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

## Logs

```
docker compose logs -f otto-voice
tail -f logs/otto-voice.jsonl  # if persistent file logging is enabled
```

Logs never include raw audio bytes. Set `OTTO_DEBUG=1` and
`OTTO_LOG_LEVEL=DEBUG` only for diagnostics; never leave on in
production.

## Restart vs reload

- **Reload** (`POST /reload`): re-applies the persisted config without
  re-creating the asyncio loop. Fast. No audio interruption unless the
  ring-buffer size or wake model changed.
- **Restart** (`POST /control/restart`): drops the orchestrator and
  re-initializes. Active satellites must reconnect.
- **Container restart**: `docker compose restart otto-voice`. Used
  when bumping the image.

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
