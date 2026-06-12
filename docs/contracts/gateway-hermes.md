# Contract: Hermes provider wire format

Provider name: `gateway_provider: "hermes"`.

Companion to [`gateway-connector.md`](gateway-connector.md), which
documents the provider-agnostic interface (Python types, response
parsing, conversation-continuation, errors). This file documents only
what is Hermes-specific: the headers and body shape sent on the wire.
It follows the upstream Hermes Agent API-server documentation
(<https://hermes-agent.nousresearch.com/docs/user-guide/features/api-server>).

## Request

```
POST {base_url}/v1/chat/completions
Authorization: Bearer {gateway_token}
x-hermes-session-id: {session_key}
x-hermes-session-key: {session_key}
Content-Type: application/json
```

```json
{
  "model": "hermes-agent",
  "messages": [
    {
      "role": "user",
      "content": "[Alex via voice, tone: casual, background: quiet, scene: kitchen]: what time is dinner?\n\n[VOICE_INTERCOM_INSTRUCTION: ... [VOICE_CONTINUE] ...]"
    }
  ]
}
```

### Header semantics

| Header | Source | Purpose |
|--------|--------|---------|
| `Authorization` | `gateway.gateway_token` | Bearer auth on the gateway (the deployment's `API_SERVER_KEY`). |
| `x-hermes-session-id` | `gateway.session_key` (per request) | Transcript continuity: every voice turn carries the same id, so the turns land in one stable Hermes transcript instead of a fresh one per request. |
| `x-hermes-session-key` | `gateway.session_key` (per request) | Long-term memory scoping (e.g. Honcho): a stable per-channel identifier independent of transcript rotation. |

Both headers are sourced from the same configured `session_key`,
binding the voice channel to one stable agent session. No
`x-openclaw-*` headers are sent. `gateway.message_channel` is
ignored by the Hermes Gateway (the field is shared with the
OpenClaw provider in the configuration model but is not consumed
on this wire).

### Session binding (deployment intent)

The intended deployment routes voice turns into a **pre-existing
Telegram session where a Hermes agent bot already runs**. The
`session_key` is the only routing input on this wire: binding that
key to the right Telegram chat/context is the **Hermes deployment's
responsibility**, not Otto Voice's (there is no channel header like
OpenClaw's `x-openclaw-message-channel`). When configured this way,
Telegram and the voice intercom become two interfaces to the *same*
agent session — a spoken question is answered with the full context
of the prior chat history, and replies given by voice are part of
that history for subsequent Telegram messages. See `README.md
§Project goal`.

### Body semantics

- `model` field is the literal `"hermes-agent"`. The Hermes API
  server treats the body `model` as a cosmetic identifier — the
  actual LLM is configured server-side in the deployment's
  `config.yaml`. The `backend_model_override` and `agent_target`
  configuration fields are **not consumed** by this provider.
- `content` is built from two pieces, in this order:
  1. `voice_event.text` (no `[VOICE_INTERCOM_API]` prefix — that
     envelope is OpenClaw-only).
  2. The shared `[VOICE_INTERCOM_INSTRUCTION:]` block (see
     `gateway-connector.md §Shared instruction block`). This is the
     same block the OpenClaw provider uses; its purpose is to
     describe the `[VOICE_CONTINUE]` protocol so conversation mode
     works regardless of which gateway is selected.
- The OpenClaw-specific `[VOICE_INTERCOM_OPENCLAW_NOTES:]` addendum
  is **not** added; the Hermes deployment may layer additional
  system-level prompting on top via its own configuration.

## Response

Standard OpenAI-compatible JSON; see
`gateway-connector.md §Response shape`. The shared response parser
applies — including `[VOICE_CONTINUE]` detection and stripping —
without provider-specific branches.
