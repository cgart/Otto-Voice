"""Hermes provider — request shape for the Hermes Gateway.

Implements ORCH-R67 / ORCH-R68. The Hermes Gateway is also
OpenAI-compatible but has a simpler header surface and no
`[VOICE_INTERCOM_API]` envelope: just bearer auth, the session
routing headers, and a body whose ``model`` is the cosmetic
``"hermes-agent"`` identifier (the actual LLM is configured
server-side on the Hermes deployment).
"""
from __future__ import annotations

from .connector import VoiceEvent

# The Hermes API server treats the body `model` as a cosmetic
# identifier; the real LLM is selected in the deployment's
# config.yaml. "hermes-agent" is the documented default name.
HERMES_MODEL_NAME = "hermes-agent"


def sessions_url(base_url: str, source: str, *, limit: int = 20) -> str:
    """URL for listing active Hermes sessions (ORCH-R6B).

    `GET {base_url}/api/sessions?source=telegram&limit=20`. The API-server
    adapter returns `{"data": [...]}` while other Hermes surfaces may return
    `{"sessions": [...]}`; the connector accepts both envelopes.
    """
    return f"{base_url}/api/sessions?source={source}&limit={limit}"


def gateway_session_key(
    *,
    platform: str,
    chat_type: str,
    chat_id: str,
    thread_id: str | None = None,
) -> str:
    """Return Hermes' gateway session key for a chat/thread target.

    Hermes' Telegram group/topic routing key is
    `agent:main:telegram:group:<chat_id>[:<thread_id>]`. This is the value
    surfaced as `session_key` by `/api/sessions` on Hermes versions that expose
    gateway session origins. Matching this key is required for group chats
    because `sessions.user_id` is the sender id, not the group chat id.
    """
    parts = ["agent:main", platform, chat_type, str(chat_id)]
    if thread_id:
        parts.append(str(thread_id))
    return ":".join(parts)


def _active_session_id(session: dict) -> str | None:
    if session.get("ended_at"):
        return None
    sid = session.get("id") or session.get("session_id")
    return str(sid) if sid is not None else None


def find_session_id_by_chat_id(
    sessions: list[dict],
    *,
    platform: str,
    chat_id: str,
    thread_id: str | None = None,
    chat_type: str = "group",
) -> str | None:
    """Return the first active session id for a Telegram group/topic chat.

    Prefer Hermes' gateway `session_key` when the API exposes it. Also accept
    `origin.chat_id` / `origin.thread_id` (or equivalent top-level fields) so
    the matcher works with either future API shape. `user_id` is intentionally
    ignored here: in Telegram groups it is the sender id, not the group id.
    """
    target_session_key = gateway_session_key(
        platform=platform,
        chat_type=chat_type,
        chat_id=chat_id,
        thread_id=thread_id,
    )
    for s in sessions:
        sid = _active_session_id(s)
        if sid is None:
            continue
        if str(s.get("session_key")) == target_session_key:
            return sid
        raw_origin = s.get("origin")
        origin: dict = raw_origin if isinstance(raw_origin, dict) else {}
        candidate_chat_id = origin.get("chat_id") or s.get("chat_id")
        candidate_thread_id = origin.get("thread_id") or s.get("thread_id")
        candidate_chat_type = origin.get("chat_type") or s.get("chat_type") or chat_type
        if str(candidate_chat_id) != str(chat_id):
            continue
        if str(candidate_chat_type) != str(chat_type):
            continue
        if thread_id is not None and str(candidate_thread_id) != str(thread_id):
            continue
        return sid
    return None


def find_session_id_by_user_id(sessions: list[dict], target_user_id: str) -> str | None:
    """Return the id of the first *active* session whose `user_id`
    matches `target_user_id`, else None (ORCH-R6B).

    Use this only for private DMs. In Telegram groups, Hermes stores
    `user_id` as the sender/participant id, not the group chat id, so group
    targeting must use `find_session_id_by_chat_id` instead. Comparison is
    string-based so int/str mismatches never silently fail.
    """
    for s in sessions:
        if str(s.get("user_id")) == str(target_user_id):
            sid = _active_session_id(s)
            if sid is not None:
                return sid
    return None


def summarize_sessions(sessions: list[dict]) -> list[dict]:
    """Compact identifying fields of each returned session, for diagnostics
    when a target match fails (ORCH-R6B).

    The exact `/api/sessions` shape varies by Hermes version, and the
    matchers rely on `session_key` / `origin` / `user_id`. When nothing
    matches, logging this summary reveals the real field names and values so
    the target config (or the matcher) can be corrected — without dumping
    full, possibly large, session payloads.
    """
    out: list[dict] = []
    for s in sessions:
        raw_origin = s.get("origin")
        origin: dict = raw_origin if isinstance(raw_origin, dict) else {}
        out.append(
            {
                "id": s.get("id") or s.get("session_id"),
                "session_key": s.get("session_key"),
                "user_id": s.get("user_id"),
                "chat_id": origin.get("chat_id") or s.get("chat_id"),
                "thread_id": origin.get("thread_id") or s.get("thread_id"),
                "ended_at": s.get("ended_at"),
            }
        )
    return out


def build_headers(
    *,
    token: str,
    session_key: str,
    session_id: str | None = None,
) -> dict[str, str]:
    """Return the Hermes-provider HTTP headers (ORCH-R67).

    `x-hermes-session-key` scopes the agent's *memory* (a stable
    per-channel identifier the deployment binds to a memory scope).
    `x-hermes-session-id`, when a live session was resolved
    (`find_session_id_by_chat_id` for groups or `find_session_id_by_user_id`
    for DMs), injects the turn into that specific agent session so voice and
    Telegram share the same live conversation. No `x-openclaw-*` headers are
    sent; `message_channel` is ignored by the Hermes Gateway.
    """
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "x-hermes-session-key": session_key,
    }
    if session_id:
        headers["x-hermes-session-id"] = session_id
    return headers


def build_body(
    *,
    voice_event: VoiceEvent,
    instruction: str,
) -> dict:
    """Return the Hermes-provider request body (ORCH-R68).

    `model` is always the literal ``"hermes-agent"`` — the Hermes API
    server selects the actual LLM server-side, so
    `backend_model_override` is not consumed by this provider.
    Content is `voice_event.text` followed by the shared
    `[VOICE_INTERCOM_INSTRUCTION:]` block (ORCH-R6A); no
    `[VOICE_INTERCOM_API]` prefix and no OpenClaw-specific
    tool-restriction addendum.
    """
    return {
        "model": HERMES_MODEL_NAME,
        "messages": [
            {
                "role": "user",
                "content": f"{voice_event.text}\n\n{instruction}",
            }
        ],
    }
