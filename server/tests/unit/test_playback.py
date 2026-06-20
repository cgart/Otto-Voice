"""Playback adapter tests.

Covers:
- ``FakePlayer`` device list, accept, reject (unknown device)
- ``ChromecastPlayer`` persistent ``CastBrowser`` discovery (mDNS only,
  no connection): names from the live cache, warm-up wait, ``close``
- ``ChromecastPlayer._play_blocking`` happy path: connect to the cached
  device via ``get_chromecast_from_cast_info``, wait, set_volume,
  play_media, block_until_active, idle loop
- ``_play_blocking`` paths: device not discovered (with known list),
  discovery unavailable, connect exception, playback timeout, expected_ms
  bound
- cleanup (``finally``) disconnects the cast (so no leaked reconnecting
  socket workers) and swallows a disconnect error; the shared browser is
  left running
"""
from __future__ import annotations

import sys
import types
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from otto_voice.media_server.playback import ChromecastPlayer, FakePlayer, PlaybackResult


# ---------- FakePlayer -----------------------------------------------------


@pytest.mark.asyncio
async def test_fake_player_default_devices_and_play_record():
    p = FakePlayer()
    devs = await p.list_devices()
    assert "Living Room speaker" in devs
    res = await p.play("Living Room speaker", "http://x/y.mp3", content_type="audio/mpeg", volume=50)
    assert res.ok is True
    assert p.calls == [("Living Room speaker", "http://x/y.mp3", "audio/mpeg", 50)]


@pytest.mark.asyncio
async def test_fake_player_unknown_device_rejected():
    p = FakePlayer(devices=["A"])
    res = await p.play("ZZ", "http://x", content_type="audio/mpeg", volume=10)
    assert res.ok is False
    assert "unknown device" in res.detail


# ---------- ChromecastPlayer SDK-mocked helpers ----------------------------


def _install_fake(monkeypatch, *, devices, cast=None, get_raises=None,
                  no_discovery=False, browser_cls=None):
    """Install a fake `pychromecast` (+ `zeroconf`) exposing the persistent
    `CastBrowser` discovery API and `get_chromecast_from_cast_info`.

    `devices` is a list of friendly names (None simulates an unresolved
    device). `cast` is returned by `get_chromecast_from_cast_info`;
    `get_raises` makes that call raise. `no_discovery` omits the discovery
    submodule so the browser import fails. `browser_cls` overrides the
    fake browser class (for the grace-retry / close-error cases).
    """
    infos = {f"u{i}": SimpleNamespace(friendly_name=n) for i, n in enumerate(devices)}

    class _FakeBrowser:
        def __init__(self, listener, zconf):
            self.devices = infos

        def start_discovery(self):
            pass

        def stop_discovery(self):
            pass

    fake = types.ModuleType("pychromecast")

    def _get(info, zconf):
        if get_raises is not None:
            raise get_raises
        return cast

    fake.get_chromecast_from_cast_info = MagicMock(side_effect=_get)
    if not no_discovery:
        disc = types.ModuleType("pychromecast.discovery")
        disc.CastBrowser = browser_cls or _FakeBrowser
        disc.SimpleCastListener = MagicMock
        fake.discovery = disc
        monkeypatch.setitem(sys.modules, "pychromecast.discovery", disc)
    else:
        # pychromecast is installed in this env, so a real
        # `pychromecast.discovery` may be cached from another test; evict it
        # so `from pychromecast.discovery import ...` fails against our
        # non-package fake (exercising the discovery-unavailable path).
        monkeypatch.delitem(sys.modules, "pychromecast.discovery", raising=False)
    monkeypatch.setitem(sys.modules, "pychromecast", fake)
    zc = types.ModuleType("zeroconf")
    zc.Zeroconf = MagicMock  # Zeroconf() -> MagicMock with .close()
    monkeypatch.setitem(sys.modules, "zeroconf", zc)
    return fake


def _make_cast(name: str, *, status_idle=True, playing=True, raise_on_set_volume=False, raise_on_disconnect=False):
    """Build a fake cast device that simulates pychromecast's API."""
    cast = MagicMock(name=f"cast-{name}")
    cast.name = name
    cast.wait = MagicMock()
    # Mirror pychromecast's real signature `disconnect(timeout=None)` so a
    # call passing the wrong kwarg (e.g. the old `blocking=`) raises here
    # instead of being silently accepted by a bare MagicMock.
    cast.disconnect = MagicMock(spec=lambda timeout=None: None)
    if raise_on_set_volume:
        cast.set_volume.side_effect = RuntimeError("vol")
    if raise_on_disconnect:
        cast.disconnect.side_effect = RuntimeError("disc boom")
    mc = MagicMock(name=f"mc-{name}")
    mc.play_media = MagicMock()
    mc.block_until_active = MagicMock()
    mc.status = MagicMock()
    mc.status.player_is_playing = playing  # already PLAYING -> phase 1 no-op
    mc.status.player_is_idle = status_idle
    cast.media_controller = mc
    return cast


# ---------- list_devices (persistent CastBrowser, no connection) -----------


@pytest.mark.asyncio
async def test_list_devices_returns_names_from_cache(monkeypatch):
    # A None friendly_name (unresolved device) is filtered out.
    _install_fake(monkeypatch, devices=["Living Room", None, "Kitchen"])
    p = ChromecastPlayer(discover_timeout=0)
    devs = await p.list_devices()
    assert devs == ["Living Room", "Kitchen"]
    # Second call reuses the warm browser (no second warm-up wait).
    assert await p.list_devices() == ["Living Room", "Kitchen"]


@pytest.mark.asyncio
async def test_list_devices_empty_when_discovery_unavailable(monkeypatch):
    _install_fake(monkeypatch, devices=[], no_discovery=True)
    p = ChromecastPlayer(discover_timeout=0)
    assert await p.list_devices() == []


def test_discovered_names_empty_without_browser():
    # No browser started yet -> empty cache (the `else {}` branch).
    assert ChromecastPlayer()._discovered_names() == []  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_close_stops_browser_and_zeroconf(monkeypatch):
    _install_fake(monkeypatch, devices=["Living Room"])
    p = ChromecastPlayer(discover_timeout=0)
    await p.list_devices()  # starts the browser
    p.close()
    assert p._browser is None and p._zconf is None  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_close_swallows_errors(monkeypatch):
    class _BoomBrowser:
        def __init__(self, listener, zconf):
            self.devices = {}

        def start_discovery(self):
            pass

        def stop_discovery(self):
            raise RuntimeError("stop boom")

    fake = _install_fake(monkeypatch, devices=[], browser_cls=_BoomBrowser)
    # zeroconf.close() also raises, to cover that swallow branch.
    zconf = MagicMock()
    zconf.close.side_effect = RuntimeError("zc boom")
    fake_zc = sys.modules["zeroconf"]
    fake_zc.Zeroconf = MagicMock(return_value=zconf)
    p = ChromecastPlayer(discover_timeout=0)
    await p.list_devices()
    p.close()  # must not raise
    assert p._browser is None  # type: ignore[attr-defined]


def test_close_noop_without_browser():
    # close() on a fresh player is a no-op (browser/zconf both None).
    ChromecastPlayer().close()


# ---------- play (happy + edges) ------------------------------------------


@pytest.mark.asyncio
async def test_play_happy_path(monkeypatch):
    cast = _make_cast("Living Room", status_idle=True)
    fake = _install_fake(monkeypatch, devices=["Living Room"], cast=cast)
    p = ChromecastPlayer(discover_timeout=0)
    res = await p.play("Living Room", "http://x/y.mp3", content_type="audio/mpeg", volume=42)
    assert res.ok is True
    # Connected to the cached device directly (no fresh one-shot discovery).
    assert fake.get_chromecast_from_cast_info.call_count == 1
    cast.wait.assert_called_once()
    cast.set_volume.assert_called_once_with(0.42)
    cast.media_controller.play_media.assert_called_once_with("http://x/y.mp3", "audio/mpeg")


@pytest.mark.asyncio
async def test_play_unknown_device_lists_known(monkeypatch):
    _install_fake(monkeypatch, devices=["Living Room"])
    p = ChromecastPlayer(discover_timeout=0)
    res = await p.play("Nope", "http://x", content_type="audio/mpeg", volume=10)
    assert res.ok is False
    assert "not discovered" in res.detail
    assert "Living Room" in res.detail  # known devices surfaced for diagnosis


@pytest.mark.asyncio
async def test_play_discovery_unavailable(monkeypatch):
    _install_fake(monkeypatch, devices=[], no_discovery=True)
    p = ChromecastPlayer(discover_timeout=0)
    res = await p.play("Living Room", "http://x", content_type="audio/mpeg", volume=10)
    assert res.ok is False
    assert "discovery unavailable" in res.detail


@pytest.mark.asyncio
async def test_play_finds_device_on_grace_retry(monkeypatch):
    """The device isn't in the cache on first look but appears on the short
    grace retry (discovery just caught up)."""
    state = {"reads": 0}
    living = SimpleNamespace(friendly_name="Living Room")

    class _LateBrowser:
        def __init__(self, listener, zconf):
            pass

        def start_discovery(self):
            pass

        @property
        def devices(self):
            state["reads"] += 1
            return {} if state["reads"] == 1 else {"u0": living}

    cast = _make_cast("Living Room")
    fake = _install_fake(monkeypatch, devices=[], cast=cast, browser_cls=_LateBrowser)
    p = ChromecastPlayer(discover_timeout=0)
    res = await p.play("Living Room", "http://x", content_type="audio/mpeg", volume=10)
    assert res.ok is True
    assert fake.get_chromecast_from_cast_info.call_count == 1


@pytest.mark.asyncio
async def test_play_connect_exception_returns_failure(monkeypatch):
    _install_fake(monkeypatch, devices=["Living Room"], get_raises=RuntimeError("connect boom"))
    p = ChromecastPlayer(discover_timeout=0)
    res = await p.play("Living Room", "http://x", content_type="audio/mpeg", volume=10)
    assert res.ok is False
    assert "connect boom" in res.detail


@pytest.mark.asyncio
async def test_play_internal_exception_returns_failure(monkeypatch):
    cast = _make_cast("Living Room", raise_on_set_volume=True)
    _install_fake(monkeypatch, devices=["Living Room"], cast=cast)
    p = ChromecastPlayer(discover_timeout=0)
    res = await p.play("Living Room", "http://x", content_type="audio/mpeg", volume=10)
    assert res.ok is False
    assert "vol" in res.detail


@pytest.mark.asyncio
async def test_play_timeout_when_device_never_idles(monkeypatch):
    """player_is_idle stays False; the 60s wall is bypassed by stubbing
    time.monotonic to advance fast."""
    cast = _make_cast("Living Room", status_idle=False)
    _install_fake(monkeypatch, devices=["Living Room"], cast=cast)

    import otto_voice.media_server.playback as pb

    state = {"calls": 0}

    def _fast_mono():
        state["calls"] += 1
        return state["calls"] * 70.0  # immediately exceeds 60s budget

    monkeypatch.setattr(pb.time, "monotonic", _fast_mono)
    monkeypatch.setattr(pb.time, "sleep", lambda _s: None)

    p = ChromecastPlayer(discover_timeout=0)
    res = await p.play("Living Room", "http://x", content_type="audio/mpeg", volume=10)
    assert res.ok is False
    assert res.detail == "playback timeout"


@pytest.mark.asyncio
async def test_play_volume_clamped_above_100(monkeypatch):
    cast = _make_cast("Living Room")
    _install_fake(monkeypatch, devices=["Living Room"], cast=cast)
    p = ChromecastPlayer(discover_timeout=0)
    await p.play("Living Room", "http://x", content_type="audio/mpeg", volume=999)
    cast.set_volume.assert_called_once_with(1.0)


@pytest.mark.asyncio
async def test_play_volume_clamped_below_zero(monkeypatch):
    cast = _make_cast("Living Room")
    _install_fake(monkeypatch, devices=["Living Room"], cast=cast)
    p = ChromecastPlayer(discover_timeout=0)
    await p.play("Living Room", "http://x", content_type="audio/mpeg", volume=-50)
    cast.set_volume.assert_called_once_with(0.0)


@pytest.mark.asyncio
async def test_play_idle_loop_iterates_then_exits(monkeypatch):
    """player_is_idle starts False and flips True on the next read so the
    while-loop body executes at least once before the natural exit."""
    cast = _make_cast("Living Room", status_idle=False)
    state = {"reads": 0}

    class _Status:
        player_is_playing = True  # already playing -> phase 1 is a no-op

        @property
        def player_is_idle(self):
            state["reads"] += 1
            return state["reads"] > 1  # False on first read, True after

    cast.media_controller.status = _Status()
    _install_fake(monkeypatch, devices=["Living Room"], cast=cast)

    import otto_voice.media_server.playback as pb
    monkeypatch.setattr(pb.time, "sleep", lambda _s: None)

    p = ChromecastPlayer(discover_timeout=0)
    res = await p.play("Living Room", "http://x", content_type="audio/mpeg", volume=10)
    assert res.ok is True
    assert state["reads"] >= 2  # we entered the loop and exited cleanly


@pytest.mark.asyncio
async def test_play_waits_for_playback_to_start(monkeypatch):
    """player_is_playing is False on the first read (stale IDLE from the
    previous clip) then flips True, so phase 1 waits for the clip to start
    before the end-of-stream wait — closing the self-echo window."""
    state = {"reads": 0}

    class _Status:
        player_is_idle = True  # phase 2 returns once we're playing

        @property
        def player_is_playing(self):
            state["reads"] += 1
            return state["reads"] > 1  # False first, True after

    cast = _make_cast("Living Room")
    cast.media_controller.status = _Status()
    _install_fake(monkeypatch, devices=["Living Room"], cast=cast)

    import otto_voice.media_server.playback as pb
    monkeypatch.setattr(pb.time, "sleep", lambda _s: None)

    p = ChromecastPlayer(discover_timeout=0)
    res = await p.play("Living Room", "http://x", content_type="audio/mpeg", volume=10)
    assert res.ok is True
    assert state["reads"] >= 2  # entered the phase-1 wait, then proceeded


@pytest.mark.asyncio
async def test_play_falls_through_when_playback_never_starts(monkeypatch):
    """If the device is never observed PLAYING, phase 1 breaks after the
    start timeout and phase 2 (already idle) completes the call."""
    cast = _make_cast("Living Room", playing=False, status_idle=True)
    _install_fake(monkeypatch, devices=["Living Room"], cast=cast)

    import otto_voice.media_server.playback as pb
    state = {"calls": 0}

    def _fast_mono():
        state["calls"] += 1
        return state["calls"] * 70.0  # blow past the 5s start budget at once

    monkeypatch.setattr(pb.time, "monotonic", _fast_mono)
    monkeypatch.setattr(pb.time, "sleep", lambda _s: None)

    p = ChromecastPlayer(discover_timeout=0)
    res = await p.play("Living Room", "http://x", content_type="audio/mpeg", volume=10)
    assert res.ok is True


@pytest.mark.asyncio
async def test_play_disconnects_cast_and_swallows_disconnect_error(monkeypatch):
    """Cleanup disconnects the cast (so no zombie socket worker is left)
    and swallows a disconnect error. The shared browser keeps running."""
    cast = _make_cast("Living Room", raise_on_disconnect=True)
    _install_fake(monkeypatch, devices=["Living Room"], cast=cast)
    p = ChromecastPlayer(discover_timeout=0)
    res = await p.play("Living Room", "http://x", content_type="audio/mpeg", volume=10)
    assert res.ok is True
    # Cleanup ran despite the error, and used the real API shape
    # (`timeout=`, not the old `blocking=`) so the socket worker is stopped
    # and joined rather than left reconnecting.
    cast.disconnect.assert_called_once_with(timeout=5.0)
    assert p._browser is not None  # type: ignore[attr-defined]  # browser persists


@pytest.mark.asyncio
async def test_play_returns_after_expected_duration_when_idle_is_late(monkeypatch):
    """A receiver can report IDLE many seconds late; with an expected_ms
    bound, play() returns after the clip's duration (+grace) instead of
    holding the turn open waiting for the stale IDLE."""
    cast = _make_cast("Living Room", status_idle=False)  # never reports idle
    _install_fake(monkeypatch, devices=["Living Room"], cast=cast)

    import otto_voice.media_server.playback as pb
    state = {"calls": 0}

    def _mono():
        state["calls"] += 1
        return state["calls"] * 2.0  # advance 2s per read -> deadline reached

    monkeypatch.setattr(pb.time, "monotonic", _mono)
    monkeypatch.setattr(pb.time, "sleep", lambda _s: None)

    p = ChromecastPlayer(discover_timeout=0)
    res = await p.play(
        "Living Room", "http://x", content_type="audio/mpeg", volume=10, expected_ms=500
    )
    assert res.ok is True  # bounded by expected_ms + grace, not the missing IDLE
