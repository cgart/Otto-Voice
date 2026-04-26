"""OpenClaw Gateway connector.

Wire format is the assumed v1 contract from
docs/contracts/openclaw-connector.md. If the real OpenClaw surface
differs, edit `_build_request` and `_parse_response` here only.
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

    def __init__(self, base_url: str, gateway_token: str) -> None:
        self._base_url = base_url.rstrip("/")
        self._token = gateway_token

    async def submit_voice_event(
        self,
        session_key: str,
        voice_event: VoiceEvent,
        *,
        budget_ms: int = 12000,
    ) -> str:
        url = f"{self._base_url}/v1/sessions/{session_key}/messages"
        body = self._build_request(voice_event)
        timeout = aiohttp.ClientTimeout(total=budget_ms / 1000.0)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(
                    url,
                    headers={
                        "Authorization": f"Bearer {self._token}",
                        "Content-Type": "application/json",
                    },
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

    @staticmethod
    def _build_request(voice_event: VoiceEvent) -> dict:
        return {
            "role": "user",
            "channel": "otto-voice",
            "text": voice_event.text,
            "metadata": voice_event.metadata,
        }

    @staticmethod
    def _parse_response(payload: dict) -> str:
        try:
            reply = payload["reply"]["text"]
            if not isinstance(reply, str):
                raise TypeError("reply.text not string")
            return reply
        except (KeyError, TypeError) as e:
            raise OpenClawError("BAD_RESPONSE", str(e)) from e
