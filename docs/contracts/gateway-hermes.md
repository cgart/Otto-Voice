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
| `x-hermes-session-id` | resolved per turn (see below) | Injects the turn into a specific **live agent session**. Sent only when the operator has picked a session (`gateway.hermes_session_id`) and it (or another live session with the same `gateway.hermes_session_title`) is found. |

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
- The live **session id** selects the actual conversation. It is the
  session's own `id` from `GET /api/sessions`; Hermes may start a fresh
  session (new `id`) for a later conversation of the same chat, so it
  cannot be configured statically — it is resolved at request time.

### Picking a session (console)

The operator does not type ids. The Control Web Console offers a
**session picker** (`GET /api/hermes/sessions`) that lists live sessions
on the configured Hermes gateway by **`title`** (the human-readable name),
most-recently-active first, and persists the chosen session's `id` and
`title`.

> **Not channels.** Hermes' `/api/sessions` exposes no Telegram chat or
> channel id (the `_session_response` whitelist has `id`, `source`,
> `user_id`, `title`, `last_active`, … but no `chat_id`/`thread_id`, and
> `user_id` is the message *sender*, not the group). So the picker can
> only list per-conversation **sessions**, not Telegram channels — there
> is no API field to group sessions by chat. The operator picks the
> specific conversation voice should join.

The picker persists:

- `gateway.hermes_session_id` — the picked session's `id` (the stable
  handle used for `x-hermes-session-id`).
- `gateway.hermes_session_title` — the picked session's `title`, kept so
  the connector can re-find the conversation if Hermes rotates the `id`.
- `gateway.hermes_session_source` — the `source` filter (default
  `telegram`).

### Session resolution (`x-hermes-session-id`)

When a session is picked, before each chat completion the connector
lists sessions and resolves the live id:

```
GET {base_url}/api/sessions?source={hermes_session_source}&limit=50
Authorization: Bearer ***
```

The API server documents the `{"object":"list","data":[...]}` envelope;
some surfaces use `{"sessions":[...]}`, so the connector accepts both.
Each session object carries `id`, `source`, `user_id`, **`title`**,
`ended_at`, `last_active`, `preview`, … (there is no `chat_id`,
`thread_id`, or `session_key` field). Resolution:

1. If `hermes_session_id` names a session that is still present and not
   ended, use it.
2. Otherwise, if `hermes_session_title` matches a live session (the most
   recently `last_active` one if several share a title), use that
   session's `id` — this covers id rotation for the same chat.
3. Otherwise, or if the lookup fails (transport error, non-2xx), the
   turn **degrades to memory-only** (no `x-hermes-session-id`) rather
   than failing, and the returned sessions are logged for diagnosis.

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
