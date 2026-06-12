# Contract: Audio transport (satellite → server)

Spec reference: §6.

## Endpoint

- URL: `ws://<voice-server-host>:8765/v1/audio?satellite_id=<id>`
- Subprotocol: none.
- Auth (v1): none. LAN-trust assumption per clarifications.
  An `Authorization: Bearer <token>` header MAY be sent and is ignored
  unless the server is configured to enforce it (future).

## Connection lifecycle

1. Satellite opens WebSocket.
2. Satellite sends one **text** frame containing JSON `hello`:
   ```json
   {
     "type": "hello",
     "satellite_id": "voice-pe-livingroom",
     "format": {
       "encoding": "pcm16",
       "sample_rate_hz": 16000,
       "channels": 1,
       "frame_ms": 20
     },
     "firmware": "voice-pe-modified-1.2.3"
   }
   ```
3. Server replies with one **text** frame:
   ```json
   { "type": "hello_ack", "server_version": "0.1.0", "accepted": true }
   ```
   On rejection (bad format, duplicate satellite_id, server
   `UNCONFIGURED` and not yet allowed):
   ```json
   { "type": "hello_ack", "accepted": false, "reason": "..." }
   ```
   followed by WebSocket close.
4. Satellite then sends **binary** frames continuously. Each binary
   frame contains a contiguous chunk of PCM16-LE mono 16 kHz samples
   with no header, no timestamp. A frame typically holds 20 ms (640
   bytes) but ANY whole-multiple of 20 ms is acceptable up to a server
   max (`max_frame_ms`, default 200 ms = 6400 bytes).
5. Server may push back **text** status frames at any time:
   ```json
   { "type": "status", "state": "CAPTURING" }
   { "type": "wake", "timestamp": "...", "phrase": "ok_nabu", "confidence": 0.91 }
   { "type": "error", "code": "FRAME_TOO_LARGE", "detail": "..." }
   ```
   Status frames are advisory; satellite need not act on them.
6. Either side may close. The server treats a close as "satellite
   disconnected"; if mid-capture, the in-flight turn is aborted.

## Framing rules (server-side)

- Text frames after `hello` are silently ignored (CORE-R56; status
  frames are server→client only).
- Reject binary frames before `hello_ack`.
- A frame whose byte-length is not a multiple of 2 is rejected with
  error `FRAME_NOT_PCM16`.
- A frame whose byte-length corresponds to > `max_frame_ms` is rejected.
- Backpressure: frame handling is synchronous and cheap (ring-buffer
  append + wake-engine feed); turn processing (AU / gateway / TTS /
  playback) runs on a dedicated task and never blocks the frame path
  (ORCH-R37). There is no server-side frame queue in v1 — sustained
  overload falls back to TCP backpressure on the WebSocket, and idle
  audio loss in that case is acceptable.

## Heartbeat

- Server sends WS PING every 10 s. Satellite must reply PONG within 5 s
  or the connection is closed; `/state.satellite_connected` goes
  `false` and HA's `binary_sensor.otto_voice_connected` turns off.

## Multi-satellite (v2 forward-compat)

Even in v1 every connection is keyed by `satellite_id`. The orchestrator
indexes ring buffers, wake detectors, and capture sessions by that key.
v1 enforces "at most one connection accepted at a time" by closing any
secondary connection with `reason: "single_satellite_v1"`. Removing
this single guard is the only code change required to enable v2
multi-source ingest.
