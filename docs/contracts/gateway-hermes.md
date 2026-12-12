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
there. The reply is spoken; optionally each voice exchange is also
posted into the chat (see [Posting voice exchanges](#posting-voice-exchanges-into-the-chat)).
See `README.md §Project goal`.

For the chat completion the chat session is **read-only context**:

- `x-hermes-session-key` (from `gateway.session_key`) selects the
  agent's *memory* scope.
- The live **session id** selects whose transcript is read. It is the
  session's own `id` from `GET /api/sessions`; Hermes may start a fresh
  session (new `id`) for a later conversation of the same chat, so it is
  resolved at request time.
- The voice turn itself runs in the API server's own (implicit) session.

The chat completion never writes into the chat session: Hermes does not
let the API server bind a session owned by a messaging surface
(`x-hermes-session-id` is refused with HTTP 409 `permission_denied`).
Getting an exchange into the chat therefore goes through Hermes' webhook
platform instead (next section). Otto also keeps the last few voice
exchanges in memory (see below) so spoken follow-ups stay coherent even
before, or without, the chat post.

### Posting voice exchanges into the chat

Off by default. With `gateway.hermes_post_voice: true`, every answered
voice turn produces **one** message in the chat:

```
🎙 Alex (voice): what time is dinner?
🔊 Otto: Dinner is at seven.
```

(`🔊 <name>` is `gateway.hermes_post_assistant_name`, default `Otto`; an
unknown speaker is shown as `Someone`.) Only voice turns are posted —
text messages are already in the chat and are never re-posted.

The API server cannot write to a Telegram-owned session, but a Hermes
**webhook route** can: `deliver_only: true` sends the rendered payload
straight to Telegram through the Hermes bot (no agent run), and
`mirror_to_session: true` also appends it to that chat's session
transcript. Later text turns in Telegram and later voice turns (which
read the same transcript) then have the exchange in context.

Route in the Hermes `config.yaml` (webhook platform, default port 8644):

```yaml
platforms:
  webhook:
    enabled: true
    extra:
      routes:
        otto-voice:
          secret: "<random secret, same as gateway.hermes_webhook_secret>"
          events: ["otto_voice"]
          deliver_only: true
          deliver: telegram
          mirror_to_session: true
          prompt: "{text}"
          deliver_extra:
            chat_id: "{chat_id}"
            thread_id: "{thread_id}"
```

Otto settings: `gateway.hermes_webhook_url` =
`http://<hermes-host>:8644/webhooks/otto-voice`,
`gateway.hermes_webhook_secret` = the route secret.

Wire format, sent in the background after the reply is parsed (it never
delays the spoken answer, and a failure only logs a warning):

```
POST {hermes_webhook_url}
Content-Type: application/json
X-Webhook-Timestamp: <epoch seconds>
X-Webhook-Signature-V2: hex(HMAC-SHA256(secret, "<timestamp>.<body>"))

{"event_type": "otto_voice",
 "text": "🎙 Alex (voice): what time is dinner?\n🔊 Otto: Dinner is at seven.",
 "chat_id": "-1001234567890", "thread_id": "",
 "speaker": "Alex", "request": "what time is dinner?", "answer": "Dinner is at seven."}
```

`chat_id` / `thread_id` come from `gateway.session_key`
(`telegram:<chat_id>:<thread_id>`). Thread `1` (a forum's General topic)
is sent empty, which Telegram routes to General; with a non-Telegram key
both are empty and Hermes posts to its home channel.

Hermes mirrors the post as a `user` row headed
`[Webhook delivery: otto-voice]`. When reading context, Otto splits such
a row back into the spoken request (`user`, `[Alex via voice]: …`) and
Otto's answer (`assistant`), and it skips the in-memory copy of any
exchange the transcript already carries, so the model sees each
exchange once.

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
- a voice exchange Otto posted into the chat (mirrored row headed
  `[Webhook delivery: …]`) is split back into request + answer;
- the last few **voice exchanges** (≤ 6, ≤ 30 minutes old, kept in
  memory per `session_key`, lost on restart) are appended, so a
  `[VOICE_CONTINUE]` follow-up knows what was just said — except those
  whose chat post is already in the transcript;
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
