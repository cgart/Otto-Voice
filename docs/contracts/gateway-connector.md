# Contract: Gateway connector (OpenClaw / Hermes)

Spec reference: §3.3, §10.

The connector talks to one of two upstream gateways, selected at
runtime by `openclaw.gateway_provider`:

- **`"openclaw"`** (default, legacy) — the documented OpenClaw Gateway
  OpenAI-compatible HTTP API. Voice turns are routed into an
  already-existing OpenClaw session with the same behavior as the
  current local voice-intercom flow.
- **`"hermes"`** — the Hermes Gateway, also OpenAI-compatible but
  with a simpler header surface and no in-band envelope: just a
  `model` + `messages` payload with bearer auth and a single
  session-key header.

The connector is provider-agnostic. The Python package lives at
`otto_voice.orchestration.backends.gateway`, with provider-specific
request shapes split into separate modules
(`gateway/openclaw.py`, `gateway/hermes.py`); shared dispatch,
response parsing, and the `[VOICE_INTERCOM_INSTRUCTION:]` block live
in `gateway/connector.py`.

Throughout this document the term **agent backend** refers to the LLM
that ultimately consumes the voice turn — independent of which
provider sits in front of it.

## Interface (Python)

```python
class VoiceEvent(BaseModel):
    text: str                    # the human-readable phrasing for OpenClaw
    metadata: dict[str, Any]     # structured extras

class GatewayReply(BaseModel):
    text: str                    # the speakable reply, with all in-band markers stripped
    conversation_continue: bool  # True iff the raw reply contained [VOICE_CONTINUE]

class GatewayConnector(Protocol):
    async def submit_voice_event(
        self,
        session_key: str,
        voice_event: VoiceEvent,
        *,
        budget_ms: int = 12000,
    ) -> GatewayReply: ...
```

Returns the final reply (text + flags), or raises.

## HTTP wire format — `gateway_provider: "openclaw"`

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
      "content": "[VOICE_INTERCOM_API] [Alex via voice, tone: casual, background: quiet, scene: kitchen]: what time is dinner?\n\n[VOICE_INTERCOM_INSTRUCTION: This message arrived via the voice intercom HTTP API. Return your reply as plain text ONLY. Do NOT call speak.py, do NOT use exec tools for TTS, do NOT reply with NO_REPLY. The voice intercom system handles TTS playback independently. Just answer the person directly. ... [VOICE_CONTINUE] ...]"
    }
  ]
}
```

The body's `model` field uses `agent_target` from the configuration,
NOT `backend_model_override`. The override is sent as the optional
`x-openclaw-model` header when configured.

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

## HTTP wire format — `gateway_provider: "hermes"`

Request:
```
POST {base_url}/v1/chat/completions
Authorization: Bearer {gateway_token}
x-hermes-session-key: {session_key}
Content-Type: application/json
```
```json
{
  "model": "google/gemini-2.5-pro",
  "messages": [
    {
      "role": "user",
      "content": "[Alex via voice, tone: casual, background: quiet, scene: kitchen]: what time is dinner?"
    }
  ]
}
```

Differences from the OpenClaw shape:

- `x-hermes-session-key` instead of `x-openclaw-session-key`.
- No `x-openclaw-message-channel`. `message_channel` is still present
  in the configuration model (the field is shared) but the connector
  ignores it for Hermes.
- No `x-openclaw-model`. The model name goes in the body's `model`
  field instead, where it is sourced from `backend_model_override`.
  This field is required for Hermes; it is reported via
  `RuntimeConfig.required_secrets()` when missing.
- The body's `content` is `voice_event.text` followed by a shared
  `[VOICE_INTERCOM_INSTRUCTION:]` block — same block as the OpenClaw
  provider, just without the OpenClaw-specific
  `[VOICE_INTERCOM_API]` prefix and without the OpenClaw-only
  tool-restriction addendum. The shared instruction describes the
  `[VOICE_CONTINUE]` protocol so conversation mode works for either
  provider regardless of deployment-side system prompting.

Response (200): same OpenAI-compatible shape as OpenClaw. The
connector's response-parsing path is identical for both providers.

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

- `GatewayTimeout` — call exceeded budget.
- `GatewayAuthError` — 401/403.
- `GatewaySessionError` — 404/409 for missing or unusable target session.
- `GatewayError(code, detail)` — generic 4xx/5xx.

## Testability

- `FakeGatewayConnector` for unit tests; scripted reply per session_key.
- Contract tests serialize/deserialize against canonical fixture JSONs.
