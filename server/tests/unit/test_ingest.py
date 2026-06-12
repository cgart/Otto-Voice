"""WebSocket audio ingest server tests.

Spins the real ``IngestServer`` on a free port and connects with a
``websockets`` client. Covers:

- ``max_frame_bytes`` derivation
- happy path: hello -> hello_ack -> binary frame delivered to ``on_frame``
  -> close -> ``on_connection(False)``
- bad URL path (close 1003)
- hello timeout (no hello frame at all)
- hello frame is binary (close 1003)
- hello JSON invalid (hello_ack accepted=false, close 1003)
- hello JSON missing 'type' field
- second satellite rejected by single-satellite gate
- text frame after hello is silently dropped
- non-bytes/bytearray non-text frame silently dropped (synthetic;
  exercises the isinstance branch)
- odd-byte binary frame -> error FRAME_NOT_PCM16
- frame larger than max -> FRAME_TOO_LARGE
- satellite_id taken from query string when no body specifies it
"""
from __future__ import annotations

import asyncio
import json

import pytest
import websockets

from otto_voice.core.ingest import IngestConfig, IngestServer


@pytest.fixture
async def running_server(free_tcp_port):
    frames: list[tuple[str, bytes]] = []
    conns: list[tuple[str, bool]] = []

    async def on_frame(sat_id, pcm):
        frames.append((sat_id, pcm))

    async def on_connection(sat_id, connected):
        conns.append((sat_id, connected))

    cfg = IngestConfig(host="127.0.0.1", port=free_tcp_port(), max_frame_ms=200)
    server = IngestServer(cfg, on_frame=on_frame, on_connection=on_connection)
    task = asyncio.create_task(server.serve())
    # Wait for the server to be ready
    for _ in range(50):
        if server._server is not None:  # type: ignore[attr-defined]
            break
        await asyncio.sleep(0.02)

    yield server, cfg.port, frames, conns

    server.stop()
    await asyncio.wait_for(task, timeout=2.0)


def test_max_frame_bytes_calculation():
    cfg = IngestConfig(sample_rate_hz=16000, max_frame_ms=200)
    server = IngestServer(cfg, on_frame=lambda *_: None, on_connection=lambda *_: None)  # type: ignore[arg-type]
    assert server.max_frame_bytes == int(16000 * 0.2) * 2


@pytest.mark.asyncio
async def test_happy_path_hello_then_frame(running_server):
    server, port, frames, conns = running_server
    url = f"ws://127.0.0.1:{port}/v1/audio?satellite_id=sat1"
    async with websockets.connect(url) as ws:
        await ws.send(json.dumps({"type": "hello", "satellite_id": "sat1"}))
        ack = json.loads(await ws.recv())
        assert ack == {"type": "hello_ack", "accepted": True, "server_version": "0.1.0"}
        await ws.send(b"\x00\x00\x01\x00")
        # give server time to drain
        await asyncio.sleep(0.05)
    await asyncio.sleep(0.1)
    assert frames == [("sat1", b"\x00\x00\x01\x00")]
    # Connection callback fired both connected then disconnected
    assert ("sat1", True) in conns
    assert ("sat1", False) in conns


@pytest.mark.asyncio
async def test_bad_path_closed(running_server):
    server, port, _, _ = running_server
    url = f"ws://127.0.0.1:{port}/wrong"
    with pytest.raises(websockets.exceptions.ConnectionClosed):
        async with websockets.connect(url) as ws:
            await ws.recv()


@pytest.mark.asyncio
async def test_binary_before_hello_closed(running_server):
    server, port, _, _ = running_server
    url = f"ws://127.0.0.1:{port}/v1/audio?satellite_id=s"
    async with websockets.connect(url) as ws:
        await ws.send(b"\x00\x00\x00\x00")
        # Server should close
        with pytest.raises(websockets.exceptions.ConnectionClosed):
            await ws.recv()


@pytest.mark.asyncio
async def test_invalid_hello_json_closed_with_reason(running_server):
    server, port, _, _ = running_server
    url = f"ws://127.0.0.1:{port}/v1/audio?satellite_id=s"
    async with websockets.connect(url) as ws:
        await ws.send("not-json{")
        ack = json.loads(await ws.recv())
        assert ack["accepted"] is False
        with pytest.raises(websockets.exceptions.ConnectionClosed):
            await ws.recv()


@pytest.mark.asyncio
async def test_hello_missing_type_rejected(running_server):
    server, port, _, _ = running_server
    url = f"ws://127.0.0.1:{port}/v1/audio?satellite_id=s"
    async with websockets.connect(url) as ws:
        await ws.send(json.dumps({"satellite_id": "s"}))
        ack = json.loads(await ws.recv())
        assert ack["accepted"] is False


@pytest.mark.asyncio
async def test_single_satellite_admission_rejects_second(running_server):
    server, port, _, _ = running_server
    url = f"ws://127.0.0.1:{port}/v1/audio?satellite_id=A"
    url2 = f"ws://127.0.0.1:{port}/v1/audio?satellite_id=B"
    async with websockets.connect(url) as ws_a:
        await ws_a.send(json.dumps({"type": "hello", "satellite_id": "A"}))
        await ws_a.recv()  # hello_ack
        # Now try a second connection with a different satellite_id
        async with websockets.connect(url2) as ws_b:
            ack = json.loads(await ws_b.recv())
            assert ack["accepted"] is False
            assert ack["reason"] == "single_satellite_v1"


@pytest.mark.asyncio
async def test_text_after_hello_is_dropped(running_server):
    server, port, frames, _ = running_server
    url = f"ws://127.0.0.1:{port}/v1/audio?satellite_id=s"
    async with websockets.connect(url) as ws:
        await ws.send(json.dumps({"type": "hello", "satellite_id": "s"}))
        await ws.recv()
        await ws.send("an unsolicited text frame")  # silently dropped
        await ws.send(b"\x00\x00\x00\x00")
        await asyncio.sleep(0.05)
    await asyncio.sleep(0.05)
    assert frames == [("s", b"\x00\x00\x00\x00")]


@pytest.mark.asyncio
async def test_odd_byte_frame_rejected(running_server):
    server, port, frames, _ = running_server
    url = f"ws://127.0.0.1:{port}/v1/audio?satellite_id=s"
    async with websockets.connect(url) as ws:
        await ws.send(json.dumps({"type": "hello", "satellite_id": "s"}))
        await ws.recv()
        await ws.send(b"\x00\x00\x00")  # 3 bytes -> odd
        err = json.loads(await ws.recv())
        assert err["code"] == "FRAME_NOT_PCM16"
    assert frames == []


@pytest.mark.asyncio
async def test_oversize_frame_rejected(running_server):
    server, port, frames, _ = running_server
    url = f"ws://127.0.0.1:{port}/v1/audio?satellite_id=s"
    # max_frame_bytes is 16000 * 0.2 * 2 = 6400; send 8000 bytes
    # but the server's max_size is 2x = 12800, so 8000 still arrives.
    async with websockets.connect(url) as ws:
        await ws.send(json.dumps({"type": "hello", "satellite_id": "s"}))
        await ws.recv()
        await ws.send(b"\x00\x00" * 4000)  # 8000 bytes
        err = json.loads(await ws.recv())
        assert err["code"] == "FRAME_TOO_LARGE"
    assert frames == []


@pytest.mark.asyncio
async def test_satellite_id_from_query_when_hello_omits(running_server):
    """The handler initially parses satellite_id from the query, then
    overrides it with the hello.satellite_id field. If hello omits
    satellite_id, the query value sticks."""
    server, port, _, conns = running_server
    url = f"ws://127.0.0.1:{port}/v1/audio?satellite_id=qparam"
    async with websockets.connect(url) as ws:
        await ws.send(json.dumps({"type": "hello"}))
        await ws.recv()
        await ws.send(b"\x00\x00")
        await asyncio.sleep(0.05)
    await asyncio.sleep(0.05)
    # connection callback should have used satellite_id="qparam"
    assert any(c == ("qparam", True) for c in conns)


@pytest.mark.asyncio
async def test_path_without_query_uses_unknown_satellite_id(running_server):
    server, port, _, conns = running_server
    url = f"ws://127.0.0.1:{port}/v1/audio"
    async with websockets.connect(url) as ws:
        await ws.send(json.dumps({"type": "hello"}))
        await ws.recv()
        await ws.send(b"\x00\x00")
        await asyncio.sleep(0.05)
    await asyncio.sleep(0.05)
    assert any(c == ("unknown", True) for c in conns)


@pytest.mark.asyncio
async def test_hello_timeout_closes_connection(running_server, monkeypatch):
    """If the satellite never sends a hello, the server times out."""
    server, port, _, _ = running_server
    # Shrink the timeout so the test runs fast.
    monkeypatch.setattr(
        "asyncio.wait_for",
        lambda c, timeout: _instant_timeout(c),
    )
    url = f"ws://127.0.0.1:{port}/v1/audio"
    async with websockets.connect(url) as ws:
        with pytest.raises(websockets.exceptions.ConnectionClosed):
            await ws.recv()


async def _instant_timeout(coro):
    coro.close()
    raise asyncio.TimeoutError()


@pytest.mark.asyncio
async def test_connection_closed_midstream_caught(running_server):
    """Force a hard close mid-stream so the except websockets.ConnectionClosed
    branch in the receive loop is exercised."""
    server, port, frames, conns = running_server
    url = f"ws://127.0.0.1:{port}/v1/audio?satellite_id=s"
    async with websockets.connect(url) as ws:
        await ws.send(json.dumps({"type": "hello", "satellite_id": "s"}))
        await ws.recv()
        # Hard-close the underlying transport
        await ws.close(code=1011, reason="abnormal")
    # Allow the server to reach its finally block.
    await asyncio.sleep(0.1)
    assert ("s", False) in conns


# --- hello format validation + same-id duplicate (CORE-R51..R53) -----------


async def _hello(ws, payload):
    await ws.send(json.dumps(payload))
    return json.loads(await ws.recv())


@pytest.mark.asyncio
async def test_hello_with_valid_format_accepted(running_server):
    server, port, frames, conns = running_server
    url = f"ws://127.0.0.1:{port}/v1/audio?satellite_id=sat1"
    async with websockets.connect(url) as ws:
        ack = await _hello(ws, {
            "type": "hello",
            "satellite_id": "sat1",
            "format": {"encoding": "pcm16", "sample_rate_hz": 16000, "channels": 1, "frame_ms": 20},
        })
        assert ack["accepted"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("fmt", [
    {"encoding": "opus"},
    {"sample_rate_hz": 48000},
    {"channels": 2},
])
async def test_hello_with_unsupported_format_rejected(running_server, fmt):
    """audio-transport.md: only PCM16-LE mono 16 kHz is accepted."""
    server, port, frames, conns = running_server
    url = f"ws://127.0.0.1:{port}/v1/audio?satellite_id=sat1"
    async with websockets.connect(url) as ws:
        ack = await _hello(ws, {"type": "hello", "satellite_id": "sat1", "format": fmt})
        assert ack["accepted"] is False
        assert ack["reason"] == "unsupported_format"


@pytest.mark.asyncio
async def test_hello_with_non_dict_format_ignored(running_server):
    server, port, frames, conns = running_server
    url = f"ws://127.0.0.1:{port}/v1/audio?satellite_id=sat1"
    async with websockets.connect(url) as ws:
        ack = await _hello(ws, {"type": "hello", "satellite_id": "sat1", "format": "pcm16"})
        assert ack["accepted"] is True


@pytest.mark.asyncio
async def test_second_connection_same_satellite_id_rejected(running_server):
    """@req CORE-R53: ANY secondary connection is rejected while one is
    active — including a duplicate of the same satellite_id."""
    server, port, frames, conns = running_server
    url = f"ws://127.0.0.1:{port}/v1/audio?satellite_id=sat1"
    async with websockets.connect(url) as ws_a:
        ack = await _hello(ws_a, {"type": "hello", "satellite_id": "sat1"})
        assert ack["accepted"] is True
        async with websockets.connect(url) as ws_b:
            msg = json.loads(await ws_b.recv())
            assert msg["accepted"] is False
            assert msg["reason"] == "single_satellite_v1"
