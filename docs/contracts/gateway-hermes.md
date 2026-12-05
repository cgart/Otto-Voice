# Contract: Hermes provider wire format

Provider name: `gateway_provider: "hermes"`.

Companion to [`gateway-connector.md`](gateway-connector.md), which
documents the provider-agnostic interface (Python types, response
parsing, conversation-continuation, errors). This file documents only
what is Hermes-specific: the headers and body shape sent on the wire.
It follows the upstream Hermes Agent API-server documentation
(<https://hermes-agent.nousresearch.com/docs/user-guide/features/api-server>).

## Request

Three calls per voice turn, all on the Hermes **API server**
(`base_url`, default port 8642) with the same bearer token:

```
GET  {base_url}/api/sessions?source={hermes_session_source}&limit=50      # resolve the chat session
GET  {base_url}/api/sessions/{id}/messages?limit={n}&order=latest&inline_images=false   # read context
POST {base_url}/v1/chat/completions                                       # run the voice turn
Authorization: Bearer {gateway_token}
```

The chat completion:

```
POST {base_url}/v1/chat/completions
Authorization: Bearer {gateway_token}
x-hermes-session-key: {session_key}
Content-Type: application/json
```

```json
{
  "model": "hermes-agent",
  "messages": [
    {"role": "user", "content": "Mum: dinner at 7?\nDad: ok"},
    {"role": "assistant", "content": "Noted, dinner at 7."},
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
| `x-hermes-session-key` | `gateway.session_key` (per request) | Scopes the agent's **memory** — a stable per-channel identifier (e.g. `telegram:<chat_id>:<thread_id>`) the deployment binds to a memory scope. Otto *also* uses its `chat_id:thread_id` suffix to resolve the chat session below; the header itself does not select the session. |

`x-hermes-session-id` is **not sent**. No `x-openclaw-*` headers are
sent. `gateway.message_channel` is ignored by the Hermes Gateway (the
field is shared with the OpenClaw provider in the configuration model
but is not consumed on this wire).

### Session binding (deployment intent)

The intended deployment answers voice turns **with the context of a
pre-existing Telegram chat where a Hermes agent bot already runs** — as
if Otto were a participant of that chat who knows what is happening
there — while the reply is **spoken only**. Nothing is posted into the
chat. See `README.md §Project goal`.

The chat session is therefore **read-only context**:

- `x-hermes-session-key` (from `gateway.session_key`) selects the
  agent's *memory* scope.
- The live **session id** selects whose transcript is read. It is the
  session's own `id` from `GET /api/sessions`; Hermes may start a fresh
  session (new `id`) for a later conversation of the same chat, so it is
  resolved at request time.
- The voice turn itself runs in the API server's own (implicit) session.

#### Why not write into the chat session (Hermes ≥ v0.23.6)

Both ways of *writing* a turn into the Telegram session are unusable:

- **`x-hermes-session-id` on the OpenAI-compatible routes** — refused.
  Since v0.23.6 the API server cannot bind a session another surface
  (CLI, TUI, Desktop, ACP, messaging) owns; the request fails with
  `HTTP 409 {"error":{"code":"permission_denied",...}}`. The same
  refusal applies to `/v1/responses`, `/v1/runs` and
  `POST /api/sessions/{id}/chat`. (Upstream
  `website/docs/user-guide/features/api-server.md`, "API sessions are
  their own sessions".)
- **`prompt.submit` over the gateway WebSocket (`/api/ws`)** — it runs
  the turn on the chat's own lane, so the agent's reply is delivered
  **into the Telegram chat**. That violates the spoken-only requirement
  (and additionally needs the gateway's Webapp listener exposed with a
  dashboard sign-in token).

Never use `POST /api/sessions/{id}/fork` for this either: it ends the
source session as `branched`.

Consequence: voice exchanges are **not written back** to the Telegram
session — the Telegram side does not see what was said by voice. Otto
keeps the last few voice exchanges in memory (see below) so spoken
follow-ups stay coherent.

### Session resolution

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
turn **degrades to memory-only** (no chat context) rather than
failing, and the returned sessions are logged for diagnosis.

### Chat context (`messages` history)

With a resolved id the connector reads the chat's newest messages:

```
GET {base_url}/api/sessions/{id}/messages?limit={hermes_context_messages}&order=latest&inline_images=false
Authorization: Bearer ***
```

`gateway.hermes_context_messages` defaults to `40` (`0` disables chat
context; max `500`). From the returned `data` rows the connector builds
the history:

- only `user` / `assistant` rows with visible text are kept — tool
  calls and results, rows with a `display_kind`, and empty rows are
  dropped; multimodal content keeps its text parts only;
- rows are ordered oldest-first by `timestamp`, and consecutive rows of
  the same role are merged (newline-joined);
- the last few **voice exchanges** (≤ 6, ≤ 30 minutes old, kept in
  memory per `session_key`, lost on restart) are appended, so a
  `[VOICE_CONTINUE]` follow-up knows what was just said;
- the history starts with a `user` turn, and a trailing `user` turn
  (chat lines nobody answered yet) is folded into the voice turn, so
  roles strictly alternate and the voice turn is always last.

If the read fails or is refused, the turn proceeds **without chat
context**; the status, error code and message are logged.

Each chat completion without `x-hermes-session-id` runs in an implicit
API-server session that Hermes derives from the request, so voice turns
show up in Hermes as `api_server` sessions, separate from the chat.

### Errors

Error bodies are never discarded. Any `>= 400` response is logged at
WARNING as `http <status> code=<error.code> message=<error.message>`
(or a body excerpt when the body is not an OpenAI-style error) and the
same detail is carried by the raised `GatewayAuthError` (401/403),
`GatewaySessionError` (404/409) or `GatewayError("HTTP_<status>")`.
The bearer token is never logged.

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
- `messages` is the chat-context history (above, possibly empty)
  followed by the voice turn.
- The voice turn's `content` is built from two pieces, in this order:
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
