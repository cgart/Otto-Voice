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
