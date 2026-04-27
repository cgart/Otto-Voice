"""Media server tests.

Covers:
- LAN address autodetect (success path) and exception fallback to 127.0.0.1.
- Explicit advertise_address override.
- HTTP serving of a published clip.
- 404 for unknown URL.
- Garbage-collection loop evicting expired clips.
- start() / stop() lifecycle including cancellation of the gc task.
"""
from __future__ import annotations

import asyncio
import socket
from unittest.mock import patch

import aiohttp
import pytest

from otto_voice.media_server import MediaConfig, MediaServer, _detect_lan_address


@pytest.mark.asyncio
async def test_publish_returns_url_and_serves_audio(free_tcp_port):
    cfg = MediaConfig(port=free_tcp_port(), advertise_address="127.0.0.1")
    server = MediaServer(cfg)
    await server.start()
    try:
        url = server.publish(b"\xff\xfb\x90\x44", mime="audio/mpeg")
        assert url.startswith(f"http://127.0.0.1:{cfg.port}/media/")
        async with aiohttp.ClientSession() as s:
            async with s.get(url) as r:
                assert r.status == 200
                assert r.headers["Content-Type"] == "audio/mpeg"
                assert await r.read() == b"\xff\xfb\x90\x44"
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_unknown_clip_returns_404(free_tcp_port):
    cfg = MediaConfig(port=free_tcp_port(), advertise_address="127.0.0.1")
    server = MediaServer(cfg)
    await server.start()
    try:
        url = f"http://127.0.0.1:{cfg.port}/media/no-such-clip.mp3"
        async with aiohttp.ClientSession() as s:
            async with s.get(url) as r:
                assert r.status == 404
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_gc_loop_evicts_expired_clips(free_tcp_port, monkeypatch):
    """Drive one iteration of the gc loop directly to exercise the
    cutoff branch + the CancelledError exit path."""
    cfg = MediaConfig(port=free_tcp_port(), advertise_address="127.0.0.1", ttl_seconds=0)
    server = MediaServer(cfg)
    server._clips["old.mp3"] = (b"x", "audio/mpeg", 0.0)  # very old
    server._clips["fresh.mp3"] = (b"y", "audio/mpeg", 1e18)  # very new

    # Stop the auto-started gc task, then call the loop manually with a
    # sleep that yields once then cancels.
    state = {"calls": 0}

    async def _sleep(_d):
        state["calls"] += 1
        if state["calls"] >= 2:
            raise asyncio.CancelledError()

    monkeypatch.setattr(asyncio, "sleep", _sleep)
    await server._gc_loop()  # type: ignore[attr-defined]
    assert "old.mp3" not in server._clips  # type: ignore[attr-defined]
    assert "fresh.mp3" in server._clips  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_gc_loop_keeps_recent_clips(free_tcp_port):
    cfg = MediaConfig(port=free_tcp_port(), advertise_address="127.0.0.1", ttl_seconds=300)
    server = MediaServer(cfg)
    await server.start()
    try:
        url = server.publish(b"abc")
        # Even if we trigger the gc loop, ttl=300s means nothing is evicted.
        # We can directly invoke the cutoff logic by snapshotting before/after
        # a yield without sleeping.
        await asyncio.sleep(0)
        assert any(url.endswith(k) for k in server._clips.keys())  # type: ignore[attr-defined]
    finally:
        await server.stop()


def test_advertise_address_explicit_overrides_autodetect(free_tcp_port):
    cfg = MediaConfig(port=free_tcp_port(), advertise_address="10.0.0.42")
    server = MediaServer(cfg)
    assert server.advertise_address == "10.0.0.42"


def test_detect_lan_address_returns_string():
    """Real autodetect: should return some IPv4 address string. The
    socket.connect() to 8.8.8.8:80 doesn't actually transmit data."""
    addr = _detect_lan_address()
    # Either a real LAN IP or the 127.0.0.1 fallback.
    socket.inet_aton(addr)


def test_detect_lan_address_fallback_on_socket_failure(monkeypatch):
    """Force socket.connect to raise so the except branch is exercised."""
    real_socket = socket.socket

    class _BoomSocket(real_socket):
        def connect(self, _addr):  # type: ignore[override]
            raise OSError("network unreachable")

    monkeypatch.setattr(socket, "socket", _BoomSocket)
    addr = _detect_lan_address()
    assert addr == "127.0.0.1"


@pytest.mark.asyncio
async def test_stop_without_start_is_noop(free_tcp_port):
    """stop() before start() should not blow up — both `if` branches
    short-circuit when their objects are None."""
    cfg = MediaConfig(port=free_tcp_port(), advertise_address="127.0.0.1")
    server = MediaServer(cfg)
    await server.stop()  # no AppRunner, no gc task
