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


class VoiceEvent(BaseModel):
    text: str
    metadata: dict[str, Any] = Field(default_factory=dict)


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
    ) -> str: ...


class OpenClawHttpConnector:
    """Default HTTP implementation."""

    def __init__(
        self,
        base_url: str,
        gateway_token: str,
        *,
        agent_target: str = "openclaw/default",
        message_channel: str = "telegram",
        backend_model_override: str | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._token = gateway_token
        self._agent_target = agent_target
        self._message_channel = message_channel
        self._backend_model_override = backend_model_override

    async def submit_voice_event(
        self,
        session_key: str,
        voice_event: VoiceEvent,
        *,
        budget_ms: int = 12000,
    ) -> str:
        url = f"{self._base_url}/v1/chat/completions"
        body = self._build_request(voice_event)
        timeout = aiohttp.ClientTimeout(total=budget_ms / 1000.0)
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "application/json",
            "x-openclaw-session-key": session_key,
            "x-openclaw-message-channel": self._message_channel,
        }
        if self._backend_model_override:
            headers["x-openclaw-model"] = self._backend_model_override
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

    def _build_request(self, voice_event: VoiceEvent) -> dict:
        content = (
            f"[VOICE_INTERCOM_API] {voice_event.text}\n\n"
            "[VOICE_INTERCOM_INSTRUCTION: This message arrived via the voice intercom HTTP API. "
            "Return your reply as plain text ONLY. Do NOT call speak.py, do NOT use exec tools for TTS, "
            "do NOT reply with NO_REPLY. The voice intercom system handles TTS playback independently. "
            "Just answer the person directly.]"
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

    @staticmethod
    def _parse_response(payload: dict) -> str:
        try:
            reply = payload["choices"][0]["message"]["content"]
            if not isinstance(reply, str):
                raise TypeError("choices[0].message.content not string")
            reply = __import__("re").sub(r"\[\[\s*reply_to[^\]]*\]\]\s*", "", reply).strip()
            return reply
        except (KeyError, TypeError, IndexError) as e:
            raise OpenClawError("BAD_RESPONSE", str(e)) from e
