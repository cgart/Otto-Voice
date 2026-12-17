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

import logging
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


def _make_cast(name: str, *, status_idle=True, playing=True, raise_on_set_volume=False, raise_on_disconnect=False,
               idle_reason=None, content_id=None, player_state="PLAYING"):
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
    mc.status.idle_reason = idle_reason  # None = not idle / FINISHED
    mc.status.content_id = content_id
    mc.status.player_state = player_state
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
    # The connect exception triggers a retry (evict + re-discover), which
    # also fails because the evicted device doesn't reappear.
    _install_fake(monkeypatch, devices=["Living Room"], get_raises=RuntimeError("connect boom"))
    p = ChromecastPlayer(discover_timeout=0)
    res = await p.play("Living Room", "http://x", content_type="audio/mpeg", volume=10)
    assert res.ok is False
    # The first attempt's exception is logged; the retry fails with
    # "not discovered" after eviction.
    assert "connect boom" in res.detail or "not discovered" in res.detail


@pytest.mark.asyncio
async def test_play_internal_exception_returns_failure(monkeypatch):
    # Internal exception (set_volume) triggers retry; the evicted device
    # won't be rediscovered in the fake browser.
    cast = _make_cast("Living Room", raise_on_set_volume=True)
    _install_fake(monkeypatch, devices=["Living Room"], cast=cast)
    p = ChromecastPlayer(discover_timeout=0)
    res = await p.play("Living Room", "http://x", content_type="audio/mpeg", volume=10)
    assert res.ok is False
    assert "vol" in res.detail or "not discovered" in res.detail


@pytest.mark.asyncio
async def test_play_timeout_when_device_never_idles(monkeypatch):
    """player_is_idle stays False; the 60s wall triggers playback timeout
    in phase 2.  The retry also times out."""
    cast = _make_cast("Living Room", status_idle=False, playing=True)
    _install_fake(monkeypatch, devices=["Living Room"], cast=cast)

    import otto_voice.media_server.playback as pb

    t = [0.0]

    def _fast_mono():
        t[0] += 70.0  # immediately exceeds 60s budget
        return t[0]

    monkeypatch.setattr(pb.time, "monotonic", _fast_mono)
    monkeypatch.setattr(pb.time, "sleep", lambda _s: None)

    p = ChromecastPlayer(discover_timeout=0)
    res = await p.play("Living Room", "http://x", content_type="audio/mpeg", volume=10)
    assert res.ok is False
    assert "playback timeout" in res.detail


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
    cast = _make_cast("Living Room", status_idle=False, playing=True)
    state = {"reads": 0}

    class _Status:
        player_is_playing = True  # already playing -> phase 1 is a no-op
        idle_reason = None
        content_id = None
        player_state = "PLAYING"

        @property
        def player_is_idle(self):
            state["reads"] += 1
            if state["reads"] > 1:
                type(self).player_state = "IDLE"
                type(self).idle_reason = "FINISHED"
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
        idle_reason = "FINISHED"  # stale previous clip, not ERROR
        content_id = "http://old-clip"  # different from the new URL
        player_state = "IDLE"

        @property
        def player_is_playing(self):
            state["reads"] += 1
            if state["reads"] > 1:
                type(self).player_state = "PLAYING"
                type(self).idle_reason = None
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
    """If the device is never observed PLAYING and never goes ERROR,
    phase 1 times out and the attempt fails (it's a stale connection).
    The retry also fails, so the result is False."""
    cast = _make_cast("Living Room", playing=False, status_idle=True,
                       idle_reason="FINISHED", content_id="http://old",
                       player_state="IDLE")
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
    # Now correctly reports failure — never reached PLAYING.
    assert res.ok is False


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


# ---------- new: ERROR detection, retry, and short-clip handling ------------


@pytest.mark.asyncio
async def test_idle_error_on_new_clip_fails_first_attempt(monkeypatch):
    """After play_media, if the receiver reports IDLE with idle_reason=ERROR
    and content_id matches the URL we just sent, phase 1 fails immediately."""
    url = "http://x/y.mp3"
    cast = _make_cast("Living Room", playing=False, status_idle=True,
                       idle_reason="ERROR", content_id=url,
                       player_state="IDLE")
    _install_fake(monkeypatch, devices=["Living Room"], cast=cast)

    import otto_voice.media_server.playback as pb
    monkeypatch.setattr(pb.time, "sleep", lambda _s: None)

    p = ChromecastPlayer(discover_timeout=0)
    res = await p.play("Living Room", url, content_type="audio/mpeg", volume=50)
    # First attempt fails with IDLE/ERROR; retry also fails (device evicted).
    assert res.ok is False
    assert "IDLE/ERROR" in res.detail or "not discovered" in res.detail


@pytest.mark.asyncio
async def test_idle_error_retry_succeeds(monkeypatch):
    """First attempt hits IDLE/ERROR (stale connection).  The retry after
    eviction + fresh discovery succeeds."""
    url = "http://x/y.mp3"
    # Build TWO casts — the first is broken, the second works.
    cast_bad = _make_cast("Living Room", playing=False, status_idle=True,
                           idle_reason="ERROR", content_id=url,
                           player_state="IDLE")
    cast_good = _make_cast("Living Room", playing=True, status_idle=True,
                            idle_reason="FINISHED", content_id=url,
                            player_state="IDLE")

    # The fake needs to return cast_bad on the first
    # get_chromecast_from_cast_info call, then cast_good on the second.
    info_living = SimpleNamespace(friendly_name="Living Room")

    class _FakeBrowserRetry:
        def __init__(self, listener, zconf):
            pass

        @property
        def devices(self):
            # Always returns the device, even after eviction.
            return {"u0": info_living}

        def start_discovery(self):
            pass

        def stop_discovery(self):
            pass

    attempts = [0]

    def _get_chromecast(info, zconf):
        attempts[0] += 1
        if attempts[0] == 1:
            return cast_bad
        return cast_good

    fake = types.ModuleType("pychromecast")
    fake.get_chromecast_from_cast_info = MagicMock(side_effect=_get_chromecast)
    disc = types.ModuleType("pychromecast.discovery")
    disc.CastBrowser = _FakeBrowserRetry
    disc.SimpleCastListener = MagicMock
    fake.discovery = disc
    monkeypatch.setitem(sys.modules, "pychromecast", fake)
    monkeypatch.setitem(sys.modules, "pychromecast.discovery", disc)
    zc = types.ModuleType("zeroconf")
    zc.Zeroconf = MagicMock
    monkeypatch.setitem(sys.modules, "zeroconf", zc)

    import otto_voice.media_server.playback as pb
    monkeypatch.setattr(pb.time, "sleep", lambda _s: None)

    p = ChromecastPlayer(discover_timeout=0)
    res = await p.play("Living Room", url, content_type="audio/mpeg", volume=50)
    # The retry with a fresh connection succeeds.
    assert res.ok is True
    assert attempts[0] == 2


@pytest.mark.asyncio
async def test_never_playing_fails_and_retries(monkeypatch):
    """Never reaches PLAYING within start timeout → failure.  Retry also
    fails (no fresh discovery in fake), final result is False."""
    cast = _make_cast("Living Room", playing=False, status_idle=False,
                       player_state="BUFFERING")
    info_living = SimpleNamespace(friendly_name="Living Room")

    class _FakeBrowserNever:
        def __init__(self, listener, zconf):
            self.devices = {"u0": info_living}

        def start_discovery(self):
            pass

        def stop_discovery(self):
            pass

    fake = types.ModuleType("pychromecast")
    fake.get_chromecast_from_cast_info = MagicMock(return_value=cast)
    disc = types.ModuleType("pychromecast.discovery")
    disc.CastBrowser = _FakeBrowserNever
    disc.SimpleCastListener = MagicMock
    fake.discovery = disc
    monkeypatch.setitem(sys.modules, "pychromecast", fake)
    monkeypatch.setitem(sys.modules, "pychromecast.discovery", disc)
    zc = types.ModuleType("zeroconf")
    zc.Zeroconf = MagicMock
    monkeypatch.setitem(sys.modules, "zeroconf", zc)

    import otto_voice.media_server.playback as pb
    t = [0.0]

    def _fast_mono():
        t[0] += 70.0  # blow past 5s start timeout immediately
        return t[0]

    monkeypatch.setattr(pb.time, "monotonic", _fast_mono)
    monkeypatch.setattr(pb.time, "sleep", lambda _s: None)

    p = ChromecastPlayer(discover_timeout=0)
    res = await p.play("Living Room", "http://x", content_type="audio/mpeg", volume=50)
    assert res.ok is False
    assert "never reached PLAYING" in res.detail or "not discovered" in res.detail


@pytest.mark.asyncio
async def test_stale_finished_idle_not_mistaken_for_error(monkeypatch):
    """When the receiver still reports IDLE/FINISHED for the PREVIOUS clip
    (different content_id), phase 1 does NOT treat that as a failure.
    Instead it waits for the new clip to start, then succeeds."""
    url = "http://new-clip.mp3"
    cast = _make_cast("Living Room", playing=False, status_idle=True,
                       idle_reason="FINISHED", content_id="http://old-clip",
                       player_state="IDLE")
    _install_fake(monkeypatch, devices=["Living Room"], cast=cast)

    import otto_voice.media_server.playback as pb

    # Status evolves: stale IDLE → PLAYING → IDLE/FINISHED (normal completion).
    state = {"phase": 0, "t": 0.0}

    def _slow_mono():
        state["t"] += 0.2
        return state["t"]

    class _Status:
        @property
        def player_is_playing(self):
            # Phase 0: stale IDLE (still reports old clip).
            # Phase 1: starts playing the new clip.
            # Phase 2: still playing.
            return state["phase"] >= 1

        @property
        def player_is_idle(self):
            # Phase 0-1: idle from old clip, then not idle while playing.
            # Phase 2: finished playing → IDLE.
            if state["phase"] == 0:
                return True  # stale IDLE
            if state["phase"] == 1:
                return False  # playing
            return True  # finished

        @property
        def idle_reason(self):
            if state["phase"] == 0:
                return "FINISHED"  # previous clip
            if state["phase"] == 2:
                return "FINISHED"  # our clip finished
            return None

        @property
        def content_id(self):
            if state["phase"] == 0:
                return "http://old-clip"
            return url  # our clip

        @property
        def player_state(self):
            if state["phase"] == 0:
                return "IDLE"
            if state["phase"] == 1:
                return "PLAYING"
            return "IDLE"

    cast.media_controller.status = _Status()

    monkeypatch.setattr(pb.time, "monotonic", _slow_mono)
    monkeypatch.setattr(pb.time, "sleep", lambda _s: None)

    p = ChromecastPlayer(discover_timeout=0)

    # We need to advance the phase during playback.  We do this by
    # replacing the sleep mock to also advance the phase after the
    # first phase-1 poll.
    poll_count = [0]
    orig_sleep = lambda _s: None

    def _advancing_sleep(s):
        poll_count[0] += 1
        if poll_count[0] == 3:  # after 3 polls, transition to playing
            state["phase"] = 1
        elif poll_count[0] >= 6:  # after a few more, transition to finished
            state["phase"] = 2

    monkeypatch.setattr(pb.time, "sleep", _advancing_sleep)

    res = await p.play("Living Room", url, content_type="audio/mpeg", volume=50)
    # Should succeed — stale IDLE/FINISHED with different content_id is
    # NOT treated as an ERROR for the new clip.
    assert res.ok is True


@pytest.mark.asyncio
async def test_connection_error_triggers_retry(monkeypatch, caplog):
    """A connection-level exception triggers a retry (logged at INFO)."""
    caplog.set_level(logging.INFO)
    _install_fake(monkeypatch, devices=["Living Room"],
                  get_raises=RuntimeError("connect boom"))
    p = ChromecastPlayer(discover_timeout=0)
    res = await p.play("Living Room", "http://x", content_type="audio/mpeg", volume=50)
    assert res.ok is False
    # The retry log should be at INFO.
    retry_logs = [r.message for r in caplog.records if "retry" in r.message.lower()]
    assert len(retry_logs) >= 1


@pytest.mark.asyncio
async def test_retry_at_most_once(monkeypatch):
    """Even when both attempts fail, we retry exactly once — never more."""
    url = "http://x/y.mp3"
    cast = _make_cast("Living Room", playing=False, status_idle=True,
                       idle_reason="ERROR", content_id=url,
                       player_state="IDLE")

    # Use a fake browser that always returns the device info (so the
    # retry can find it after eviction).
    info_living = SimpleNamespace(friendly_name="Living Room")

    class _FakeBrowserAlways:
        def __init__(self, listener, zconf):
            pass

        @property
        def devices(self):
            # Always returns the device, even after eviction.
            return {"u0": info_living}

        def start_discovery(self):
            pass

        def stop_discovery(self):
            pass

    fake = types.ModuleType("pychromecast")
    fake.get_chromecast_from_cast_info = MagicMock(return_value=cast)
    disc = types.ModuleType("pychromecast.discovery")
    disc.CastBrowser = _FakeBrowserAlways
    disc.SimpleCastListener = MagicMock
    fake.discovery = disc
    monkeypatch.setitem(sys.modules, "pychromecast", fake)
    monkeypatch.setitem(sys.modules, "pychromecast.discovery", disc)
    zc = types.ModuleType("zeroconf")
    zc.Zeroconf = MagicMock
    monkeypatch.setitem(sys.modules, "zeroconf", zc)

    import otto_voice.media_server.playback as pb
    monkeypatch.setattr(pb.time, "sleep", lambda _s: None)

    p = ChromecastPlayer(discover_timeout=0)
    # Don't warm the browser — let _play_blocking trigger _ensure_browser.
    res = await p.play("Living Room", url, content_type="audio/mpeg", volume=50)
    assert res.ok is False
    # Exactly 2 calls: first attempt + one retry.
    assert fake.get_chromecast_from_cast_info.call_count == 2


# ---------- pad_mp3_clip ---------------------------------------------------


@pytest.mark.asyncio
async def test_pad_noop_when_min_clip_ms_is_zero():
    from otto_voice.media_server._pad import pad_mp3_clip
    # Any audio, 0 min -> no padding.
    audio = b"\xff\xfb\x90\x00" * 200  # 800 bytes ≈ 50 ms
    out, dur = await pad_mp3_clip(audio, 0)
    assert out == audio  # unchanged
    assert dur > 0


@pytest.mark.asyncio
async def test_pad_noop_when_clip_long_enough():
    from otto_voice.media_server._pad import pad_mp3_clip
    # 128 kbps = 16 bytes/ms → 500 ms = 8000 bytes = 2000 × 4 bytes
    audio = b"\xff\xfb\x90\x00" * 2000  # 8000 bytes ≈ 500 ms
    out, dur = await pad_mp3_clip(audio, 500)
    assert out == audio  # unchanged — already meets 500 ms
    assert dur >= 500


@pytest.mark.asyncio
async def test_pad_short_clip_padded(monkeypatch):
    """A very short clip (< min_clip_ms) triggers ffmpeg padding.
    We mock ffmpeg to avoid requiring it in CI; the mock returns a
    longer byte string."""
    from otto_voice.media_server import _pad

    original_audio = b"\xff\xfb\x90\x00" * 10  # ~80 bytes ≈ 5 ms
    padded_audio = b"\xff\xfb\x90\x00" * 500  # ~4 kB ≈ 250 ms

    # Mock the ffmpeg subprocess to return our padded audio.
    async def _mock_pad(audio, target_ms):
        # Return 'padded' audio whose byte-length implies target_ms.
        needed_bytes = target_ms * 16  # 128 kbps = 16 bytes/ms
        return b"\x00" * needed_bytes, target_ms

    monkeypatch.setattr(_pad, "_pad_via_ffmpeg", _mock_pad)

    out, dur = await _pad.pad_mp3_clip(original_audio, 1500)
    assert len(out) > len(original_audio)  # was padded
    assert dur >= 1500  # meets the minimum


@pytest.mark.asyncio
async def test_pad_ffmpeg_failure_falls_back(monkeypatch):
    """When ffmpeg fails, the original audio is returned unchanged."""
    from otto_voice.media_server import _pad

    original = b"\xff\xfb\x90\x00" * 10  # ~5 ms

    async def _mock_fail(audio, target_ms):
        raise RuntimeError("ffmpeg not found")

    monkeypatch.setattr(_pad, "_pad_via_ffmpeg", _mock_fail)

    out, dur = await _pad.pad_mp3_clip(original, 1500)
    assert out == original  # fallback: unchanged
    assert dur > 0


# ---------- config field round-trip ----------------------------------------


def test_playback_config_min_clip_ms_default():
    from otto_voice.core.config import PlaybackConfig
    cfg = PlaybackConfig()
    assert cfg.min_clip_ms == 1500


def test_playback_config_min_clip_ms_custom():
    from otto_voice.core.config import PlaybackConfig
    cfg = PlaybackConfig(min_clip_ms=3000)
    assert cfg.min_clip_ms == 3000


def test_playback_config_min_clip_ms_zero_disables():
    from otto_voice.core.config import PlaybackConfig
    cfg = PlaybackConfig(min_clip_ms=0)
    assert cfg.min_clip_ms == 0


def test_playback_config_min_clip_ms_in_params():
    """playback.min_clip_ms appears in the parameter descriptors."""
    from otto_voice.core.config import RuntimeConfig
    from otto_voice.webadmin.params import describe_parameters
    params = describe_parameters(RuntimeConfig)
    paths = {p["path"] for p in params}
    assert "playback.min_clip_ms" in paths
    # Find the descriptor and check its metadata.
    desc = next(p for p in params if p["path"] == "playback.min_clip_ms")
    assert desc["type"] == "int"
    assert desc.get("default") == 1500
    assert desc.get("minimum") == 0
    assert desc.get("maximum") == 30000


# ---------- retry path: browser restart recovery --------------------------


@pytest.mark.asyncio
async def test_retry_restarts_browser_and_zeroconf(monkeypatch):
    """First attempt fails with IDLE/ERROR. The retry closes the old
    browser+Zeroconf, creates fresh ones, and succeeds with the new
    CastInfo discovered by the new browser."""
    url = "http://x/y.mp3"
    info_living = SimpleNamespace(friendly_name="Living Room")
    cast_bad = _make_cast("Living Room", playing=False, status_idle=True,
                           idle_reason="ERROR", content_id=url,
                           player_state="IDLE")
    cast_good = _make_cast("Living Room", playing=True, status_idle=True,
                            idle_reason="FINISHED", content_id=url,
                            player_state="IDLE")

    # Track Zeroconf instances and browser lifecycles.
    zconf_instances = []
    browser_instances = []
    stop_calls = []
    close_calls = []

    class _FakeZeroconf:
        def __init__(self):
            zconf_instances.append(self)

        def close(self):
            close_calls.append(self)

    class _FakeBrowser:
        def __init__(self, listener, zconf):
            self.devices = {"u0": info_living}
            browser_instances.append(self)

        def start_discovery(self):
            pass

        def stop_discovery(self):
            stop_calls.append(self)

    # Return cast_bad first, then cast_good.
    attempts = [0]

    def _get_chromecast(info, zconf):
        attempts[0] += 1
        if attempts[0] == 1:
            return cast_bad
        return cast_good

    fake = types.ModuleType("pychromecast")
    fake.get_chromecast_from_cast_info = MagicMock(side_effect=_get_chromecast)
    disc = types.ModuleType("pychromecast.discovery")
    disc.CastBrowser = _FakeBrowser
    disc.SimpleCastListener = MagicMock
    fake.discovery = disc
    monkeypatch.setitem(sys.modules, "pychromecast", fake)
    monkeypatch.setitem(sys.modules, "pychromecast.discovery", disc)

    zc = types.ModuleType("zeroconf")
    zc.Zeroconf = _FakeZeroconf
    monkeypatch.setitem(sys.modules, "zeroconf", zc)

    import otto_voice.media_server.playback as pb
    monkeypatch.setattr(pb.time, "sleep", lambda _s: None)

    p = ChromecastPlayer(discover_timeout=0)
    res = await p.play("Living Room", url, content_type="audio/mpeg", volume=50)

    # Retry succeeded.
    assert res.ok is True
    assert attempts[0] == 2

    # The old browser was stopped and old Zeroconf was closed.
    assert len(stop_calls) == 1
    assert len(close_calls) == 1

    # A new Zeroconf and a new browser were created.
    assert len(zconf_instances) == 2
    assert len(browser_instances) == 2

    # The old instances were the ones closed/stopped.
    assert stop_calls[0] is browser_instances[0]
    assert close_calls[0] is zconf_instances[0]


@pytest.mark.asyncio
async def test_retry_device_not_rediscovered_after_restart(monkeypatch):
    """After the browser restart the target device never appears in the
    fresh browser cache, so the retry returns False with a clear detail."""
    url = "http://x/y.mp3"
    cast_bad = _make_cast("Living Room", playing=False, status_idle=True,
                           idle_reason="ERROR", content_id=url,
                           player_state="IDLE")

    # First browser has the device; the replacement browser does NOT.
    living_info = SimpleNamespace(friendly_name="Living Room")
    browser_generation = [0]

    class _FakeBrowser:
        def __init__(self, listener, zconf):
            gen = browser_generation[0]
            browser_generation[0] += 1
            # First generation has the device, second does not.
            self.devices = {"u0": living_info} if gen == 0 else {}

        def start_discovery(self):
            pass

        def stop_discovery(self):
            pass

    fake = types.ModuleType("pychromecast")
    fake.get_chromecast_from_cast_info = MagicMock(return_value=cast_bad)
    disc = types.ModuleType("pychromecast.discovery")
    disc.CastBrowser = _FakeBrowser
    disc.SimpleCastListener = MagicMock
    fake.discovery = disc
    monkeypatch.setitem(sys.modules, "pychromecast", fake)
    monkeypatch.setitem(sys.modules, "pychromecast.discovery", disc)

    zc = types.ModuleType("zeroconf")
    zc.Zeroconf = MagicMock
    monkeypatch.setitem(sys.modules, "zeroconf", zc)

    import otto_voice.media_server.playback as pb
    monkeypatch.setattr(pb.time, "sleep", lambda _s: None)

    p = ChromecastPlayer(discover_timeout=0)
    res = await p.play("Living Room", url, content_type="audio/mpeg", volume=50)

    # Both attempts fail; the second is "not discovered" after restart.
    assert res.ok is False
    assert "not discovered" in res.detail
    # The detail should mention the device name.
    assert "Living Room" in res.detail


@pytest.mark.asyncio
async def test_concurrent_list_during_restart_does_not_crash(monkeypatch):
    """A concurrent _list_blocking call while _restart_browser is running
    must not crash — the lock guarantees mutual exclusion."""
    import threading

    info_living = SimpleNamespace(friendly_name="Living Room")
    url = "http://x/y.mp3"
    cast = _make_cast("Living Room", playing=False, status_idle=True,
                       idle_reason="ERROR", content_id=url,
                       player_state="IDLE")

    # Use events to make the restart pause in the middle so the list
    # thread has a chance to observe the restart-in-progress.
    restart_entered = threading.Event()
    restart_may_continue = threading.Event()
    original_start_locked = ChromecastPlayer._start_browser_locked

    def _slow_start_browser_locked(self):
        restart_entered.set()
        restart_may_continue.wait(timeout=5.0)
        return original_start_locked(self)

    monkeypatch.setattr(
        ChromecastPlayer, "_start_browser_locked", _slow_start_browser_locked
    )

    class _FakeBrowser:
        def __init__(self, listener, zconf):
            self.devices = {"u0": info_living}

        def start_discovery(self):
            pass

        def stop_discovery(self):
            pass

    fake = types.ModuleType("pychromecast")
    fake.get_chromecast_from_cast_info = MagicMock(return_value=cast)
    disc = types.ModuleType("pychromecast.discovery")
    disc.CastBrowser = _FakeBrowser
    disc.SimpleCastListener = MagicMock
    fake.discovery = disc
    monkeypatch.setitem(sys.modules, "pychromecast", fake)
    monkeypatch.setitem(sys.modules, "pychromecast.discovery", disc)

    zc = types.ModuleType("zeroconf")
    zc.Zeroconf = MagicMock
    monkeypatch.setitem(sys.modules, "zeroconf", zc)

    import otto_voice.media_server.playback as pb
    monkeypatch.setattr(pb.time, "sleep", lambda _s: None)

    p = ChromecastPlayer(discover_timeout=0)
    # Warm the browser first.
    await p.list_devices()

    list_errors = []

    def _do_list():
        try:
            p._list_blocking()
        except Exception as exc:
            list_errors.append(exc)

    # Kick off a play in a thread (will hit restart, then pause).
    import concurrent.futures
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
        play_fut = ex.submit(
            p._play_blocking, "Living Room", url, "audio/mpeg", 50, None
        )
        # Wait until restart is in progress (holding the lock).
        assert restart_entered.wait(timeout=5.0)
        # Now try to list — this should block on the lock, not crash.
        list_fut = ex.submit(_do_list)
        # Let the restart finish.
        restart_may_continue.set()
        play_fut.result(timeout=5.0)
        list_fut.result(timeout=5.0)

    assert list_errors == []  # no crash or exception
