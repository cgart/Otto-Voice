# Contract: TTS backend

Spec reference: §3.2, §11.

## Interface

```python
class TtsRequest(BaseModel):
    text: str
    voice_profile: str = "default"   # backend-specific name
    output_format: Literal["mp3"] = "mp3"

class TtsResult(BaseModel):
    audio: bytes        # MP3
    mime: str = "audio/mpeg"
    duration_estimate_ms: int | None = None

class TtsBackend(Protocol):
    name: str

    async def synthesize(
        self,
        req: TtsRequest,
        *,
        budget_ms: int = 8000,
    ) -> TtsResult: ...
```

## v1 backends

| Backend       | Notes |
|---------------|-------|
| `elevenlabs`  | HTTP API, voice_id from config, output `mp3_44100_128`. |
| `gemini`      | Native TTS via `google-genai`. |
| `piper`       | Local; runs `piper` subprocess; converts WAV→MP3 via ffmpeg. |

Exactly one backend is active at a time (spec §11.3); switching is
through HA `select.speech_synthesis_backend`, which calls
`POST /reload`.

## Output format

- MP3 only in v1 (broadest Chromecast compatibility, smallest bytes).
- Backends that produce WAV/PCM internally MUST transcode to MP3 before
  returning.

## Errors

- `TtsTimeout`, `TtsAuthError`, `TtsError(code, detail)`.

## Testability

- `FakeTtsBackend` returns a fixed 1-frame MP3 from
  `tests/fixtures/tts/silent_1s.mp3`.
