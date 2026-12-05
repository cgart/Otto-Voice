"""Hermes provider — request shape for the Hermes Gateway.

Implements ORCH-R67 / ORCH-R68. The Hermes Gateway is also
OpenAI-compatible but has a simpler header surface and no
`[VOICE_INTERCOM_API]` envelope: just bearer auth, the memory-scope
header, and a body whose ``model`` is the cosmetic
``"hermes-agent"`` identifier (the actual LLM is configured
server-side on the Hermes deployment).

The selected chat session (e.g. the family Telegram group) is used as
**read-only context** (ORCH-R6B / ORCH-R6C): its recent transcript is
read with ``GET /api/sessions/{id}/messages`` and sent as the
``messages`` history of the voice turn. The turn itself runs in the API
server's own session, so the reply comes back to Otto only and is never
posted into the chat. (Since Hermes v0.23.6 the API server refuses
``x-hermes-session-id`` for a session another surface owns with
HTTP 409 ``permission_denied``, and a ``prompt.submit`` over the gateway
WebSocket delivers the reply into the chat itself.)
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from .connector import VoiceEvent, http_error_detail

if TYPE_CHECKING:  # pragma: no cover
    import aiohttp

# The Hermes API server treats the body `model` as a cosmetic
# identifier; the real LLM is selected in the deployment's
# config.yaml. "hermes-agent" is the documented default name.
HERMES_MODEL_NAME = "hermes-agent"


class SessionLookupError(Exception):
    """Raised when `GET /api/sessions` or `GET /api/sessions/{id}/messages`
    returns a non-2xx status. The message carries the status plus the
    upstream error code/message (never a token)."""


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
            raise SessionLookupError(http_error_detail(resp.status, await resp.text()))
        payload = await resp.json()
    return parse_sessions(payload)


def session_messages_url(base_url: str, session_id: str, *, limit: int) -> str:
    """URL for the newest `limit` messages of a session (ORCH-R6C).

    `inline_images=false` keeps image attachments as `[image]`
    placeholders so the transcript stays small.
    """
    return (
        f"{base_url}/api/sessions/{quote(session_id, safe='')}/messages"
        f"?limit={limit}&order=latest&inline_images=false"
    )


async def fetch_session_messages(
    http: "aiohttp.ClientSession",
    base_url: str,
    token: str,
    session_id: str,
    *,
    limit: int,
) -> list[dict]:
    """Read the newest `limit` transcript rows of a session via
    `GET /api/sessions/{id}/messages` (ORCH-R6C). Read-only: nothing is
    written to, or delivered into, that session.

    Raises `SessionLookupError` on a non-2xx status; transport errors
    propagate as `aiohttp.ClientError`.
    """
    url = session_messages_url(base_url.rstrip("/"), session_id, limit=limit)
    async with http.get(url, headers={"Authorization": f"Bearer {token}"}) as resp:
        if resp.status >= 400:
            raise SessionLookupError(http_error_detail(resp.status, await resp.text()))
        payload = await resp.json()
    return payload.get("data") or []


def _message_text(content: Any) -> str:
    """Plain text of a transcript row's `content` (a string, or a list of
    multimodal parts of which only the text parts are kept)."""
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = [
            str(p.get("text") or "") for p in content
            if isinstance(p, dict) and p.get("type") in ("text", "input_text", "output_text")
        ]
        return "\n".join(t.strip() for t in parts if t.strip())
    return ""


def build_history(messages: list[dict]) -> list[dict[str, str]]:
    """Turn transcript rows into OpenAI `messages` history (ORCH-R6C).

    Keeps only `user` / `assistant` rows that carry visible text: tool
    calls, tool results, hidden/display-only rows (`display_kind`) and
    empty rows are dropped. Rows are ordered oldest-first by `timestamp`
    when every row has one, and consecutive rows of the same role are
    merged so the history alternates cleanly.
    """
    rows = [m for m in messages if isinstance(m, dict)]
    stamps = [m.get("timestamp") for m in rows]
    if rows and all(isinstance(t, (int, float)) for t in stamps):
        rows = sorted(rows, key=lambda m: m["timestamp"])
    turns: list[dict[str, str]] = []
    for m in rows:
        role = m.get("role")
        if role not in ("user", "assistant") or m.get("display_kind"):
            continue
        text = _message_text(m.get("content"))
        if text:
            turns.append({"role": role, "content": text})
    return merge_roles(turns)


def merge_roles(turns: list[dict[str, str]]) -> list[dict[str, str]]:
    """Merge consecutive turns of the same role (newline-joined) so the
    history strictly alternates user/assistant."""
    merged: list[dict[str, str]] = []
    for t in turns:
        if merged and merged[-1]["role"] == t["role"]:
            merged[-1]["content"] += "\n" + t["content"]
        else:
            merged.append(dict(t))
    return merged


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
) -> dict[str, str]:
    """Return the Hermes-provider HTTP headers (ORCH-R67).

    `x-hermes-session-key` scopes the agent's *memory* (a stable
    per-channel identifier the deployment binds to a memory scope).
    `x-hermes-session-id` is deliberately NOT sent: the selected chat
    session is owned by its messaging surface, and Hermes refuses to bind
    it from the API server (HTTP 409 `permission_denied`). Its context is
    supplied as body history instead (ORCH-R6C). No `x-openclaw-*`
    headers are sent; `message_channel` is ignored by the Hermes Gateway.
    """
    return {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "x-hermes-session-key": session_key,
    }


def build_body(
    *,
    voice_event: VoiceEvent,
    instruction: str,
    history: list[dict[str, str]] | None = None,
) -> dict:
    """Return the Hermes-provider request body (ORCH-R68).

    `model` is always the literal ``"hermes-agent"`` — the Hermes API
    server selects the actual LLM server-side, so
    `backend_model_override` is not consumed by this provider.
    `messages` is the optional context `history` (ORCH-R6C) followed by
    the voice turn: `voice_event.text` plus the shared
    `[VOICE_INTERCOM_INSTRUCTION:]` block (ORCH-R6A); no
    `[VOICE_INTERCOM_API]` prefix and no OpenClaw-specific
    tool-restriction addendum. The voice turn is always the last
    message and always ends with `voice_event.text` + instruction.
    """
    turns = merge_roles(history or [])
    # Strict alternation for every upstream LLM: the history starts with a
    # user turn, and a trailing user turn (chat lines nobody answered yet)
    # is folded into the voice turn rather than sent as a second user row.
    while turns and turns[0]["role"] != "user":
        turns.pop(0)
    content = f"{voice_event.text}\n\n{instruction}"
    if turns and turns[-1]["role"] == "user":
        content = f"{turns.pop()['content']}\n\n{content}"
    return {
        "model": HERMES_MODEL_NAME,
        "messages": [*turns, {"role": "user", "content": content}],
    }
