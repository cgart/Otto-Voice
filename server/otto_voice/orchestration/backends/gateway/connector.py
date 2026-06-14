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
import logging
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
        hermes_target_chat_id: str | None = None,
        hermes_target_thread_id: str | None = None,
        hermes_target_user_id: str | None = None,
        hermes_session_source: str = "telegram",
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._token = gateway_token
        self._agent_target = agent_target
        self._message_channel = message_channel
        self._backend_model_override = backend_model_override
        self._conversation_enabled = conversation_enabled
        self._gateway_provider = gateway_provider
        self._timeout_ms = timeout_ms
        self._hermes_target_chat_id = hermes_target_chat_id
        self._hermes_target_thread_id = hermes_target_thread_id
        self._hermes_target_user_id = hermes_target_user_id
        self._hermes_session_source = hermes_session_source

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
                    session_id = await self._resolve_hermes_session_id(session)
                    headers = hermes_provider.build_headers(
                        token=self._token,
                        session_key=session_key,
                        session_id=session_id,
                    )
                    body = hermes_provider.build_body(
                        voice_event=voice_event,
                        instruction=voice_intercom_instruction(),
                    )
                async with session.post(
                    url,
                    headers=headers,
                    json=body,
                ) as resp:
                    if resp.status in (401, 403):
                        raise GatewayAuthError(f"http {resp.status}")
                    if resp.status in (404, 409):
                        raise GatewaySessionError(f"http {resp.status}")
                    if resp.status >= 400:
                        text = await resp.text()
                        raise GatewayError(f"HTTP_{resp.status}", text[:300])
                    payload = await resp.json()
                    reply = self._parse_response(payload)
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

    async def _resolve_hermes_session_id(self, session: aiohttp.ClientSession) -> str | None:
        """Resolve the live Hermes session id for the configured target
        Telegram chat/DM (ORCH-R6B).

        Hermes' `x-hermes-session-key` only scopes *memory*; injecting a
        turn into the live agent session needs the rotating session id.
        This lists active sessions and matches client-side. For Telegram
        groups/topics, match by the Hermes gateway session key derived
        from chat id + optional thread id; for private DMs, match by
        `user_id`. Returns None — and the turn proceeds without session
        injection (memory-only) — when no target is configured, the
        lookup fails, or no active session matches.
        """
        from . import hermes as hermes_provider

        if not self._hermes_target_chat_id and not self._hermes_target_user_id:
            return None
        url = hermes_provider.sessions_url(self._base_url, self._hermes_session_source)
        try:
            async with session.get(
                url, headers={"Authorization": f"Bearer {self._token}"}
            ) as resp:
                if resp.status >= 400:
                    log.warning("hermes: sessions lookup HTTP %s", resp.status)
                    return None
                payload = await resp.json()
        except aiohttp.ClientError as e:
            log.warning("hermes: sessions lookup failed: %s", e)
            return None

        sessions = payload.get("sessions") or payload.get("data") or []
        if self._hermes_target_chat_id:
            session_id = hermes_provider.find_session_id_by_chat_id(
                sessions,
                platform=self._hermes_session_source,
                chat_id=self._hermes_target_chat_id,
                thread_id=self._hermes_target_thread_id,
            )
            target_label = f"chat_id={self._hermes_target_chat_id}"
            if self._hermes_target_thread_id:
                target_label += f" thread_id={self._hermes_target_thread_id}"
        else:
            session_id = hermes_provider.find_session_id_by_user_id(
                sessions, self._hermes_target_user_id or ""
            )
            target_label = f"user_id={self._hermes_target_user_id}"
        if session_id is None:
            # Surface what the API actually returned so a failed match
            # reveals the real session shape (key format / origin fields)
            # instead of silently degrading on a wrong assumption.
            log.warning(
                "hermes: no active session for %s; available=%s",
                target_label,
                hermes_provider.summarize_sessions(sessions),
            )
        else:
            log.info(
                "hermes: injecting into session id=%s (%s)",
                session_id,
                target_label,
            )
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
