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

    `GET {base_url}/api/sessions?source=telegram&limit=20`. The endpoint
    does not support a `user_id` filter, so the caller matches the chat
    id client-side (see `find_session_id`).
    """
    return f"{base_url}/api/sessions?source={source}&limit={limit}"


def find_session_id(sessions: list[dict], target_user_id: str) -> str | None:
    """Return the id of the first *active* session whose `user_id`
    matches `target_user_id`, else None (ORCH-R6B).

    In the Hermes sessions payload `user_id` is the Telegram chat id and
    `ended_at` is null for live sessions. Comparison is string-based so an
    int/str chat id mismatch never silently fails.
    """
    for s in sessions:
        if str(s.get("user_id")) == str(target_user_id) and not s.get("ended_at"):
            sid = s.get("id")
            return str(sid) if sid is not None else None
    return None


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
    (`find_session_id`), injects the turn into that specific agent
    session so voice and Telegram share the same live conversation. No
    `x-openclaw-*` headers are sent; `message_channel` is ignored by the
    Hermes Gateway.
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
