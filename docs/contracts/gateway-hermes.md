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
x-hermes-session-key: {session_key}
x-hermes-session-id: {resolved session id}   # only when a target chat is configured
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
| `x-hermes-session-key` | `gateway.session_key` (per request) | Scopes the agent's **memory** — a stable per-channel identifier the deployment binds to a memory scope. It does **not** select the live conversation session. |
| `x-hermes-session-id` | resolved per turn (see below) | Injects the turn into a specific **live agent session**. Sent only when a Hermes target (`gateway.hermes_target_chat_id` for groups/topics, or `gateway.hermes_target_user_id` for private DMs) is configured and a matching active session is found. |

No `x-openclaw-*` headers are sent. `gateway.message_channel` is
ignored by the Hermes Gateway (the field is shared with the OpenClaw
provider in the configuration model but is not consumed on this wire).

### Session binding (deployment intent)

The intended deployment routes voice turns into a **pre-existing
Telegram session where a Hermes agent bot already runs**, so Telegram
and the voice intercom become two interfaces to the *same* live agent
session — a spoken question is answered with the full context of the
prior chat history, and voice replies become part of that history for
subsequent Telegram messages. See `README.md §Project goal`.

Two pieces are needed and they are **different**:

- `x-hermes-session-key` (from `gateway.session_key`) selects the
  agent's *memory* scope (useful for multi-tenant isolation).
- The live **session id** selects the actual conversation. Hermes
  rotates it, so it cannot be configured statically — it must be
  resolved at request time.

### Session lookup (`x-hermes-session-id`)

When a Hermes target is configured, before each chat completion the
connector resolves the live session id:

```
GET {base_url}/api/sessions?source={hermes_session_source}&limit=20
Authorization: Bearer ***
```

Response envelopes differ by Hermes surface (`{"data": [...]}` on the
OpenAI-compatible API server, `{"sessions": [...]}` on some dashboard
surfaces), so the connector accepts both. For group chats/topics, the
connector matches by Hermes gateway session key/origin, not by
`user_id`: Telegram group sessions store `user_id` as the human sender,
not the group chat id.

- `gateway.hermes_target_chat_id` — Telegram group/channel chat id to
  inject into, e.g. `-1001234567890`.
- `gateway.hermes_target_thread_id` — optional Telegram forum topic id,
  e.g. `1` for the General topic; omitted for non-topic chats.
- `gateway.hermes_target_user_id` — private DM sender/user id only,
  e.g. `123456789`. Do **not** use this for groups.
- `gateway.hermes_session_source` — the `source` filter (default
  `telegram`).
- If the lookup fails (transport error, non-2xx) or no active session
  matches, the turn **degrades to memory-only** (no
  `x-hermes-session-id`) rather than failing, and a warning is logged.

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
