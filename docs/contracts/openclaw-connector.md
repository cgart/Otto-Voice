# Contract: OpenClaw connector

Spec reference: §3.3, §10.
Spec §25 explicitly leaves the wire format open. The contract below is
the **assumed** Gateway surface. Swapping in a real one requires
changes only to `connector.py`.

## Interface (Python)

```python
class VoiceEvent(BaseModel):
    text: str                    # the human-readable phrasing for OpenClaw
    metadata: dict[str, Any]     # structured extras

class OpenClawConnector(Protocol):
    async def submit_voice_event(
        self,
        session_key: str,
        voice_event: VoiceEvent,
        *,
        budget_ms: int = 12000,
    ) -> str: ...
```

Returns the final reply text, or raises.

## HTTP wire format (assumed v1)

Request:
```
POST {base_url}/v1/sessions/{session_key}/messages
Authorization: Bearer {gateway_token}
Content-Type: application/json
```
```json
{
  "role": "user",
  "channel": "otto-voice",
  "text": "...",
  "metadata": {
    "speaker": "Alex",
    "tone": "casual",
    "scene": "kitchen",
    "background": {"type": "kitchen", "detail": "dishwasher"},
    "actions": [],
    "room_id": "living_room",
    "captured_at": "2026-04-26T10:11:12Z"
  }
}
```

Response (200):
```json
{
  "session_key": "...",
  "reply": { "text": "It's 18 degrees and cloudy in Berlin." },
  "model": "...",
  "usage": { ... }
}
```

If the actual OpenClaw surface differs, only `connector.py`'s
`_build_request()` and `_parse_response()` need to be updated.

## Voice event builder (spec §10.4)

`event_builder.build(au: AudioUnderstanding, room: RoomContext, when: datetime) -> VoiceEvent`

`text` follows this template:

```
[{room.name}, {when:%H:%M}] {speaker} said: "{heard}"
Tone: {tone}. Scene: {scene}. Background: {background.type} ({background.detail}).
Actions: {actions or "none"}.
```

`metadata` includes the structured fields verbatim so OpenClaw can
ignore the prose if it prefers structured input.

## Errors

- `OpenClawTimeout` — call exceeded budget.
- `OpenClawAuthError` — 401/403.
- `OpenClawSessionError` — 404 (session missing) / 409 (session locked).
- `OpenClawError(code, detail)` — generic 4xx/5xx.

## Testability

- `FakeOpenClawConnector` for unit tests; scripted reply per session_key.
- Contract tests serialize/deserialize against canonical fixture JSONs.
