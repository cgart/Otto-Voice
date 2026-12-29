# Contract: Optional home routing

Implemented by: `otto_voice.orchestration.backends.home_agent` and the
home-routing stage in `otto_voice.orchestration.orchestrator`.

## Purpose

When enabled, Otto routes **pure home-control voice turns** to a separate
OpenAI-compatible "home agent" endpoint instead of the main gateway backend.
Examples: turning lights on/off, adjusting climate, locking or unlocking doors,
asking about a sensor, starting the vacuum or sauna, or activating a scene.

Everything else — general knowledge, mixed requests, chat, jokes, ambiguous or
non-home requests — keeps the existing main-gateway path unchanged.

## Configuration

Home routing is configured through the `home_routing` section of `RuntimeConfig`
(editable in the Control Web Console alongside the other sections):

```json
{
  "home_routing": {
    "enabled": false,
    "base_url": null,
    "model": "hermes-agent",
    "timeout_ms": 15000,
    "session_prefix": "voice-home-",
    "session_idle_s": 7000,
    "history_turns": 4,
    "followup_window_s": 600,
    "persona": "You are the household's friendly voice assistant...",
    "pass_token": "PASS"
  }
}
```

| Field | Default | Range | Meaning |
|-------|---------|-------|---------|
| `enabled` | `false` | bool | Master switch. When false the `route` field from audio understanding is ignored. |
| `base_url` | `null` | string (URL) | Root of the home-agent endpoint. Requests go to `{base_url}/v1/chat/completions` and `{base_url}/api/sessions`. |
| `model` | `"hermes-agent"` | string | Body `model` value sent to the chat-completion endpoint. |
| `timeout_ms` | `15000` | `1000..60000` | Per-call budget for the home-agent reply before fallback. |
| `session_prefix` | `"voice-home-"` | string | Prefix used when generating a new session id locally. |
| `session_idle_s` | `7000` | int ≥ 0 | A listed existing session must have been active within this many seconds to be reused. |
| `history_turns` | `4` | `0..10` | Number of previous turns supplied to the audio-understanding step as routing context. |
| `followup_window_s` | `600` | int ≥ 0 | Previous turns older than this are not considered follow-up context. |
| `persona` | generic | string | System persona sent to the home agent. Operator-overridable in the console. |
| `pass_token` | `"PASS"` | string | Token that makes the home agent pass the turn back to the main backend. |

The bearer key for the home agent comes **only** from the environment variable
`OTTO_HOME_AGENT_KEY`. It is never persisted in `runtime.json` and is never
logged. If `enabled` is true but `base_url` or `OTTO_HOME_AGENT_KEY` is missing,
the server logs one warning and behaves as if home routing were disabled.

## Routing decision

The default `audio_understanding.gemini.prompt` contains the routing rules
and the `{history}` placeholder, which is replaced with the most recent voice
turns (up to `history_turns` within `followup_window_s`). Each listed turn
contains:

* seconds ago
* user transcript
* assistant reply snippet (truncated to 200 characters)
* final route actually used after fallback (`home` or `main`)

The prompt asks the AU backend to include `"route": "home"` or
`"route": "main"` in its JSON response.

Rules encoded in the default prompt:

* `home` only for pure home-control commands or questions about the house.
* `main` for everything else, mixed requests, general knowledge, chat, jokes,
  or when uncertain.
* A follow-up without its own topic (e.g. "und im Wohnzimmer?", "die andere
  auch", "mach es wieder aus") keeps the route of the most recent listed turn.
* With no listed turn, decide fresh and default to `main`.

The orchestrator parses the `route` field tolerantly: missing or invalid values
are treated as `main`. When `home_routing.enabled` is false, the `route` field
is ignored even if present. Existing audio-understanding fields and the
`is_intelligible_speech` / `is_directed_at_assistant` logic are unchanged.

## Prompt assembly

The audio-understanding prompt is `audio_understanding.gemini.prompt` with the
literal `{history}` token replaced by the formatted recent-turns list. If the
prompt does not contain `{history}`, it is sent unchanged. Placeholders are
resolved with plain `str.replace` so JSON braces elsewhere in the prompt are
never treated as format fields.

## Console preview

`GET /api/effective_prompt_preview` returns the exact assembled prompt that
Gemini would receive right now, including the current routing history (or an
example history if no turns have happened yet). This lets an operator verify the
prompt before any audio is processed. The endpoint returns:

```json
{"effective_prompt": "..."}
```

The assembled prompt is logged at `DEBUG` level only.

## Deterministic follow-up routing

When a turn is a conversation follow-up (the microphone re-opened without a
wake word because the previous reply carried `[VOICE_CONTINUE]`), its route is
decided by the **previous turn's final route**, not by the AU model:

* previous final route `home` → this turn goes to the home agent
* previous final route `main` → this turn goes to the main gateway

The log reason for such turns is `followup`. PASS / error / timeout fallback
still applies once the deterministic route is chosen, so a follow-up to a home
turn can still fall back to the main gateway if the home agent passes or fails.

## Home-agent path

If `route` is `home` and home routing is active:

1. **Session selection.** Otto calls `GET {base_url}/api/sessions?limit=50`
   with bearer auth. The response shape is
   `{"object":"list","data":[{"id","source","last_active",...},...],...}`.
   It picks the session with the newest `last_active` whose `id` starts with
   `session_prefix` and whose `last_active` is younger than `session_idle_s`.
   If no session matches, it creates a new id locally:
   `session_prefix + <UTC time %Y%m%d-%H%M%S>`.
   If listing fails, it reuses the last id used in this process if still within
   `session_idle_s`; otherwise it creates a new id.

2. **Chat completion.** Otto calls
   `POST {base_url}/v1/chat/completions` with:
   * `Authorization: Bearer <OTTO_HOME_AGENT_KEY>`
   * `X-Hermes-Session-Id: <id>`
   * body `{"model": "...", "stream": false, "messages": [system, user]}`

   The system message is the configured `persona` plus the instruction:
   "If this request is not about the home, reply with exactly `<pass_token>`
   and nothing else." It is identical on every turn so the upstream LLM can
   cache it.

   The user message is `au.heard` prefixed with a single metadata line,
   e.g.:

   ```
   [speaker: Alex, tone: casual, scene: living room]
   turn on the lights
   ```

   Speaker, tone and scene therefore stay in the user message and do not
   affect system-message caching.

   All speaker, tone and scene metadata stays in the user message so the
   system message can be cached by the upstream LLM.

3. **Not-found retry.** If the response is HTTP 404 or an error object whose
   `code`/`message` indicates the session was not found, Otto creates a new
   session id and retries the chat-completion call once.

4. **Reply handling.** The reply text flows through the normal `_respond`
   path, so `NO_REPLY`, `[VOICE_CONTINUE]`, and conversation follow-ups behave
   exactly as they do for the main backend.

## Fallback

If the home-agent reply (stripped and lowercased, ignoring trailing
punctuation) equals `pass_token`, or if the home-agent call errors or exceeds
`timeout_ms`, the turn is sent to the normal main-gateway path unchanged. The
final recorded route for that turn is `main`.

The total turn still respects the main gateway's budget (`gateway.timeout_ms`).

## Logging

Each turn logs one INFO line:

```
route decision: au=<route> final=<route> reason=<home|pass|error|timeout|disabled> au_ms=<ms> home_ms=<ms> main_ms=<ms>
```

* `au` — the route returned by audio understanding (`home` or `main`).
* `final` — the route actually used after fallback (`home` or `main`).
* `reason` — why `final` differs from `home` when it does, or `home` when the
  home-agent path was used.

The bearer key is never included in logs.

## Operational notes

* The home-routing history ring buffer is kept in memory with a fixed size of
  10 turns. The configured `history_turns` and `followup_window_s` further
  narrow what is sent to the AU addendum.
* Conversation-mode follow-ups are recorded and routed the same way as wake-word
  turns.
* All examples use `example.lan`; no installation-specific hostnames, IPs,
  users, home directories or profile names are stored in config or code.
