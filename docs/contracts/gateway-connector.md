# Contract: Gateway connector

Spec reference: §3.3, §10.

The voice server forwards each interpreted voice turn to an **agent
backend** via an HTTP gateway. The gateway is a thin OpenAI-compatible
HTTP layer in front of the agent — Otto Voice does not run the agent
itself. Two gateway providers are currently supported, selected at
runtime by `gateway.gateway_provider`:

- **`"openclaw"`** — the OpenClaw Gateway (default). Wire format
  documented in [`gateway-openclaw.md`](gateway-openclaw.md).
- **`"hermes"`** — the Hermes Gateway. Wire format documented in
  [`gateway-hermes.md`](gateway-hermes.md).

Both providers speak `POST {base_url}/v1/chat/completions` and return
an OpenAI-compatible JSON response. They differ in headers, body
shape, and the OpenClaw-specific in-band envelope. The connector
dispatches on `gateway_provider`; everything below is shared between
providers.

The Python package lives at `otto_voice.orchestration.backends.gateway`,
with provider-specific request shapes split into separate modules
(`gateway/openclaw.py`, `gateway/hermes.py`); shared dispatch,
response parsing, and the `[VOICE_INTERCOM_INSTRUCTION:]` block live
in `gateway/connector.py`.

Throughout this document the term **agent backend** refers to the LLM
that ultimately consumes the voice turn — independent of which
provider sits in front of it.

## Interface (Python)

```python
class VoiceEvent(BaseModel):
    text: str                    # the human-readable phrasing for the agent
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
        budget_ms: int | None = None,
    ) -> GatewayReply: ...
```

Returns the final reply (text + flags), or raises. When `budget_ms` is
`None` the connector uses its configured default
(`GatewayHttpConnector(timeout_ms=…)`, wired from `gateway.timeout_ms`,
default 12000 ms); a non-`None` `budget_ms` overrides it for that call.
The HTTP request is bounded by this budget and a `GatewayTimeout` is
raised when the agent does not reply in time.

## Voice event builder (spec §10.4)

`event_builder.build_voice_event(au: AudioUnderstanding, room: RoomContext, when: datetime) -> VoiceEvent`

`text` follows this template so the receiving agent sees a
voice-style user turn similar to the current local voice server:

```
[Speaker via voice, tone: ..., background: ..., actions: ..., scene: ...]: transcript
```

Both providers receive the same `voice_event.text`; only the body
wrapping differs (see provider-specific docs).

## Shared `[VOICE_INTERCOM_INSTRUCTION:]` block

A provider-agnostic instruction block is appended to the body of
*every* outbound request, regardless of `gateway_provider`. It tells
the receiving agent how to behave on the voice channel:

- return its reply as plain text only,
- not invoke its own TTS tooling (the voice intercom handles
  playback),
- emit the literal `[VOICE_CONTINUE]` token anywhere in the reply
  when it wants the microphone re-opened for one more turn
  (conversation mode).

This is implemented as `voice_intercom_instruction()` in
`gateway/connector.py`. Provider-specific addenda (e.g. the
OpenClaw-only `[VOICE_INTERCOM_OPENCLAW_NOTES:]` block forbidding
`speak.py` / exec-based TTS / `NO_REPLY`) are layered on top by the
provider builders and stay out of this generic doc.

## Response shape

Both providers return a standard OpenAI-compatible response on HTTP
200:

```json
{
  "id": "chatcmpl_...",
  "choices": [
    {
      "message": {
        "role": "assistant",
        "content": "..."
      }
    }
  ]
}
```

The connector extracts `choices[0].message.content`, strips any
leading `[[reply_to_…]]` artifact, runs the conversation-marker
pipeline (see *Conversation continuation*), and returns a
`GatewayReply`. Missing or non-string content (including an empty
`choices` list) raises `GatewayError("BAD_RESPONSE", ...)`.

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
- **About `NO_REPLY`:** this is a *defensive* token, not part of the
  advertised protocol. The shared instruction block never tells the
  agent to use it, and the OpenClaw-specific notes explicitly forbid
  it (some OpenClaw sessions historically emitted it to mean "nothing
  to say"). The orchestrator nevertheless recognizes a literal
  `NO_REPLY` anywhere in the reply — and an empty reply — and
  soft-ends the turn without TTS (`PROCESSING → ERROR(reason=
  "no_reply") → IDLE`, with `notify_turn_finished`, see ORCH-R34).
- When `conversation.enabled = False` in `RuntimeConfig`, the
  connector still strips the marker from the reply (so the user
  never hears it) but always sets `conversation_continue = False`.

The shared `[VOICE_INTERCOM_INSTRUCTION:]` block tells the agent
this protocol exists, so conversation mode works on either provider
regardless of deployment-side system prompting.

See `docs/state-machine.md §Conversation mode` for the full state-machine
contract on the receiving side.

## Errors

Error mapping is identical for both providers:

- `GatewayTimeout` — call exceeded budget (asyncio or aiohttp
  timeout).
- `GatewayAuthError` — HTTP 401/403.
- `GatewaySessionError` — HTTP 404/409 (missing or unusable target
  session).
- `GatewayError("HTTP_<status>", detail)` — any other `>= 400`.

For every HTTP error the `detail` is `http <status>` plus the upstream
`error.code` / `error.message` (or a body excerpt), and it is logged at
WARNING — the error body is never discarded, the bearer token never
logged.
- `GatewayError("TRANSPORT", ...)` — `aiohttp.ClientError`.
- `GatewayError("BAD_RESPONSE", ...)` — malformed 200 payload.

## Testability

- `FakeGatewayConnector` for unit tests; scripted reply per session_key.
- Contract tests serialize/deserialize against canonical fixture JSONs.
- Provider-specific wire-format tests in
  `server/tests/unit/test_requirements_gateway_providers.py` capture
  headers + body via a real local aiohttp gateway.
