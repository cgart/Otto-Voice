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
| `x-hermes-session-key` | `gateway.session_key` (per request) | Scopes the agent's **memory** — a stable per-channel identifier (e.g. `telegram:<chat_id>:<thread_id>`) the deployment binds to a memory scope. Otto *also* uses its `chat_id:thread_id` suffix to resolve the live session id below; the header itself does not select the session. |
| `x-hermes-session-id` | resolved per turn (see below) | Injects the turn into a specific **live agent session**. Sent when the connector resolves a live session — automatically from `gateway.session_key` (chat suffix match), or from the operator's console pick (`gateway.hermes_session_id` / `_title`). |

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

### Session resolution (`x-hermes-session-id`)

Before each chat completion the connector lists sessions and resolves
the live id:

```
GET {base_url}/api/sessions?source={hermes_session_source}&limit=50
Authorization: Bearer ***
```

The API server documents the `{"object":"list","data":[...]}` envelope;
some surfaces use `{"sessions":[...]}`, so the connector accepts both.
Each session object carries `id`, `source`, `user_id`, **`title`**,
`ended_at`, `last_active`, `preview`, and — on deployments that expose it
— **`session_key`**. Resolution tries, in order:

1. **By `session_key` (primary, automatic).** Otto's
   `gateway.session_key` is the channel-scoped memory key, e.g.
   `telegram:-1001234567890:1`. Hermes' own session_key for that chat is
   e.g. `agent:main:telegram:group:-1001234567890:1`. They share the
   `chat_id:thread_id` suffix but differ in prefix and chat_type, so the
   connector matches the live session whose `session_key` **ends with**
   the suffix of Otto's `session_key` (everything after its first `:`);
   `last_active` breaks ties. This resolves a group chat automatically —
   no manual pick — and follows the chat as Hermes starts new
   conversations. Requires Hermes to expose `session_key` in the list.
2. **By picked `id`.** If `gateway.hermes_session_id` (chosen in the
   console picker) names a session that is present and not ended, use it.
3. **By picked `title`.** Else if `gateway.hermes_session_title` matches a
   live session (most recently `last_active` if several share a title),
   use its `id` — covers id rotation for the picked conversation.

If nothing matches, or the lookup fails (transport error, non-2xx), the
turn **degrades to memory-only** (no `x-hermes-session-id`) rather than
failing, and the returned sessions are logged for diagnosis.

### Picking a session (console fallback)

When `session_key` matching isn't usable (e.g. the memory key isn't a
Telegram chat key), the Control Web Console offers a **session picker**
(`GET /api/hermes/sessions`) that lists live sessions by **`title`**,
most-recently-active first, and persists the chosen session's `id`
(`gateway.hermes_session_id`) and `title` (`gateway.hermes_session_title`,
kept so the connector can re-find the conversation if Hermes rotates the
`id`). `gateway.hermes_session_source` is the `source` filter (default
`telegram`). Note the picker lists per-conversation **sessions**, not
Telegram channels.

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
