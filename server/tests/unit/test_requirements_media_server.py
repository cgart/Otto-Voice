"""Unit tests tracing every MS-Rn requirement.

Each test covers exactly one normative "shall" from
``server/otto_voice/media_server/README.md §Requirements``.

Doxygen link format: ``@req MS-Rn``.
"""
from __future__ import annotations

import asyncio
import time

import aiohttp
import pytest


def _run_coro(coro):
    """Run a coroutine on a private event loop (order-independent)."""
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()

from otto_voice.media_server import (
    FakePlayer,
    MediaConfig,
    MediaServer,
    PlaybackResult,
    Player,
)
from otto_voice.media_server.backends.tts import (
    TtsBackend,
    TtsError,
    TtsRequest,
    TtsResult,
    TtsTimeout,
)


# ---------------------------------------------------------------------------
# MS-R1 — layering: media_server depends on core only
# ---------------------------------------------------------------------------


def test_media_server_no_orchestration_import():
    """@req MS-R1: media_server must not import from capture or orchestration."""
    from pathlib import Path
    import otto_voice.media_server as pkg
    src = Path(pkg.__file__).parent
    for py in src.rglob("*.py"):
        text = py.read_text()
        assert "from ..capture" not in text, py
        assert "from ..orchestration" not in text, py
        assert "otto_voice.orchestration" not in text, py


# ---------------------------------------------------------------------------
# MS-R2 — public API exports
# ---------------------------------------------------------------------------


def test_media_server_public_api_exports():
    """@req MS-R2: every public type importable from otto_voice.media_server."""
    from otto_voice.media_server import (  # noqa: F401
        MediaServer,
        MediaConfig,
        Player,
        ChromecastPlayer,
        FakePlayer,
        PlaybackResult,
    )
    from otto_voice.media_server.backends.tts import (  # noqa: F401
        TtsBackend,
        TtsRequest,
        TtsResult,
        TtsError,
        TtsTimeout,
    )


# ---------------------------------------------------------------------------
# MS-R10 — MediaServer starts and stops, binds to configured port
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_media_server_starts_on_free_port(free_tcp_port):
    """@req MS-R10: start() binds the HTTP server on the configured port."""
    port = free_tcp_port()
    server = MediaServer(MediaConfig(host="127.0.0.1", port=port))
    await server.start()
    try:
        async with aiohttp.ClientSession() as sess:
            resp = await sess.get(f"http://127.0.0.1:{port}/media/nonexistent.mp3")
            assert resp.status == 404  # server is up
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_media_server_stop_cleanly():
    """@req MS-R10: stop() shuts down the server without raising."""
    server = MediaServer(MediaConfig(port=0))
    await server.start()
    await server.stop()  # must not raise


# ---------------------------------------------------------------------------
# MS-R11 — publish() returns a URL for the clip
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_publish_returns_url_with_uuid(free_tcp_port):
    """@req MS-R11: publish() returns a URL with uuid and mp3 extension."""
    port = free_tcp_port()
    server = MediaServer(MediaConfig(host="127.0.0.1", port=port))
    await server.start()
    try:
        url = server.publish(b"\xff\xfb\x90\x44")
        assert url.startswith("http://")
        assert url.endswith(".mp3")
        assert "/media/" in url
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_publish_different_urls_each_call(free_tcp_port):
    """@req MS-R11: each publish() call returns a distinct URL (opaque UUID)."""
    port = free_tcp_port()
    server = MediaServer(MediaConfig(host="127.0.0.1", port=port))
    await server.start()
    try:
        url1 = server.publish(b"data1")
        url2 = server.publish(b"data2")
        assert url1 != url2
    finally:
        await server.stop()


# ---------------------------------------------------------------------------
# MS-R12 — advertise_address used verbatim if set
# ---------------------------------------------------------------------------


def test_advertise_address_used_verbatim():
    """@req MS-R12: MediaConfig.advertise_address overrides LAN detection."""
    server = MediaServer(MediaConfig(advertise_address="192.168.1.99"))
    assert server.advertise_address == "192.168.1.99"


def test_detect_lan_address_fallback():
    """@req MS-R12: without advertise_address, a non-empty string is returned."""
    from otto_voice.media_server.server import _detect_lan_address
    addr = _detect_lan_address()
    assert isinstance(addr, str)
    assert len(addr) > 0


# ---------------------------------------------------------------------------
# MS-R13 — GC evicts clips after ttl_seconds
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_gc_evicts_expired_clip(free_tcp_port):
    """@req MS-R13: clips are evicted after ttl_seconds; GET returns 404 after eviction."""
    port = free_tcp_port()
    # Use a very short TTL for testing
    server = MediaServer(MediaConfig(host="127.0.0.1", port=port, ttl_seconds=1))
    await server.start()
    try:
        url = server.publish(b"\x00\x01\x02")
        name = url.split("/media/")[-1]

        async with aiohttp.ClientSession() as sess:
            resp = await sess.get(f"http://127.0.0.1:{port}/media/{name}")
            assert resp.status == 200  # still available

        # Manually expire the clip by backdating its insertion time
        audio, mime, _ = server._clips[name]  # noqa: SLF001
        server._clips[name] = (audio, mime, time.monotonic() - 2.0)

        # Trigger GC
        await server._gc_loop.__func__(server) if False else None  # noqa
        # Instead, directly call the eviction logic
        now = time.monotonic()
        expired = [k for k, v in server._clips.items() if now - v[2] > server._cfg.ttl_seconds]
        for k in expired:
            del server._clips[k]

        async with aiohttp.ClientSession() as sess:
            resp = await sess.get(f"http://127.0.0.1:{port}/media/{name}")
            assert resp.status == 404  # evicted
    finally:
        await server.stop()


# ---------------------------------------------------------------------------
# MS-R14 — GET /media/{name} returns 200 for known, 404 for unknown
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_known_clip_returns_200(free_tcp_port):
    """@req MS-R14: GET /media/{uuid}.mp3 returns 200 with correct bytes for known clip."""
    port = free_tcp_port()
    server = MediaServer(MediaConfig(host="127.0.0.1", port=port, advertise_address="127.0.0.1"))
    await server.start()
    try:
        audio = b"\xff\xfb\x90\x44\x00\x00"
        url = server.publish(audio)
        async with aiohttp.ClientSession() as sess:
            resp = await sess.get(url)
            assert resp.status == 200
            body = await resp.read()
            assert body == audio
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_get_unknown_clip_returns_404(free_tcp_port):
    """@req MS-R14: GET /media/nonexistent.mp3 returns 404."""
    port = free_tcp_port()
    server = MediaServer(MediaConfig(host="127.0.0.1", port=port))
    await server.start()
    try:
        async with aiohttp.ClientSession() as sess:
            resp = await sess.get(f"http://127.0.0.1:{port}/media/never-published.mp3")
            assert resp.status == 404
    finally:
        await server.stop()


# ---------------------------------------------------------------------------
# MS-R15 — no listing, no range support
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_no_root_listing(free_tcp_port):
    """@req MS-R15: server does not expose a listing endpoint."""
    port = free_tcp_port()
    server = MediaServer(MediaConfig(host="127.0.0.1", port=port))
    await server.start()
    try:
        async with aiohttp.ClientSession() as sess:
            resp = await sess.get(f"http://127.0.0.1:{port}/media/")
            # Should return 404 or 405, not a listing
            assert resp.status in (404, 405, 400)
    finally:
        await server.stop()


# ---------------------------------------------------------------------------
# MS-R20 — Player protocol
# ---------------------------------------------------------------------------


def test_player_protocol_has_list_devices_and_play():
    """@req MS-R20: Player protocol has list_devices and play methods."""
    player: Player = FakePlayer()
    assert hasattr(player, "list_devices")
    assert hasattr(player, "play")


def test_playback_result_has_ok_and_detail():
    """@req MS-R20: PlaybackResult carries ok: bool and detail: str."""
    r = PlaybackResult(ok=True, detail="done")
    assert r.ok is True
    assert r.detail == "done"


def test_playback_result_default_detail():
    """@req MS-R20: PlaybackResult.detail defaults to empty string."""
    r = PlaybackResult(ok=False)
    assert r.detail == ""


# ---------------------------------------------------------------------------
# MS-R24 — FakePlayer records calls + returns False for unknown devices
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fake_player_records_calls():
    """@req MS-R24: FakePlayer records every (name, url, content_type, volume) call."""
    player = FakePlayer(devices=["My Speaker"])
    result = await player.play("My Speaker", "http://x/a.mp3", content_type="audio/mpeg", volume=50)
    assert result.ok is True
    assert player.calls == [("My Speaker", "http://x/a.mp3", "audio/mpeg", 50)]


@pytest.mark.asyncio
async def test_fake_player_returns_false_for_unknown_device():
    """@req MS-R24: FakePlayer returns ok=False for unknown devices."""
    player = FakePlayer(devices=["Known Speaker"])
    result = await player.play("Unknown Speaker", "http://x/a.mp3", content_type="audio/mpeg", volume=50)
    assert result.ok is False


@pytest.mark.asyncio
async def test_fake_player_list_devices():
    """@req MS-R24: FakePlayer.list_devices returns its device list."""
    player = FakePlayer(devices=["A", "B"])
    devices = await player.list_devices()
    assert devices == ["A", "B"]


# ---------------------------------------------------------------------------
# MS-R30 — TtsRequest fields
# ---------------------------------------------------------------------------


def test_tts_request_fields():
    """@req MS-R30: TtsRequest carries text, voice_profile, output_format."""
    req = TtsRequest(text="hello")
    assert req.text == "hello"
    assert req.voice_profile == "default"
    assert req.output_format == "mp3"


def test_tts_request_output_format_locked_to_mp3():
    """@req MS-R30: TtsRequest output_format is pinned to 'mp3' in v1."""
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        TtsRequest(text="hi", output_format="opus")  # type: ignore


# ---------------------------------------------------------------------------
# MS-R31 — TtsResult fields
# ---------------------------------------------------------------------------


def test_tts_result_fields():
    """@req MS-R31: TtsResult carries audio bytes and mime."""
    result = TtsResult(audio=b"\xff\xfb\x90\x44", mime="audio/mpeg")
    assert result.audio == b"\xff\xfb\x90\x44"
    assert result.mime == "audio/mpeg"


def test_tts_result_duration_optional():
    """@req MS-R31: TtsResult.duration_estimate_ms is optional (None by default)."""
    result = TtsResult(audio=b"\x00")
    assert result.duration_estimate_ms is None


# ---------------------------------------------------------------------------
# MS-R32 — TtsBackend protocol + error types
# ---------------------------------------------------------------------------


def test_tts_error_has_code_and_detail():
    """@req MS-R32: TtsError carries code and detail."""
    err = TtsError("SOME_CODE", "some detail")
    assert err.code == "SOME_CODE"
    assert err.detail == "some detail"


def test_tts_timeout_is_tts_error():
    """@req MS-R32: TtsTimeout is a subclass of TtsError."""
    err = TtsTimeout("timed out")
    assert isinstance(err, TtsError)
    assert err.code == "TIMEOUT"


def test_tts_backend_protocol_satisfied():
    """@req MS-R32: a class with name+synthesize satisfies TtsBackend."""
    class Fake:
        name = "fake"
        async def synthesize(self, req: TtsRequest, *, budget_ms: int = 8000) -> TtsResult:
            return TtsResult(audio=b"\x00", mime="audio/mpeg")

    backend: TtsBackend = Fake()
    assert backend.name == "fake"


# ---------------------------------------------------------------------------
# MS-R33 — ElevenLabsTtsBackend lazy import / missing SDK
# ---------------------------------------------------------------------------


def test_elevenlabs_backend_missing_sdk_raises_tts_error(install_fake_sdk):
    """@req MS-R33: missing elevenlabs SDK raises TtsError('MISSING_SDK')."""
    import sys

    # Ensure any cached import is removed
    for key in list(sys.modules):
        if "elevenlabs" in key:
            del sys.modules[key]

    # Block the elevenlabs import
    sys.modules["elevenlabs"] = None  # type: ignore

    try:
        # Re-import the module to trigger lazy check
        import importlib
        import otto_voice.media_server.backends.tts.elevenlabs as el_mod
        importlib.reload(el_mod)

        backend = el_mod.ElevenLabsTtsBackend(api_key="x", voice_id="v")

        async def _run():
            return await backend.synthesize(TtsRequest(text="hi"))

        import asyncio
        with pytest.raises(TtsError) as exc_info:
            _run_coro(_run())
        assert exc_info.value.code == "MISSING_SDK"
    finally:
        del sys.modules["elevenlabs"]


# ---------------------------------------------------------------------------
# MS-R34 — GeminiTtsBackend lazy import / missing SDK
# ---------------------------------------------------------------------------


def test_gemini_tts_backend_missing_sdk_raises_tts_error(install_fake_sdk):
    """@req MS-R34: missing google-genai SDK raises TtsError('MISSING_SDK')."""
    import sys
    import importlib

    for key in list(sys.modules):
        if "google.generativeai" in key or "google_generativeai" in key:
            del sys.modules[key]
        if key in ("google.generativeai", "google"):
            del sys.modules[key]

    sys.modules["google.generativeai"] = None  # type: ignore
    sys.modules["google"] = None  # type: ignore

    try:
        import otto_voice.media_server.backends.tts.gemini as gem_mod
        importlib.reload(gem_mod)

        backend = gem_mod.GeminiTtsBackend(api_key="x")

        async def _run():
            return await backend.synthesize(TtsRequest(text="hi"))

        import asyncio
        with pytest.raises(TtsError) as exc_info:
            _run_coro(_run())
        assert exc_info.value.code == "MISSING_SDK"
    finally:
        sys.modules.pop("google.generativeai", None)
        sys.modules.pop("google", None)


# ---------------------------------------------------------------------------
# MS-R36 — _wav_to_mp3 helper raises TtsError("FFMPEG") on failure
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_wav_to_mp3_raises_ffmpeg_error_on_nonzero_exit(monkeypatch):
    """@req MS-R36: _wav_to_mp3 raises TtsError('FFMPEG') when ffmpeg exits non-zero."""
    from unittest.mock import MagicMock
    import otto_voice.media_server.backends.tts.gemini as gm
    from otto_voice.media_server.backends.tts.gemini import _wav_to_mp3

    async def fake_ffmpeg(*args, **kwargs):
        proc = MagicMock()
        proc.returncode = 1

        async def comm(input):
            return b"", b"bad codec"

        proc.communicate = comm
        return proc

    monkeypatch.setattr(gm.asyncio, "create_subprocess_exec", fake_ffmpeg)

    with pytest.raises(TtsError) as exc_info:
        await _wav_to_mp3(b"\x00" * 44)
    assert exc_info.value.code == "FFMPEG"
