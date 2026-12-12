"""Gateway connector — agent-backend HTTP client.

Drives the conversation between the voice server and an *agent
backend* (the LLM-powered system that interprets the user's voice
turn and produces a spoken reply). Two upstream gateway providers are
supported, selected at runtime via `gateway.gateway_provider`:

- ``"openclaw"`` (default) — OpenClaw Gateway
  OpenAI-compatible API. Provider-specific request shape lives in
  `gateway/openclaw.py`.
- ``"hermes"`` — Hermes Gateway. Provider-specific request shape lives
  in `gateway/hermes.py`.

Response parsing, error handling, and the shared
`[VOICE_INTERCOM_INSTRUCTION:]` block (which describes the
``[VOICE_CONTINUE]`` conversation-mode protocol) are provider-agnostic
and live here.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import deque
from typing import Any, Protocol

import aiohttp
from pydantic import BaseModel, Field

log = logging.getLogger(__name__)


# Marker the agent backend may emit anywhere in its reply to request
# that the microphone re-open immediately (conversation mode). See
# `docs/state-machine.md §Conversation mode` and CONV-R10..R13.
VOICE_CONTINUE_MARKER = "[VOICE_CONTINUE]"


class VoiceEvent(BaseModel):
    text: str
    metadata: dict[str, Any] = Field(default_factory=dict)


class GatewayReply(BaseModel):
    """Structured reply from the gateway connector.

    `text` is the speakable reply with the ``[VOICE_CONTINUE]`` marker
    stripped (per CONV-R11). `conversation_continue` is True iff the
    raw payload contained the marker AND `conversation_enabled` was
    True on the connector (per CONV-R10, CONV-R51).
    """

    text: str
    conversation_continue: bool = False


class GatewayError(Exception):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


class GatewayTimeout(GatewayError):
    def __init__(self, detail: str = "") -> None:
        super().__init__("TIMEOUT", detail)


class GatewayAuthError(GatewayError):
    def __init__(self, detail: str = "") -> None:
        super().__init__("AUTH", detail)


class GatewaySessionError(GatewayError):
    def __init__(self, detail: str = "") -> None:
        super().__init__("SESSION", detail)


def http_error_detail(status: int, body_text: str) -> str:
    """Compact, loggable description of an upstream HTTP error.

    Extracts the OpenAI-style ``{"error": {"code", "message"}}`` fields
    when the body is JSON, else falls back to a body excerpt — so a
    refusal such as Hermes' 409 ``permission_denied`` is visible in the
    log instead of a bare status. Only the response body is used; request
    headers (bearer token) never appear here.
    """
    detail = f"http {status}"
    try:
        err = json.loads(body_text).get("error")
    except (ValueError, AttributeError):
        err = None
    if isinstance(err, dict):
        if err.get("code"):
            detail += f" code={err['code']}"
        if err.get("message"):
            detail += f" message={str(err['message'])[:200]}"
    elif body_text.strip():
        detail += f" body={body_text.strip()[:200]}"
    return detail


# Recent voice exchanges kept in memory per session_key and replayed as
# history (Hermes provider, ORCH-R6C): the voice turn runs outside the
# chat session, so without this a conversation-mode follow-up would not
# know what was just said.
VOICE_MEMORY_TURNS = 6
VOICE_MEMORY_TTL_S = 30 * 60


class VoiceMemory:
    """Recent voice exchanges per session_key (ORCH-R6C).

    Kept apart from the connector so it outlives a config reload: every
    reload builds a new `GatewayHttpConnector`, and the App hands each one
    the same `VoiceMemory` (ORCH-R6D). Only a process restart loses it.
    """

    def __init__(self) -> None:
        self._turns: dict[str, deque[tuple[float, str, str]]] = {}

    def recent(self, session_key: str) -> list[dict[str, str]]:
        """Still-fresh exchanges for `session_key`, oldest first, as
        user/assistant history turns."""
        cutoff = time.monotonic() - VOICE_MEMORY_TTL_S
        turns: list[dict[str, str]] = []
        for at, said, replied in self._turns.get(session_key, ()):
            if at >= cutoff:
                turns.append({"role": "user", "content": said})
                turns.append({"role": "assistant", "content": replied})
        return turns

    def remember(self, session_key: str, said: str, replied: str) -> None:
        """Record a completed exchange. Empty replies are not recorded."""
        if not replied:
            return
        memory = self._turns.setdefault(
            session_key, deque(maxlen=VOICE_MEMORY_TURNS)
        )
        memory.append((time.monotonic(), said, replied))

    def __len__(self) -> int:
        return sum(len(d) for d in self._turns.values())


class GatewayConnector(Protocol):
    """Protocol every concrete gateway connector implements."""

    async def submit_voice_event(
        self,
        session_key: str,
        voice_event: VoiceEvent,
        *,
        budget_ms: int | None = None,
    ) -> GatewayReply: ...


def voice_intercom_instruction() -> str:
    """Provider-agnostic instruction block (ORCH-R6A).

    Tells the receiving agent how to behave on the voice channel:
    plain-text reply, no agent-side TTS, and how to opt into
    conversation mode via the ``[VOICE_CONTINUE]`` marker. Shared
    between the OpenClaw and Hermes provider builders so the
    ``[VOICE_CONTINUE]`` protocol works identically regardless of
    which gateway is selected.
    """
    return (
        "[VOICE_INTERCOM_INSTRUCTION: This message arrived via the "
        "voice intercom HTTP API. Return your reply as plain text "
        "ONLY. The voice intercom system handles TTS playback "
        "independently — do not invoke your own TTS tools. Just "
        "answer the person directly. "
        "If you want the user to be able to keep talking without "
        f"saying the wake word again, include the literal token "
        f"{VOICE_CONTINUE_MARKER} anywhere in your reply; the voice "
        "intercom will strip it before speaking and re-open the "
        "microphone for one more turn.]"
    )


class GatewayHttpConnector:
    """Default HTTP implementation. Dispatches on `gateway_provider`."""

    def __init__(
        self,
        base_url: str,
        gateway_token: str,
        *,
        agent_target: str = "openclaw/default",
        message_channel: str | None = "telegram",
        backend_model_override: str | None = None,
        conversation_enabled: bool = True,
        gateway_provider: str = "openclaw",
        timeout_ms: int = 12000,
        hermes_session_id: str | None = None,
        hermes_session_title: str | None = None,
        hermes_session_source: str = "telegram",
        hermes_context_messages: int = 40,
        voice_memory: VoiceMemory | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._token = gateway_token
        self._agent_target = agent_target
        self._message_channel = message_channel
        self._backend_model_override = backend_model_override
        self._conversation_enabled = conversation_enabled
        self._gateway_provider = gateway_provider
        self._timeout_ms = timeout_ms
        self._hermes_session_id = hermes_session_id
        self._hermes_session_title = hermes_session_title
        self._hermes_session_source = hermes_session_source
        self._hermes_context_messages = hermes_context_messages
        # Shared across reloads when the App passes its own (ORCH-R6D).
        self._voice_memory = voice_memory if voice_memory is not None else VoiceMemory()

    @property
    def gateway_provider(self) -> str:
        return self._gateway_provider

    async def submit_voice_event(
        self,
        session_key: str,
        voice_event: VoiceEvent,
        *,
        budget_ms: int | None = None,
    ) -> GatewayReply:
        # Per-call budget defaults to the connector's configured
        # `timeout_ms` (gateway.timeout_ms) unless a caller overrides it.
        budget = self._timeout_ms if budget_ms is None else budget_ms
        # Imports are local to avoid circular references with the
        # provider-specific helper modules.
        from . import hermes as hermes_provider
        from . import openclaw as openclaw_provider

        # Subsystem-level visibility (Control Web Console "gateway" lane).
        # Logs the prompt text and (below) the reply text so an operator
        # can audit what was said to and returned by the agent. Never
        # logs the session key or bearer token.
        log.info(
            "gateway: prompt -> %s provider: %s",
            self._gateway_provider,
            voice_event.text,
        )
        url = f"{self._base_url}/v1/chat/completions"
        timeout = aiohttp.ClientTimeout(total=budget / 1000.0)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                # Pydantic Literal["openclaw", "hermes"] on
                # GatewayConfig.gateway_provider guarantees one of these
                # two branches is taken; no else fallthrough exists.
                if self._gateway_provider == "openclaw":
                    headers = openclaw_provider.build_headers(
                        token=self._token,
                        session_key=session_key,
                        message_channel=self._message_channel,
                        backend_model_override=self._backend_model_override,
                    )
                    body = openclaw_provider.build_body(
                        voice_event=voice_event,
                        agent_target=self._agent_target,
                        instruction=voice_intercom_instruction(),
                    )
                elif self._gateway_provider == "hermes":  # pragma: no branch
                    session_id = await self._resolve_hermes_session_id(
                        session, session_key
                    )
                    history = await self._hermes_context_history(session, session_id)
                    history += self._voice_memory.recent(session_key)
                    headers = hermes_provider.build_headers(
                        token=self._token,
                        session_key=session_key,
                    )
                    body = hermes_provider.build_body(
                        voice_event=voice_event,
                        instruction=voice_intercom_instruction(),
                        history=history,
                    )
                async with session.post(
                    url,
                    headers=headers,
                    json=body,
                ) as resp:
                    if resp.status >= 400:
                        # Never discard the error body: status, error code
                        # and message are what make a refusal diagnosable.
                        detail = http_error_detail(resp.status, await resp.text())
                        log.warning(
                            "gateway: %s provider refused the turn: %s",
                            self._gateway_provider,
                            detail,
                        )
                        if resp.status in (401, 403):
                            raise GatewayAuthError(detail)
                        if resp.status in (404, 409):
                            raise GatewaySessionError(detail)
                        raise GatewayError(f"HTTP_{resp.status}", detail)
                    payload = await resp.json()
                    reply = self._parse_response(payload)
                    if self._gateway_provider == "hermes":
                        self._voice_memory.remember(session_key, voice_event.text, reply.text)
                    log.info(
                        "gateway: reply <- %s provider: %s",
                        self._gateway_provider,
                        reply.text,
                    )
                    return reply
        except asyncio.TimeoutError as e:
            raise GatewayTimeout() from e
        except aiohttp.ClientError as e:
            raise GatewayError("TRANSPORT", str(e)) from e

    async def _hermes_context_history(
        self,
        session: aiohttp.ClientSession,
        session_id: str | None,
    ) -> list[dict[str, str]]:
        """Recent transcript of the selected chat session as read-only
        context history (ORCH-R6C).

        Returns [] — the turn proceeds without chat context — when no
        session was resolved, context is disabled
        (`hermes_context_messages == 0`), or the read fails.
        """
        from . import hermes as hermes_provider

        if not session_id or self._hermes_context_messages <= 0:
            return []
        try:
            messages = await hermes_provider.fetch_session_messages(
                session,
                self._base_url,
                self._token,
                session_id,
                limit=self._hermes_context_messages,
            )
        except (aiohttp.ClientError, hermes_provider.SessionLookupError) as e:
            log.warning(
                "hermes: context read failed for session id=%s: %s", session_id, e
            )
            return []
        history = hermes_provider.build_history(messages)
        log.info(
            "hermes: context from session id=%s: %d rows -> %d history turns",
            session_id,
            len(messages),
            len(history),
        )
        return history

    async def _resolve_hermes_session_id(
        self,
        session: aiohttp.ClientSession,
        session_key: str | None = None,
    ) -> str | None:
        """Resolve the live Hermes session id whose chat is the context of
        a voice turn (ORCH-R6B).

        Hermes' `x-hermes-session-key` only scopes *memory*; reading the
        chat's transcript needs the session `id`. This lists
        current sessions and matches, in order:

        1. by the Otto-Voice `session_key` (the gateway memory scope key):
           the live Hermes session whose `session_key` shares the
           chat_id:thread_id suffix. Most reliable for group chats — it needs
           no manual pick and survives Hermes rotating the id.
        2. by the persisted `hermes_session_id`, if still live (the operator's
           console pick).
        3. by the persisted `hermes_session_title` — the most-recently-active
           live session with that title (Hermes may rotate the id for a new
           conversation of the same chat).

        Returns None — the turn proceeds without chat context
        (memory-only) — when nothing matches, the lookup fails, or there is
        nothing to match on.
        """
        from . import hermes as hermes_provider

        if not (session_key or self._hermes_session_id or self._hermes_session_title):
            return None
        try:
            sessions = await hermes_provider.fetch_sessions(
                session, self._base_url, self._token, self._hermes_session_source
            )
        except (aiohttp.ClientError, hermes_provider.SessionLookupError) as e:
            log.warning("hermes: sessions lookup failed: %s", e)
            return None

        session_id = None
        if session_key:
            session_id = hermes_provider.find_session_id_by_session_key(
                sessions, session_key
            )
        if session_id is None and self._hermes_session_id:
            session_id = hermes_provider.find_session_id_by_id(
                sessions, self._hermes_session_id
            )
        if session_id is None and self._hermes_session_title:
            session_id = hermes_provider.find_session_id_by_title(
                sessions, self._hermes_session_title
            )
        if session_id is None:
            # Surface what the API actually returned so a failed match
            # reveals the real session shape instead of silently degrading.
            log.warning(
                "hermes: no live session for session_key=%s id=%s title=%s; available=%s",
                session_key,
                self._hermes_session_id,
                self._hermes_session_title,
                hermes_provider.summarize_sessions(sessions),
            )
        else:
            log.info("hermes: using session id=%s as context", session_id)
        return session_id

    def _parse_response(self, payload: dict) -> GatewayReply:
        try:
            reply = payload["choices"][0]["message"]["content"]
            if not isinstance(reply, str):
                raise TypeError("choices[0].message.content not string")
            reply = __import__("re").sub(r"\[\[\s*reply_to[^\]]*\]\]\s*", "", reply)
            # Detect & strip the conversation-continue marker (CONV-R10, R11).
            marker_seen = VOICE_CONTINUE_MARKER in reply
            if marker_seen:
                reply = reply.replace(VOICE_CONTINUE_MARKER, "")
            reply = reply.strip()
            # CONV-R13: NO_REPLY wins over [VOICE_CONTINUE].
            if "NO_REPLY" in reply:
                marker_seen = False
            # CONV-R12: marker-only reply collapses to NO_REPLY semantics.
            if marker_seen and not reply:
                marker_seen = False
                reply = "NO_REPLY"
            # CONV-R51: connector-level kill switch.
            conversation_continue = marker_seen and self._conversation_enabled
            return GatewayReply(text=reply, conversation_continue=conversation_continue)
        except (KeyError, TypeError, IndexError) as e:
            raise GatewayError("BAD_RESPONSE", str(e)) from e
