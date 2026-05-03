# Contract: OpenClaw connector

Spec reference: §3.3, §10.

This implementation targets the documented OpenClaw Gateway
OpenAI-compatible HTTP API so Otto Voice can route interpreted voice
turns into an already-existing OpenClaw session with the same behavior
as the current local voice-intercom flow.

## Interface (Python)

```python
class VoiceEvent(BaseModel):
    text: str                    # the human-readable phrasing for OpenClaw
    metadata: dict[str, Any]     # structured extras

class OpenClawReply(BaseModel):
    text: str                    # the speakable reply, with all in-band markers stripped
    conversation_continue: bool  # True iff the raw reply contained [VOICE_CONTINUE]

class OpenClawConnector(Protocol):
    async def submit_voice_event(
        self,
        session_key: str,
        voice_event: VoiceEvent,
        *,
        budget_ms: int = 12000,
    ) -> OpenClawReply: ...
```

Returns the final reply (text + flags), or raises.

## HTTP wire format

Request:
```
POST {base_url}/v1/chat/completions
Authorization: Bearer {gateway_token}
x-openclaw-session-key: {session_key}
x-openclaw-message-channel: telegram
x-openclaw-model: {optional backend model override}
Content-Type: application/json
```
```json
{
  "model": "openclaw/default",
  "messages": [
    {
      "role": "user",
      "content": "[VOICE_INTERCOM_API] [Alex via voice, tone: casual, background: quiet, scene: kitchen]: what time is dinner?\n\n[VOICE_INTERCOM_INSTRUCTION: This message arrived via the voice intercom HTTP API. Return your reply as plain text ONLY. Do NOT call speak.py, do NOT use exec tools for TTS, do NOT reply with NO_REPLY. The voice intercom system handles TTS playback independently. Just answer the person directly.]"
    }
  ]
}
```

Response (200):
```json
{
  "id": "chatcmpl_...",
  "choices": [
    {
      "message": {
        "role": "assistant",
        "content": "Es gibt später Kartoffeln."
      }
    }
  ]
}
```

This is the preferred contract because it matches the public Gateway
docs and preserves explicit session routing via the session-key header.

## Voice event builder (spec §10.4)

`event_builder.build(au: AudioUnderstanding, room: RoomContext, when: datetime) -> VoiceEvent`

`text` follows this template so the receiving OpenClaw session sees a
voice-style user turn similar to the current local voice server:

```
[Speaker via voice, tone: ..., background: ..., actions: ..., scene: ...]: transcript
```

The connector prepends `[VOICE_INTERCOM_API]` and appends a short
instruction block that tells OpenClaw to return plain text only and not
attempt local TTS. This mirrors the proven behavior of the existing
voice server used with this OpenClaw instance.

## Conversation continuation

The orchestrator supports a "conversation mode" where the microphone
is re-opened immediately after the assistant finishes speaking, so
the user can continue talking without saying the wake word again.
The signal is in-band on the reply text:

- The literal token `[VOICE_CONTINUE]` (case-sensitive, exact match)
  anywhere in `choices[0].message.content` instructs the orchestrator
  to take the `COOLDOWN → CAPTURING` follow-up edge.
- The connector strips this token before returning, so the user never
  hears it. The token may appear at the start, middle, or end of the
  reply.
- A reply that is *only* `[VOICE_CONTINUE]` (empty after stripping
  and trimming whitespace) is treated as `NO_REPLY`: no continuation,
  no playback.
- If both `NO_REPLY` and `[VOICE_CONTINUE]` are present, `NO_REPLY`
  wins (the reply is soft-ended; the marker is still stripped from
  any logged text).
- When `conversation.enabled = False` in `RuntimeConfig`, the
  connector still strips the marker from the reply (so the user
  never hears it) but always sets `conversation_continue = False`.

The outbound `[VOICE_INTERCOM_INSTRUCTION:]` block in the request
documents this protocol to the LLM, so the agent knows how to opt in
to keeping the conversation going.

See `docs/state-machine.md §Conversation mode` for the full state-machine
contract on the receiving side.

## Errors

- `OpenClawTimeout` — call exceeded budget.
- `OpenClawAuthError` — 401/403.
- `OpenClawSessionError` — 404/409 for missing or unusable target session.
- `OpenClawError(code, detail)` — generic 4xx/5xx.

## Testability

- `FakeOpenClawConnector` for unit tests; scripted reply per session_key.
- Contract tests serialize/deserialize against canonical fixture JSONs.
