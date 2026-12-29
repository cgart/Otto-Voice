"""Tiny HTTP server exposing one-shot MP3 clips to the cast device.

Each `publish(audio)` returns a URL `http://<host>:<port>/media/{uuid}.mp3`.
Clip is held in memory for `ttl_seconds` (default 60), then evicted.
"""
from __future__ import annotations

import asyncio
import logging
import socket
import time
import uuid
from dataclasses import dataclass

from aiohttp import web

from ..core.accesslog import DebugAccessLogger

log = logging.getLogger(__name__)


@dataclass(slots=True)
class MediaConfig:
    host: str = "0.0.0.0"
    port: int = 8767
    ttl_seconds: int = 60
    advertise_address: str | None = None  # if None, autodetect


def _detect_lan_address() -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        # UDP connect selects a route without sending packets. Use an RFC 5737
        # documentation address rather than a real public address in source.
        s.connect(("192.0.2.1", 80))
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


class MediaServer:
    def __init__(self, cfg: MediaConfig) -> None:
        self._cfg = cfg
        self._clips: dict[str, tuple[bytes, str, float]] = {}
        self._app = web.Application()
        self._app.router.add_get("/media/{name}", self._serve)
        self._runner: web.AppRunner | None = None
        self._site: web.BaseSite | None = None
        self._gc_task: asyncio.Task | None = None
        self._advertise = cfg.advertise_address or _detect_lan_address()

    @property
    def advertise_address(self) -> str:
        return self._advertise

    async def start(self) -> None:
        self._runner = web.AppRunner(self._app, access_log_class=DebugAccessLogger)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, self._cfg.host, self._cfg.port)
        await self._site.start()
        self._gc_task = asyncio.create_task(self._gc_loop())
        log.info("media server on http://%s:%d/media/", self._cfg.host, self._cfg.port)

    async def stop(self) -> None:
        if self._gc_task:
            self._gc_task.cancel()
        if self._runner:
            await self._runner.cleanup()

    def publish(self, audio: bytes, mime: str = "audio/mpeg", ext: str = "mp3") -> str:
        key = f"{uuid.uuid4().hex}.{ext}"
        self._clips[key] = (audio, mime, time.monotonic())
        return f"http://{self._advertise}:{self._cfg.port}/media/{key}"

    async def _serve(self, request: web.Request) -> web.StreamResponse:
        name = request.match_info["name"]
        clip = self._clips.get(name)
        if not clip:
            return web.Response(status=404)
        audio, mime, _ = clip
        return web.Response(body=audio, content_type=mime)

    async def _gc_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(self._cfg.ttl_seconds // 2 or 5)
                cutoff = time.monotonic() - self._cfg.ttl_seconds
                for k, (_, _, ts) in list(self._clips.items()):
                    if ts < cutoff:
                        self._clips.pop(k, None)
        except asyncio.CancelledError:
            pass
