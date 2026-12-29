"""Async HTTP/WS client for the Otto Voice Server."""
from __future__ import annotations

import asyncio
import logging
from typing import Any, AsyncIterator

import aiohttp

_LOGGER = logging.getLogger(__name__)


class OttoVoiceApiError(Exception):
    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class OttoVoiceClient:
    def __init__(self, base_url: str, session: aiohttp.ClientSession) -> None:
        self._base = base_url.rstrip("/")
        self._session = session

    @property
    def base_url(self) -> str:
        return self._base

    async def healthz(self) -> bool:
        try:
            async with self._session.get(f"{self._base}/healthz", timeout=5) as r:
                return r.status == 200
        except aiohttp.ClientError:
            return False

    async def get_state(self) -> dict[str, Any]:
        async with self._session.get(f"{self._base}/state", timeout=5) as r:
            r.raise_for_status()
            return await r.json()

    async def get_config(self) -> dict[str, Any]:
        async with self._session.get(f"{self._base}/config", timeout=5) as r:
            data = await r.json()
            if r.status >= 400:
                raise OttoVoiceApiError(
                    data.get("error", {}).get("detail", "config read failed"),
                    status=r.status,
                )
            return data

    async def bootstrap(self, payload: dict[str, Any]) -> dict[str, Any]:
        async with self._session.post(f"{self._base}/bootstrap", json=payload, timeout=15) as r:
            data = await r.json()
            if r.status >= 400:
                raise OttoVoiceApiError(
                    data.get("error", {}).get("detail", "bootstrap failed"),
                    status=r.status,
                )
            return data

    async def reload(self, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        async with self._session.post(f"{self._base}/reload", json=payload or {}, timeout=15) as r:
            data = await r.json()
            if r.status >= 400:
                raise OttoVoiceApiError(
                    data.get("error", {}).get("detail", "reload failed"),
                    status=r.status,
                )
            return data

    async def control(self, name: str, payload: dict[str, Any]) -> dict[str, Any]:
        url = f"{self._base}/control/{name}"
        async with self._session.post(url, json=payload, timeout=10) as r:
            data = await r.json()
            if r.status >= 400:
                raise OttoVoiceApiError(data.get("error", {}).get("detail", f"{name} failed"))
            return data

    async def restart(self) -> None:
        async with self._session.post(f"{self._base}/control/restart", json={}, timeout=10) as r:
            r.raise_for_status()

    async def test_announcement(self, text: str) -> None:
        await self.control("test_announcement", {"text": text})

    async def test_turn(self, text: str) -> dict[str, Any]:
        """Full-pipeline text turn: gateway -> agent -> TTS -> cast.
        Generous timeout — the agent leg alone can take many seconds."""
        url = f"{self._base}/control/test_turn"
        async with self._session.post(url, json={"text": text}, timeout=90) as r:
            data = await r.json()
            if r.status >= 400:
                raise OttoVoiceApiError(data.get("error", {}).get("detail", "test turn failed"))
            return data

    async def events(self) -> AsyncIterator[dict[str, Any]]:
        url = f"{self._base.replace('http://', 'ws://').replace('https://', 'wss://')}/events"
        while True:
            try:
                async with self._session.ws_connect(url, heartbeat=30) as ws:
                    async for msg in ws:
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            yield msg.json()
                        elif msg.type in (aiohttp.WSMsgType.ERROR, aiohttp.WSMsgType.CLOSED):
                            break
            except aiohttp.ClientError as e:
                _LOGGER.warning("event ws disconnected: %s", e)
            await asyncio.sleep(2.0)
