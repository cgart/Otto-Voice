"""OpenClaw Gateway connector.

Uses the documented OpenClaw Gateway OpenAI-compatible HTTP API so the
voice server can route directly into a specific session already known to
the local OpenClaw instance.
"""
from __future__ import annotations

import asyncio
from typing import Any, Protocol

import aiohttp
from pydantic import BaseModel, Field


# Marker the LLM may emit anywhere in its reply to request that the
# microphone re-open immediately (conversation mode). See
# `docs/state-machine.md §Conversation mode` and CONV-R10..R13.
VOICE_CONTINUE_MARKER = "[VOICE_CONTINUE]"


class VoiceEvent(BaseModel):
    text: str
    metadata: dict[str, Any] = Field(default_factory=dict)


class OpenClawReply(BaseModel):
    """Structured reply from the OpenClaw connector.

    `text` is the speakable reply with the `[VOICE_CONTINUE]` marker
    stripped (per CONV-R11). `conversation_continue` is True iff the
    raw payload contained the marker AND `conversation_enabled` was
    True on the connector (per CONV-R10, CONV-R51).
    """

    text: str
    conversation_continue: bool = False


class OpenClawError(Exception):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


class OpenClawTimeout(OpenClawError):
    def __init__(self, detail: str = "") -> None:
        super().__init__("TIMEOUT", detail)


class OpenClawAuthError(OpenClawError):
    def __init__(self, detail: str = "") -> None:
        super().__init__("AUTH", detail)


class OpenClawSessionError(OpenClawError):
    def __init__(self, detail: str = "") -> None:
        super().__init__("SESSION", detail)


class OpenClawConnector(Protocol):
    async def submit_voice_event(
        self,
        session_key: str,
        voice_event: VoiceEvent,
        *,
        budget_ms: int = 12000,
    ) -> OpenClawReply: ...


class OpenClawHttpConnector:
    """Default HTTP implementation."""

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
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._token = gateway_token
        self._agent_target = agent_target
        self._message_channel = message_channel
        self._backend_model_override = backend_model_override
        self._conversation_enabled = conversation_enabled
        self._gateway_provider = gateway_provider

    @property
    def gateway_provider(self) -> str:
        return self._gateway_provider

    async def submit_voice_event(
        self,
        session_key: str,
        voice_event: VoiceEvent,
        *,
        budget_ms: int = 12000,
    ) -> OpenClawReply:
        url = f"{self._base_url}/v1/chat/completions"
        # Pydantic Literal["openclaw", "hermes"] on OpenClawConfig.gateway_provider
        # guarantees one of these two branches is taken; no else fallthrough exists.
        if self._gateway_provider == "openclaw":
            headers = self._build_openclaw_headers(session_key)
            body = self._build_openclaw_body(voice_event)
        elif self._gateway_provider == "hermes":  # pragma: no branch
            headers = self._build_hermes_headers(session_key)
            body = self._build_hermes_body(voice_event)
        timeout = aiohttp.ClientTimeout(total=budget_ms / 1000.0)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(
                    url,
                    headers=headers,
                    json=body,
                ) as resp:
                    if resp.status in (401, 403):
                        raise OpenClawAuthError(f"http {resp.status}")
                    if resp.status in (404, 409):
                        raise OpenClawSessionError(f"http {resp.status}")
                    if resp.status >= 400:
                        text = await resp.text()
                        raise OpenClawError(f"HTTP_{resp.status}", text[:300])
                    payload = await resp.json()
                    return self._parse_response(payload)
        except asyncio.TimeoutError as e:
            raise OpenClawTimeout() from e
        except aiohttp.ClientError as e:
            raise OpenClawError("TRANSPORT", str(e)) from e

    # --- shared helpers -------------------------------------------------

    @staticmethod
    def _voice_intercom_instruction() -> str:
        """Provider-agnostic instruction block (ORCH-R6A).

        Tells the receiving agent how to behave on the voice channel:
        plain-text reply, no agent-side TTS, and how to opt into
        conversation mode via the `[VOICE_CONTINUE]` marker.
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

    # --- OpenClaw provider ----------------------------------------------

    def _build_openclaw_headers(self, session_key: str) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "application/json",
            "x-openclaw-session-key": session_key,
            "x-openclaw-message-channel": self._message_channel or "",
        }
        if self._backend_model_override:
            headers["x-openclaw-model"] = self._backend_model_override
        return headers

    def _build_openclaw_body(self, voice_event: VoiceEvent) -> dict:
        instruction = self._voice_intercom_instruction()
        # OpenClaw-specific addendum: forbid local OpenClaw TTS tools
        # and the legacy NO_REPLY pattern that the OpenClaw runtime
        # used to emit.
        openclaw_addendum = (
            "[VOICE_INTERCOM_OPENCLAW_NOTES: Do NOT call speak.py, do NOT "
            "use exec tools for TTS, do NOT reply with NO_REPLY.]"
        )
        content = (
            f"[VOICE_INTERCOM_API] {voice_event.text}\n\n"
            f"{instruction}\n\n{openclaw_addendum}"
        )
        return {
            "model": self._agent_target,
            "messages": [
                {
                    "role": "user",
                    "content": content,
                }
            ],
        }

    # --- Hermes provider ------------------------------------------------

    def _build_hermes_headers(self, session_key: str) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "application/json",
            "x-hermes-session-key": session_key,
        }

    def _build_hermes_body(self, voice_event: VoiceEvent) -> dict:
        instruction = self._voice_intercom_instruction()
        return {
            "model": self._backend_model_override or "",
            "messages": [
                {
                    "role": "user",
                    "content": f"{voice_event.text}\n\n{instruction}",
                }
            ],
        }

    def _parse_response(self, payload: dict) -> OpenClawReply:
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
            return OpenClawReply(text=reply, conversation_continue=conversation_continue)
        except (KeyError, TypeError, IndexError) as e:
            raise OpenClawError("BAD_RESPONSE", str(e)) from e
