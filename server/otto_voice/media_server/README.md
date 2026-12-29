# `otto_voice.media_server` — output pipeline

## Purpose

Owns everything between "the orchestrator has a reply text" and
"the user hears it on the cast device". Three concerns:

1. **Text-to-speech synthesis** via a configurable backend
   (ElevenLabs, Gemini native TTS, local Piper) — all return MP3.
2. **One-shot HTTP hosting** of the synthesized clip so the cast
   device can pull it from a LAN URL.
3. **Cast playback** via `pychromecast` — discovery, volume,
   `play_media`, idle-loop wait.

`media_server` does NOT touch the state machine, the audio ingest, or
the wake/capture pipeline. It exposes synthesis + a publish/play pair
that the orchestrator calls.

## Public API

```python
from otto_voice.media_server import (
    MediaServer, MediaConfig,         # one-shot MP3 HTTP host
    Player,                           # Protocol
    ChromecastPlayer,                 # production: pychromecast
    FakePlayer,                       # tests
    PlaybackResult,
)

from otto_voice.media_server.backends.tts import (
    TtsBackend,                       # Protocol
    TtsRequest, TtsResult,
    TtsError, TtsTimeout,
)
from otto_voice.media_server.backends.tts.elevenlabs import ElevenLabsTtsBackend
from otto_voice.media_server.backends.tts.gemini import GeminiTtsBackend
from otto_voice.media_server.backends.tts.piper import PiperTtsBackend
```

## Contracts implemented

| Module               | Spec / contract                                                    |
|----------------------|--------------------------------------------------------------------|
| `server.py`          | Internal media-hosting contract (one-shot MP3 URL per `publish()`) |
| `playback.py`        | spec §12 (output device, controls, observability) — `Player` Protocol so future tablet/Sonos/etc. drop in |
| `backends/tts/*`     | spec §3.2, §11 — `docs/contracts/tts-backend.md`                   |

## Internal modules

| File                              | What it does |
|-----------------------------------|--------------|
| `server.py`                       | `MediaServer` runs an `aiohttp` HTTP listener on port 8767. `publish(audio_bytes)` returns a `http://{lan_ip}:8767/media/{uuid}.mp3` URL. A background gc loop evicts clips after `ttl_seconds`. `_detect_lan_address` UDP-trick for picking the host's outbound IP (so the cast device gets a LAN-routable URL even with `0.0.0.0` bind). |
| `playback.py`                     | `Player` Protocol. `ChromecastPlayer` wraps the sync `pychromecast` API (discovery + `play_media` + idle-loop) inside `asyncio.to_thread`. `FakePlayer` records calls for tests. |
| `backends/tts/base.py`            | `TtsBackend` Protocol + Pydantic `TtsRequest` / `TtsResult` (always MP3) + `TtsError` / `TtsTimeout`. |
| `backends/tts/elevenlabs.py`      | `ElevenLabsTtsBackend` — uses `elevenlabs` SDK, output `mp3_44100_128`, concatenates byte chunks. |
| `backends/tts/gemini.py`          | `GeminiTtsBackend` — calls Gemini native TTS, gets raw 24kHz PCM16, wraps as WAV via `core.wav.pcm16_to_wav`, transcodes to MP3 via `ffmpeg` subprocess (the helper `_wav_to_mp3` is shared with Piper). |
| `backends/tts/piper.py`           | `PiperTtsBackend` — runs the local `piper` CLI as a subprocess, wraps output as 22050Hz WAV, transcodes via `ffmpeg`. |

## How it interplays with the rest

```
   orchestration.Orchestrator
        |
        | reply_text
        v
   media_server.backends.tts.*  ----- MP3 bytes ----+
                                                    v
                            +---- media_server.MediaServer.publish(mp3) -----+
                            |                                                |
                            v                                                v
                        url string                                     in-memory cache
                            |                                                ^
                            | url + content-type + volume                    |
                            v                                                |
                   media_server.Player.play(...)                             |
                            |                                                |
                       pychromecast                                          |
                            |                                                |
                            v                                                |
                  Chromecast / Google Nest                                   |
                            |                                                |
                            +-----------------HTTP GET /media/{uuid}.mp3 ----+
```

- **In** from `core`: `pcm16_to_wav` (used by Gemini TTS + Piper to
  wrap raw PCM before `ffmpeg`).
- **In** from `orchestration`: TTS request text, the chosen output
  device name, the chosen profile's volume.
- **Out**: returns MP3 bytes / a media URL / a `PlaybackResult` to the
  orchestrator. The cast device pulls the MP3 itself via HTTP.

## Notes on extensibility

- New TTS backends: write one module that implements `TtsBackend`,
  add a config branch in `core.config.TtsConfig`, register in the
  `_build_tts_backend` factory in `main.py`. Nothing in
  `orchestration` changes.
- Replacing `pychromecast` (Sonos, AirPlay, wired speaker) means
  writing one new module that implements `Player`. The orchestrator
  is unaware of the underlying transport.
- Output audio format is MP3 in v1 (broadest Chromecast support). To
  add OPUS / FLAC, extend `TtsResult.mime` and have the cast adapter
  branch on it.

## Requirements

These requirements specify the synthesis-and-playback pipeline so a
re-implementation produces an MP3 from a reply text and plays it on a
LAN cast device with the same observable behaviour. "Shall" is
normative; "may" is permissive. Companion docs:
`docs/architecture.md §2 #11–#13`,
`docs/contracts/tts-backend.md`.

### Layering

- **MS-R1** `media_server` shall depend only on `core` (specifically
  `core.wav.pcm16_to_wav` for WAV envelopes around raw PCM
  produced by some TTS adapters). It shall not import from
  `capture` or `orchestration`.
- **MS-R2** Optional third-party SDKs (`pychromecast`, `elevenlabs`,
  `google-genai`, system `piper` and `ffmpeg` binaries) shall be
  imported lazily so the package is importable, and unit-testable,
  on systems where those libraries are not installed.

### One-shot media HTTP host (`server.py`)

- **MS-R10** `MediaServer.start()` shall bind an `aiohttp` listener
  to `(MediaConfig.host, MediaConfig.port)` (default `0.0.0.0:8767`)
  and route `GET /media/{name}`. `stop()` shall cleanly shut down
  the listener and the GC task.
- **MS-R11** `publish(audio, mime="audio/mpeg", ext="mp3")` shall
  return a URL `http://<advertise>:<port>/media/<uuid>.<ext>`
  pointing to that exact byte string for the next `ttl_seconds`
  (default 60). The UUID shall be opaque to callers.
- **MS-R12** `MediaConfig.advertise_address` shall be used verbatim
  if set; otherwise `_detect_lan_address()` shall return the
  outbound LAN IP via the `connect("192.0.2.1", 80)` UDP-trick (which
  sends no packets), falling back to `127.0.0.1` on any failure. The advertise address
  is what cast devices receive; it must be LAN-routable.
- **MS-R13** A background GC task shall evict every clip whose
  `monotonic` insertion time is older than `ttl_seconds`. The GC
  cadence shall be `ttl_seconds // 2` (minimum 5 s). The TTL must
  cover the longest plausible playback turn; 60 s is the v1 default.
- **MS-R14** `GET /media/{name}` shall return `200` with the stored
  bytes and the stored MIME for known names, and `404` for unknown
  names (including names that have been GC'd). The handler shall not
  leak whether a name was never published vs. expired.
- **MS-R15** This server is a **one-shot LAN clip host**, not a
  general media server. There shall be no listing, no overwrite, no
  range support. Cast devices fetch the URL exactly once.

### Cast playback (`playback.py`)

- **MS-R20** `Player` shall be an async Protocol with
  `list_devices() -> list[str]` and
  `play(friendly_name, url, *, content_type, volume) ->
  PlaybackResult`. `PlaybackResult` shall carry `ok: bool` and a
  best-effort `detail: str`.
- **MS-R21** `ChromecastPlayer` shall run a **single long-lived**
  `CastBrowser` (started lazily on first use, idempotent under a lock)
  that browses mDNS only — it never opens a connection, so it can run
  forever without leaving reconnecting socket-worker threads that hammer
  the cast device. `list_devices()` shall return the friendly names from
  that browser's live `browser.devices` cache (skipping unresolved
  entries), waiting `discover_timeout` once on first start for initial
  responses, then reading the warm cache on subsequent calls. It shall
  NOT use `get_chromecasts` (which connects to every device).
  `close()` shall stop the browser and close the `zeroconf` instance on
  shutdown (errors swallowed).
- **MS-R22** `ChromecastPlayer.play(name, url, content_type, volume)`
  shall execute the blocking `pychromecast` flow on a thread (so
  the asyncio loop is never blocked):
   1. Look the device up by friendly name in the persistent browser
      cache (with one short `discover_timeout` grace retry in case
      discovery has not caught up). No match →
      `PlaybackResult(False, "device <name> not discovered (known: …)")`,
      listing the names that *were* discovered to aid diagnosis. (When
      the browser cannot start at all → `"cast discovery unavailable"`.)
      Then connect **directly** to that cached device via
      `get_chromecast_from_cast_info(info, zconf)` — no fresh per-play
      discovery, so a device slow to answer a one-shot mDNS scan no longer
      causes intermittent "not discovered" misses.
   2. `cast.wait()`, `set_volume(clamp(volume/100, 0.0, 1.0))`,
      `media_controller.play_media(url, content_type)`,
      `block_until_active(timeout=5.0)`.
   3. Block until the clip has actually finished playing, in two
      phases: (a) wait (≤5 s) until `media_controller.status.player_is_playing`
      so a stale `IDLE` from the *previous* clip can't make `play()`
      return before any audio starts; then (b) wait for end-of-stream —
      `media_controller.status.player_is_idle` OR, when the caller passes
      `expected_ms` (the clip's duration), `expected_ms + grace` elapsed,
      whichever comes first — with a hard 60 s ceiling →
      `PlaybackResult(False, "playback timeout")`. The `expected_ms` bound
      matters because some receivers report `IDLE` many seconds late (a
      missed status push), which would otherwise hold the turn open. The
      caller (orchestrator) therefore only completes the turn — and
      re-opens the mic in conversation mode — after the speaker is silent,
      so a separate cast speaker can't echo the reply back into the mic.
      The orchestrator passes `TtsResult.duration_estimate_ms`, which each
      TTS backend now populates (exact from PCM for Piper/Gemini; from the
      MP3 byte length at 128 kbps for ElevenLabs).
   4. On any exception, return `PlaybackResult(False, str(e))`.
   5. **Always** (a `finally`) disconnect the cast, so no reconnecting
      socket-worker thread is left behind. The disconnect shall use
      `pychromecast`'s real API, `cast.disconnect(timeout=<finite>)` —
      which stops the socket client **and** joins its worker thread — NOT
      a `blocking=` keyword (which that version does not accept; the
      resulting `TypeError`, swallowed by the cleanup, would leave the
      connection and a reconnect storm alive). The shared discovery
      browser is **not** stopped here — it persists across plays. Cleanup
      errors are swallowed.
- **MS-R23** `volume` shall be passed in as `0..100`. The adapter
  shall clamp before scaling to `[0.0, 1.0]`. `silent` (volume `0`)
  shall play at `0.0` not skip the call (the orchestrator may rely
  on a real "playback ended" signal).
- **MS-R24** `FakePlayer` shall record every call as a tuple
  `(friendly_name, url, content_type, volume)` and respond `False`
  for unknown devices. It is the testing surface used by the
  orchestrator's unit tests.

### TTS backend contract (`backends/tts/`)

Implements `docs/contracts/tts-backend.md`.

- **MS-R30** `TtsRequest` shall carry `text: str`, `voice_profile:
  str = "default"`, `output_format: Literal["mp3"] = "mp3"`. v1
  pins MP3; broader format support is deferred to v2.
- **MS-R31** `TtsResult` shall carry `audio: bytes`, `mime: str =
  "audio/mpeg"`, `duration_estimate_ms: int | None = None`. The
  `audio` payload shall be a complete, self-contained MP3 byte
  string ready to serve over HTTP.
- **MS-R32** `TtsBackend` shall be an async Protocol with `name:
  str` and `synthesize(req, *, budget_ms=8000) -> TtsResult`.
  Implementations shall raise `TtsTimeout` when exceeding
  `budget_ms` and `TtsError(code, detail)` for everything else.
- **MS-R33** `ElevenLabsTtsBackend` shall request output format
  `mp3_44100_128` from the ElevenLabs SDK, concatenate the streamed
  byte chunks, and return them with `mime="audio/mpeg"`. SDK
  errors shall raise `TtsError("ELEVENLABS_CALL", ...)`; missing
  SDK shall raise `TtsError("MISSING_SDK", ...)`.
- **MS-R34** `GeminiTtsBackend` shall call Gemini native TTS with a
  configurable prebuilt voice (default `"Aoede"`), receive raw 24
  kHz PCM16, wrap it via `core.wav.pcm16_to_wav(audio, 24000, 1)`,
  and transcode to MP3 via the `_wav_to_mp3` ffmpeg helper. Failure
  modes: missing SDK → `TtsError("MISSING_SDK", ...)`; SDK call
  failure → `TtsError("GEMINI_TTS_CALL", ...)`; missing audio in
  response → `TtsError("GEMINI_TTS_PARSE", ...)`; ffmpeg failure →
  `TtsError("FFMPEG", ...)`.
- **MS-R35** `PiperTtsBackend` shall run `piper --model <voice_path>
  --output_raw` as a subprocess piping `req.text` into stdin,
  treat the stdout as 22050 Hz PCM16 mono, wrap it via
  `pcm16_to_wav(audio, 22050, 1)`, then transcode via `_wav_to_mp3`.
  Subprocess failure shall raise `TtsError("PIPER", stderr[:300])`.
- **MS-R36** The `_wav_to_mp3(wav)` helper shall invoke `ffmpeg
  -loglevel error -i pipe:0 -f mp3 -codec:a libmp3lame -b:a 128k
  pipe:1`. Non-zero exit shall raise `TtsError("FFMPEG", stderr[:300])`.
  This helper is shared between Gemini and Piper to keep transcode
  parameters identical.
- **MS-R37** Exactly one TTS backend shall be active at runtime
  (per spec §11.3). Switching backends is HA's responsibility via
  `POST /reload`; `media_server` shall not multiplex TTS calls.

### Inter-component contract

- **MS-R40** The orchestrator shall call (in order) per turn:
   1. `tts.synthesize(TtsRequest(text=reply))` → `TtsResult`.
   2. `media.publish(result.audio, result.mime)` → URL.
   3. `player.play(device, url, content_type=result.mime,
      volume=profile.volume)` → `PlaybackResult`.
  `media_server` shall not maintain any state about which clip is
  currently playing; the orchestrator is the single source of truth
  for turn lifecycle (ORCH-R34).
- **MS-R41** `media_server` shall not directly mutate
  `core.StateMachine`. Playback failure observable to the
  orchestrator is the `PlaybackResult.ok == False` return value;
  the orchestrator translates that into the appropriate state
  transitions (ORCH-R34).
