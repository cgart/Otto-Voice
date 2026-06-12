"""Audio ingest WebSocket server.

Spec §6, contract docs/contracts/audio-transport.md.

Single-satellite gate is enforced here for v1 (§21.1 forward compat:
remove `_admit_single` to allow multiple).
"""
from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from typing import Awaitable, Callable

import websockets
from websockets.asyncio.server import ServerConnection

log = logging.getLogger(__name__)


FrameHandler = Callable[[str, bytes], Awaitable[None]]
ConnectionHandler = Callable[[str, bool], Awaitable[None]]


@dataclass(slots=True)
class IngestConfig:
    host: str = "0.0.0.0"
    port: int = 8765
    max_frame_ms: int = 200
    sample_rate_hz: int = 16000
    ping_interval: float = 10.0
    ping_timeout: float = 5.0


class IngestServer:
    def __init__(
        self,
        cfg: IngestConfig,
        on_frame: FrameHandler,
        on_connection: ConnectionHandler,
    ) -> None:
        self._cfg = cfg
        self._on_frame = on_frame
        self._on_conn = on_connection
        self._active_satellite: str | None = None
        self._stop = asyncio.Event()
        self._server: websockets.asyncio.server.Server | None = None

    @property
    def max_frame_bytes(self) -> int:
        # PCM16 → 2 bytes/sample
        return int(self._cfg.sample_rate_hz * self._cfg.max_frame_ms / 1000) * 2

    async def serve(self) -> None:
        self._server = await websockets.serve(
            self._handle,
            self._cfg.host,
            self._cfg.port,
            ping_interval=self._cfg.ping_interval,
            ping_timeout=self._cfg.ping_timeout,
            max_size=2 * self.max_frame_bytes,
        )
        log.info("ingest listening on ws://%s:%d/v1/audio", self._cfg.host, self._cfg.port)
        await self._stop.wait()
        self._server.close()
        await self._server.wait_closed()

    def stop(self) -> None:
        self._stop.set()

    async def _handle(self, conn: ServerConnection) -> None:
        path = conn.request.path if conn.request else "/"
        if not path.startswith("/v1/audio"):
            await conn.close(code=1003, reason="unknown path")
            return
        # Parse satellite_id query
        sat_id = "unknown"
        if "?" in path:
            qs = dict(
                kv.split("=", 1) if "=" in kv else (kv, "") for kv in path.split("?", 1)[1].split("&")
            )
            sat_id = qs.get("satellite_id", "unknown")

        # Single-satellite admission (v1): any secondary connection is
        # rejected while one is active, including a duplicate of the
        # same satellite_id (CORE-R53).
        if self._active_satellite is not None:
            await conn.send(json.dumps({"type": "hello_ack", "accepted": False, "reason": "single_satellite_v1"}))
            await conn.close(code=1008, reason="single_satellite_v1")
            return

        # Read hello
        try:
            first = await asyncio.wait_for(conn.recv(), timeout=5.0)
        except asyncio.TimeoutError:
            await conn.close(code=1008, reason="hello_timeout")
            return
        if not isinstance(first, str):
            await conn.close(code=1003, reason="binary_before_hello")
            return
        try:
            hello = json.loads(first)
            if hello.get("type") != "hello":
                raise ValueError("expected type=hello")
        except (json.JSONDecodeError, ValueError) as e:
            await conn.send(json.dumps({"type": "hello_ack", "accepted": False, "reason": str(e)}))
            await conn.close(code=1003, reason="bad_hello")
            return

        # Validate the advertised audio format when present: only
        # PCM16-LE mono at the configured sample rate is accepted.
        fmt = hello.get("format")
        if isinstance(fmt, dict):
            if (
                fmt.get("encoding", "pcm16") != "pcm16"
                or fmt.get("sample_rate_hz", self._cfg.sample_rate_hz) != self._cfg.sample_rate_hz
                or fmt.get("channels", 1) != 1
            ):
                await conn.send(json.dumps({"type": "hello_ack", "accepted": False, "reason": "unsupported_format"}))
                await conn.close(code=1003, reason="unsupported_format")
                return

        sat_id = hello.get("satellite_id", sat_id)
        await conn.send(json.dumps({"type": "hello_ack", "accepted": True, "server_version": "0.1.0"}))
        self._active_satellite = sat_id
        await self._on_conn(sat_id, True)

        try:
            async for msg in conn:
                if isinstance(msg, str):
                    # Reject unsolicited text frames (status flows are server→client).
                    continue
                if len(msg) % 2 != 0:
                    await conn.send(json.dumps({"type": "error", "code": "FRAME_NOT_PCM16"}))
                    continue
                if len(msg) > self.max_frame_bytes:
                    await conn.send(json.dumps({"type": "error", "code": "FRAME_TOO_LARGE"}))
                    continue
                await self._on_frame(sat_id, bytes(msg))
        except websockets.ConnectionClosed:
            pass
        finally:
            self._active_satellite = None
            await self._on_conn(sat_id, False)
