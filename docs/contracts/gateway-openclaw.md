# Contract: OpenClaw provider wire format

Provider name: `gateway_provider: "openclaw"`.

Companion to [`gateway-connector.md`](gateway-connector.md), which
documents the provider-agnostic interface (Python types, response
parsing, conversation-continuation, errors). This file documents only
what is OpenClaw-specific: the headers and body shape sent on the
wire.

## Request

```
POST {base_url}/v1/chat/completions
Authorization: Bearer {gateway_token}
x-openclaw-session-key: {session_key}
x-openclaw-message-channel: {message_channel | "telegram"}
x-openclaw-model: {backend_model_override}      # only when configured
Content-Type: application/json
```

```json
{
  "model": "openclaw/default",
  "messages": [
    {
      "role": "user",
      "content": "[VOICE_INTERCOM_API] [Alex via voice, tone: casual, background: quiet, scene: kitchen]: what time is dinner?\n\n[VOICE_INTERCOM_INSTRUCTION: ... [VOICE_CONTINUE] ...]\n\n[VOICE_INTERCOM_OPENCLAW_NOTES: Do NOT call speak.py, do NOT use exec tools for TTS, do NOT reply with NO_REPLY.]"
    }
  ]
}
```

### Header semantics

| Header | Source | Purpose |
|--------|--------|---------|
| `Authorization` | `gateway.gateway_token` | Bearer auth on the gateway. |
| `x-openclaw-session-key` | `gateway.session_key` (per request) | Routes the turn into the named OpenClaw session. The single dynamic header — different turns can target different sessions even on the same connection. |
| `x-openclaw-message-channel` | `gateway.message_channel` (default `"telegram"`) | Pins the synthetic channel context the target OpenClaw session expects. |
| `x-openclaw-model` | `gateway.backend_model_override` (optional) | Forces a specific underlying LLM (e.g. `anthropic/claude-sonnet-4-6`) without changing the session. Header is omitted when `backend_model_override` is unset. |

### Body semantics

- `model` field is `gateway.agent_target` (default
  `"openclaw/default"`) — **not** `backend_model_override`. The
  override is sent as the `x-openclaw-model` header instead.
- `content` is built from three pieces, in this order:
  1. The literal prefix `[VOICE_INTERCOM_API] `, then `voice_event.text`.
  2. The shared `[VOICE_INTERCOM_INSTRUCTION:]` block (see
     `gateway-connector.md §Shared instruction block`).
  3. An OpenClaw-specific `[VOICE_INTERCOM_OPENCLAW_NOTES:]`
     addendum forbidding the receiving session from invoking local
     OpenClaw TTS tools (`speak.py`, exec-based TTS) or replying
     with `NO_REPLY`. This block is layered on top of the shared
     instruction by `gateway/openclaw.py:build_body()` and is
     deliberately scoped to this provider; the Hermes provider does
     not get it.

## Response

Standard OpenAI-compatible JSON; see
`gateway-connector.md §Response shape`. The OpenClaw runtime
occasionally prepends a `[[reply_to_<id>]]` artifact to the
content; the shared parser strips it before returning the
`GatewayReply`.
