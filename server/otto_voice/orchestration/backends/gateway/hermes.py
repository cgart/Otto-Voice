"""Hermes provider — request shape for the Hermes Gateway.

Implements ORCH-R67 / ORCH-R68. The Hermes Gateway is also
OpenAI-compatible but has a simpler header surface and no
`[VOICE_INTERCOM_API]` envelope: just bearer auth, the session
routing headers, and a body whose ``model`` is the cosmetic
``"hermes-agent"`` identifier (the actual LLM is configured
server-side on the Hermes deployment).
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from .connector import VoiceEvent

if TYPE_CHECKING:  # pragma: no cover
    import aiohttp

# The Hermes API server treats the body `model` as a cosmetic
# identifier; the real LLM is selected in the deployment's
# config.yaml. "hermes-agent" is the documented default name.
HERMES_MODEL_NAME = "hermes-agent"


class SessionLookupError(Exception):
    """Raised when `GET /api/sessions` returns a non-2xx status."""


def sessions_url(base_url: str, source: str, *, limit: int = 50) -> str:
    """URL for listing Hermes sessions (ORCH-R6B).

    `GET {base_url}/api/sessions?source=telegram&limit=50`. The API-server
    documents the `data` envelope; some surfaces return `sessions` instead,
    so `parse_sessions` accepts both.
    """
    return f"{base_url}/api/sessions?source={source}&limit={limit}"


def parse_sessions(payload: dict) -> list[dict]:
    """Extract the session list from a `GET /api/sessions` response.

    The API server wraps it in `{"object": "list", "data": [...]}`; other
    surfaces use `{"sessions": [...]}`. Accept either.
    """
    sessions = payload.get("data")
    if sessions is None:
        sessions = payload.get("sessions")
    return sessions or []


async def fetch_sessions(
    http: "aiohttp.ClientSession",
    base_url: str,
    token: str,
    source: str,
    *,
    limit: int = 50,
) -> list[dict]:
    """List Hermes sessions via `GET /api/sessions` (ORCH-R6B).

    Shared by the connector's per-turn resolve and the console session
    picker. Raises `SessionLookupError` on a non-2xx status; transport
    errors propagate as `aiohttp.ClientError` for the caller to handle.
    """
    url = sessions_url(base_url.rstrip("/"), source, limit=limit)
    async with http.get(url, headers={"Authorization": f"Bearer {token}"}) as resp:
        if resp.status >= 400:
            raise SessionLookupError(f"HTTP {resp.status}")
        payload = await resp.json()
    return parse_sessions(payload)


def _active_session_id(session: dict) -> str | None:
    """The session `id` as a string if the session is live (no `ended_at`),
    else None."""
    if session.get("ended_at"):
        return None
    sid = session.get("id")
    return str(sid) if sid is not None else None


def find_session_id_by_id(sessions: list[dict], target_id: str) -> str | None:
    """Return `target_id` if it names a live session in the list, else None.

    The session `id` is the stable identifier the operator picked from the
    console dropdown; this confirms it is still present and not ended.
    """
    for s in sessions:
        if str(s.get("id")) == str(target_id):
            return _active_session_id(s)
    return None


def find_session_id_by_title(sessions: list[dict], target_title: str) -> str | None:
    """Return the id of the most-recently-active live session whose `title`
    matches `target_title`, else None.

    Fallback used when the persisted session `id` is gone (Hermes rotated it,
    e.g. a new conversation): the human-readable title is the stable handle on
    "the same chat", and `last_active` disambiguates if several share a title.
    """
    matches = [
        s for s in sessions
        if str(s.get("title")) == str(target_title) and _active_session_id(s)
    ]
    if not matches:
        return None
    best = max(matches, key=lambda s: str(s.get("last_active") or ""))
    return _active_session_id(best)


def find_session_id_by_session_key(
    sessions: list[dict], session_key: str
) -> str | None:
    """Return the id of the most-recently-active live session whose Hermes
    `session_key` ends with the chat_id:thread_id suffix extracted from the
    Otto-Voice `session_key`, else None.

    Otto-Voice session_key: ``telegram:-1001234567890:1``
    Hermes session_key:     ``agent:main:telegram:group:-1001234567890:1``

    The two share the chat_id and thread_id but differ in prefix and the
    Otto-Voice key omits the chat_type (``group``). We match on the portion of
    the Otto-Voice key after its first ``:`` (here ``-1001234567890:1``): the
    Hermes session_key must end with that suffix. This is robust to chat_type
    differences (group/supergroup/forum) and prefix differences, so it
    resolves the live group session without the operator picking one by hand.
    `last_active` disambiguates if several live sessions share the suffix.
    """
    suffix = session_key.split(":", 1)[1] if ":" in session_key else session_key
    if not suffix:
        return None
    matches = [
        s for s in sessions
        if str(s.get("session_key") or "").endswith(suffix) and _active_session_id(s)
    ]
    if not matches:
        return None
    best = max(matches, key=lambda s: str(s.get("last_active") or ""))
    return _active_session_id(best)


def session_options(sessions: list[dict]) -> list[dict]:
    """Dropdown options for the console session picker (ORCH-R6B).

    One entry per *live* session, most-recently-active first (so the
    current conversation is at the top): `id` (the value persisted as
    `hermes_session_id`), `title` (persisted alongside as
    `hermes_session_title` for the rotation fallback), a human-readable
    `label` falling back to preview/user_id/id when the title is blank,
    and `user_id` + `last_active` + `session_key` for disambiguation.

    These are per-conversation *sessions* (the manual-pick fallback). When
    Hermes exposes `session_key`, the connector usually resolves the live
    session automatically from `gateway.session_key` (ORCH-R6B), so the
    picker is only needed when that key isn't a Telegram chat key.
    """
    out: list[dict] = []
    for s in sessions:
        sid = _active_session_id(s)
        if sid is None:
            continue
        title = s.get("title")
        label = title or s.get("preview") or s.get("user_id") or sid
        out.append(
            {
                "id": sid,
                "title": title,
                "label": str(label),
                "user_id": s.get("user_id"),
                "last_active": s.get("last_active"),
                "session_key": s.get("session_key"),
            }
        )
    out.sort(key=lambda o: str(o["last_active"] or ""), reverse=True)
    return out


def summarize_sessions(sessions: list[dict]) -> list[dict]:
    """Compact identifying fields of each returned session, for diagnostics
    when a target match fails (ORCH-R6B).

    When neither the persisted id nor title matches, logging this summary
    reveals what `/api/sessions` actually returned — without dumping full,
    possibly large, session payloads.
    """
    return [
        {
            "id": s.get("id"),
            "title": s.get("title"),
            "session_key": s.get("session_key"),
            "user_id": s.get("user_id"),
            "last_active": s.get("last_active"),
            "ended_at": s.get("ended_at"),
        }
        for s in sessions
    ]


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
    (`find_session_id_by_id`, falling back to `find_session_id_by_title`),
    injects the turn into that specific agent session so voice and Telegram
    share the same live conversation. No `x-openclaw-*` headers are sent;
    `message_channel` is ignored by the Hermes Gateway.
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
