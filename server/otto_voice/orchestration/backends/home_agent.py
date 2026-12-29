"""Home-agent connector for the optional "home routing" path.

When the audio-understanding step decides a turn is a pure home-control
request, this connector talks to a second OpenAI-compatible agent endpoint
instead of the main gateway backend. It handles:

* session discovery / creation via GET {base_url}/api/sessions
* chat-completion calls via POST {base_url}/v1/chat/completions
* retry once when the server reports the session was not found
* parsing the reply through the same ``[VOICE_CONTINUE]`` marker semantics
  used by the main gateway connector.

The bearer key is supplied at construction time (it comes from the
OTTO_HOME_AGENT_KEY environment variable) and is never logged.
"""
from __future__ import annotations

import logging
import time
from datetime import UTC, datetime
from typing import Any

import aiohttp

from .audio_understanding import AudioUnderstanding
from .gateway.connector import (
    VOICE_CONTINUE_MARKER,
    GatewayError,
    GatewayReply,
    GatewayTimeout,
    http_error_detail,
)

log = logging.getLogger(__name__)


class _SessionNotFoundError(Exception):
    """Internal signal that the selected session no longer exists."""


class HomeAgentConnector:
    """OpenAI-compatible home agent client."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        model: str = "hermes-agent",
        timeout_ms: int = 15000,
        session_prefix: str = "voice-home-",
        session_idle_s: int = 7000,
        persona: str,
        pass_token: str = "PASS",
        conversation_enabled: bool = True,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._model = model
        self._timeout_ms = timeout_ms
        self._session_prefix = session_prefix
        self._session_idle_s = session_idle_s
        self._persona = persona
        self._pass_token = pass_token
        self._conversation_enabled = conversation_enabled

        # In-process session cache for listing-failure fallback.
        self._last_session_id: str | None = None
        self._last_session_at: float = 0.0

    async def submit(
        self,
        transcript: str,
        au: AudioUnderstanding,
        *,
        budget_ms: int | None = None,
    ) -> GatewayReply:
        """Send a voice turn to the home agent and return its speakable reply.

        `submit()` enforces the configured ``timeout_ms`` as a total budget
        across session listing and the chat-completion POST (including one
        retry). The listing call is capped at ``min(3.0s, total budget)``.
        """
        budget_s = (self._timeout_ms if budget_ms is None else budget_ms) / 1000.0
        start = time.monotonic()
        body = self._build_body(transcript, au)
        async with aiohttp.ClientSession() as session:
            session_id = await self._select_session_id(session, budget_s, start)
            return await self._post_with_retry(session, session_id, body, budget_s, start)

    def _build_body(self, transcript: str, au: AudioUnderstanding) -> dict[str, Any]:
        system = self._system_message()
        user = self._user_message(transcript, au)
        return {
            "model": self._model,
            "stream": False,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        }

    def _system_message(self) -> str:
        """Return the fixed system prompt (identical on every turn).

        The per-turn speaker/tone/scene metadata lives in the user message so
        this system message can be cached by the home agent / upstream LLM.
        """
        return (
            f"{self._persona}\n\n"
            f"If this request is not about the home, reply with exactly "
            f"{self._pass_token} and nothing else."
        )

    def _user_message(self, transcript: str, au: AudioUnderstanding) -> str:
        meta = (
            f"[speaker: {au.speaker or 'unknown'}, "
            f"tone: {au.tone or 'neutral'}, "
            f"scene: {au.scene or 'unknown'}]"
        )
        return f"{meta}\n{transcript}"

    def _remaining(self, budget_s: float, start: float) -> float:
        """Return seconds left in the total budget, or raise GatewayTimeout."""
        left = budget_s - (time.monotonic() - start)
        if left <= 0:
            raise GatewayTimeout("home agent budget exhausted")
        return left

    async def _select_session_id(
        self,
        session: aiohttp.ClientSession,
        budget_s: float,
        start: float,
    ) -> str:
        """Pick a live home-agent session, falling back to creation."""
        try:
            listing_timeout = min(3.0, self._remaining(budget_s, start))
            sessions = await self._list_sessions(session, listing_timeout)
            chosen = self._choose_session_id(sessions)
            if chosen:
                self._mark_session(chosen)
                return chosen
        except TimeoutError as e:
            log.warning("home agent session listing timed out: %s", e)
        except Exception as e:
            log.warning("home agent session listing failed: %s", e)

        now = time.time()
        if (
            self._last_session_id
            and now - self._last_session_at < self._session_idle_s
        ):
            return self._last_session_id

        new_id = self._new_session_id()
        self._mark_session(new_id)
        return new_id

    async def _list_sessions(
        self,
        session: aiohttp.ClientSession,
        timeout_s: float,
    ) -> list[dict]:
        url = f"{self._base_url}/api/sessions?limit=50"
        client_timeout = aiohttp.ClientTimeout(total=timeout_s)
        async with session.get(
            url,
            headers={"Authorization": f"Bearer {self._api_key}"},
            timeout=client_timeout,
        ) as resp:
            if resp.status >= 400:
                raise aiohttp.ClientResponseError(
                    resp.request_info,
                    resp.history,
                    status=resp.status,
                    message=await resp.text(),
                )
            payload = await resp.json()
        sessions = payload.get("data")
        if sessions is None:
            sessions = payload.get("sessions")
        return sessions or []

    def _choose_session_id(self, sessions: list[dict]) -> str | None:
        """Return the newest still-live session whose id matches the prefix."""
        now = time.time()
        cutoff = now - self._session_idle_s
        matches: list[tuple[float, str]] = []
        for s in sessions:
            if not isinstance(s, dict):
                continue
            sid = s.get("id")
            if not isinstance(sid, str):
                sid = str(sid) if sid is not None else None
            if not sid or not sid.startswith(self._session_prefix):
                continue
            if s.get("ended_at"):
                continue
            last_active = s.get("last_active")
            try:
                last_active_f = float(last_active) if last_active is not None else 0.0
            except (TypeError, ValueError):
                continue
            if last_active_f >= cutoff:
                matches.append((last_active_f, sid))
        if not matches:
            return None
        return max(matches, key=lambda item: item[0])[1]

    def _new_session_id(self) -> str:
        now = datetime.now(UTC)
        return f"{self._session_prefix}{now.strftime('%Y%m%d-%H%M%S')}"

    def _mark_session(self, session_id: str) -> None:
        self._last_session_id = session_id
        self._last_session_at = time.time()

    async def _post_with_retry(
        self,
        session: aiohttp.ClientSession,
        session_id: str,
        body: dict[str, Any],
        budget_s: float,
        start: float,
    ) -> GatewayReply:
        try:
            return await self._post_once(
                session, session_id, body, self._remaining(budget_s, start)
            )
        except _SessionNotFoundError:
            log.info(
                "home agent session %s not found; "
                "creating a new session and retrying once",
                session_id,
            )
            new_session_id = self._new_session_id()
            return await self._post_once(
                session, new_session_id, body, self._remaining(budget_s, start)
            )

    async def _post_once(
        self,
        session: aiohttp.ClientSession,
        session_id: str,
        body: dict[str, Any],
        timeout_s: float,
    ) -> GatewayReply:
        url = f"{self._base_url}/v1/chat/completions"
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
            "X-Hermes-Session-Id": session_id,
        }
        client_timeout = aiohttp.ClientTimeout(total=timeout_s)
        try:
            async with session.post(
                url,
                headers=headers,
                json=body,
                timeout=client_timeout,
            ) as resp:
                body_text = await resp.text()
                if resp.status >= 400:
                    detail = http_error_detail(resp.status, body_text)
                    if self._is_session_not_found(resp.status, detail):
                        raise _SessionNotFoundError()
                    if resp.status in (401, 403):
                        raise GatewayError("AUTH", detail)
                    raise GatewayError(f"HTTP_{resp.status}", detail)
                payload = await resp.json()
                return self._parse_response(payload)
        except TimeoutError as e:
            raise GatewayTimeout("home agent timeout") from e
        except aiohttp.ClientError as e:
            raise GatewayError("TRANSPORT", str(e)) from e

    def _is_session_not_found(self, status: int, detail: str) -> bool:
        """True for HTTP 404 or an OpenAI-style session-not-found error."""
        if status == 404:
            return True
        lowered = detail.lower()
        if "session" not in lowered:
            return False
        return any(
            marker in lowered
            for marker in (
                "not found",
                "not_found",
                "does not exist",
                "does_not_exist",
            )
        )

    def _parse_response(self, payload: dict) -> GatewayReply:
        try:
            reply = payload["choices"][0]["message"]["content"]
            if not isinstance(reply, str):
                raise TypeError("choices[0].message.content not string")
            marker_seen = VOICE_CONTINUE_MARKER in reply
            if marker_seen:
                reply = reply.replace(VOICE_CONTINUE_MARKER, "")
            reply = reply.strip()
            if "NO_REPLY" in reply:
                marker_seen = False
            if marker_seen and not reply:
                marker_seen = False
                reply = "NO_REPLY"
            conversation_continue = marker_seen and self._conversation_enabled
            return GatewayReply(
                text=reply, conversation_continue=conversation_continue
            )
        except (KeyError, TypeError, IndexError) as e:
            raise GatewayError("BAD_RESPONSE", str(e)) from e
