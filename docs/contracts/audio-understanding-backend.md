# Contract: Audio-understanding backend

Spec reference: §3.1, §9.

## Interface (Python)

```python
class AudioClip(BaseModel):
    pcm16: bytes             # raw PCM16-LE mono 16k
    sample_rate_hz: int = 16000
    channels: int = 1
    captured_at: datetime
    duration_ms: int
    satellite_id: str
    room_id: str

class AudioUnderstanding(BaseModel):
    speaker: str = "unknown"
    heard: str = ""
    tone: str = ""
    background: Background           # type + detail
    actions: list[str] = []
    scene: str = ""
    is_intelligible_speech: bool
    is_directed_at_assistant: bool

class AudioUnderstandingBackend(Protocol):
    name: str  # e.g. "gemini"

    async def understand(
        self,
        clip: AudioClip,
        *,
        budget_ms: int = 8000,
    ) -> AudioUnderstanding: ...
```

## Required output fields (spec §9.2/§9.3)

| Field | Notes |
|-------|-------|
| `speaker` | guessed identity or `"unknown"`. |
| `heard` | verbatim transcript. Empty string if non-speech. |
| `tone` | brief (≤ 30 chars). |
| `background.type` | broad category (e.g. `quiet`, `tv`, `kitchen`). |
| `background.detail` | short descriptive detail. |
| `actions` | list of detected non-verbal actions; `[]` if none. |
| `scene` | one-sentence acoustic situation. |
| `is_intelligible_speech` | `false` only for clear non-speech / unusable speech. |
| `is_directed_at_assistant` | `true` when the foreground speaker addresses the assistant. Since the clip follows a wake-phrase trigger, the prompt biases toward `true`: the assistant's name / wake phrase ("Otto", "OK Otto", …) anywhere in the transcript — even amid casual small talk — counts as directed; it is `false` only for clear background media / cross-talk with no wake phrase. |

## Decision rule (spec §9.4)

The orchestrator drops the turn when either of:
- `is_intelligible_speech == false`
- `is_directed_at_assistant == false`

## Gemini implementation notes

- Use `google-genai` SDK.
- Wrap captured PCM16 in a WAV envelope via `core.wav.pcm16_to_wav`
  and submit as a single inline `audio/wav` part. Inline keeps the
  request synchronous and avoids the Files API for clips that fit the
  10 s `max_utterance_seconds` budget; switching to the Files API is
  the lever for future longer clips.
- Model selection is a config knob (`audio_understanding.gemini.model`),
  default `gemini-2.5-pro`.
- The prompt is operator-editable at runtime
  (`audio_understanding.gemini.prompt`, a textarea in the Control Web
  Console). Its default is `core.config.DEFAULT_GEMINI_AU_PROMPT` (the
  single source shared with the editor); a blank value falls back to that
  default. The prompt must keep emitting the exact JSON schema above, since
  the orchestrator parses `is_intelligible_speech` / `is_directed_at_assistant`.
- The per-call budget is a config knob
  (`audio_understanding.gemini.timeout_ms`, default `20000`, range
  `[1000, 120000]`). The generous default absorbs Gemini latency on
  long clips in the live Voice PE setup; the interface-level
  `budget_ms=8000` is only the Protocol default for callers that pass
  an explicit budget.
- Prompt template enforces the JSON schema above; the SDK is asked
  for `response_mime_type="application/json"` with low temperature.
  The adapter strips a leading markdown code fence if Gemini returns
  one, then validates with Pydantic. Parse failure raises
  `BackendParseError`; there is no automatic retry in v1 (the
  orchestrator routes through `ERROR → IDLE` and the next turn is a
  fresh attempt).

## Error handling

- Timeout (`budget_ms`) → raise `BackendTimeout`.
- HTTP/transport error → raise `BackendError(code, detail)`.
- Schema parse failure after retry → raise `BackendParseError`.

All raised as exceptions; orchestrator catches and goes to `ERROR`.

## Testability

- Unit tests use a `FakeAudioUnderstandingBackend` that returns a
  scripted `AudioUnderstanding` per fixture name.
- Contract tests exercise the JSON parser against fixture responses.
