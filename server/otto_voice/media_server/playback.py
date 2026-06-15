"""Chromecast / Google Nest playback adapter.

Wraps `pychromecast`. The library is sync; we run blocking calls in a
thread executor and surface a clean async interface.

We expose a Player Protocol so tests can swap in a fake player.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Protocol

log = logging.getLogger(__name__)


# Bounds for the cast playback wait. _PLAY_START is how long to wait for a
# freshly-started clip to be observed PLAYING (clears a stale IDLE from the
# previous clip); _PLAY_FINISH caps the end-of-stream wait.
_PLAY_START_TIMEOUT_S = 5.0
_PLAY_FINISH_TIMEOUT_S = 60.0
# Extra time over the clip's expected duration to allow for cast buffering
# before we treat playback as finished (when the receiver reports IDLE late).
_PLAY_GRACE_S = 3.0


@dataclass(slots=True)
class PlaybackResult:
    ok: bool
    detail: str = ""


class Player(Protocol):
    async def list_devices(self) -> list[str]: ...
    async def play(self, friendly_name: str, url: str, *, content_type: str, volume: int, expected_ms: int | None = None) -> PlaybackResult: ...


class FakePlayer:
    """Test player. Records every call and resolves immediately."""

    def __init__(self, devices: list[str] | None = None) -> None:
        self.devices = devices or ["Living Room speaker", "Kitchen speaker"]
        self.calls: list[tuple[str, str, str, int]] = []

    async def list_devices(self) -> list[str]:
        return list(self.devices)

    async def play(self, friendly_name: str, url: str, *, content_type: str, volume: int, expected_ms: int | None = None) -> PlaybackResult:
        if friendly_name not in self.devices:
            return PlaybackResult(False, f"unknown device {friendly_name}")
        self.calls.append((friendly_name, url, content_type, volume))
        self.last_expected_ms = expected_ms
        return PlaybackResult(True)


class ChromecastPlayer:
    def __init__(self, discover_timeout: float = 5.0) -> None:
        self._cached: list[str] = []
        self._discover_timeout = discover_timeout

    async def list_devices(self) -> list[str]:
        names = await asyncio.to_thread(self._discover_names, self._discover_timeout)
        self._cached = names
        return names

    @staticmethod
    def _discover_names(timeout: float) -> list[str]:
        """List cast device friendly names via *discovery only*.

        Uses the modern `CastBrowser` (not `get_chromecasts`, which
        *connects* to every device and is deprecated): repeatedly
        connecting and dropping devices on each 30 s scan left
        reconnecting socket-worker threads behind that hammered the cast
        device. CastBrowser only browses mDNS — it never opens a
        connection.
        """
        try:
            import zeroconf  # type: ignore
            from pychromecast.discovery import (  # type: ignore
                CastBrowser,
                SimpleCastListener,
            )
        except Exception as e:  # pragma: no cover - import guard
            log.warning("pychromecast import failed: %s", e)
            return []
        zconf = zeroconf.Zeroconf()
        browser = CastBrowser(SimpleCastListener(), zconf)
        browser.start_discovery()
        try:
            time.sleep(timeout)
            names = [
                info.friendly_name
                for info in browser.devices.values()
                if info.friendly_name
            ]
        finally:
            try:
                browser.stop_discovery()
            except Exception:
                pass
            zconf.close()
        return names

    async def play(
        self,
        friendly_name: str,
        url: str,
        *,
        content_type: str,
        volume: int,
        expected_ms: int | None = None,
    ) -> PlaybackResult:
        return await asyncio.to_thread(
            self._play_blocking, friendly_name, url, content_type, volume, expected_ms
        )

    @staticmethod
    def _play_blocking(
        name: str, url: str, content_type: str, volume: int, expected_ms: int | None = None
    ) -> PlaybackResult:
        try:
            import pychromecast  # type: ignore
        except Exception as e:  # pragma: no cover
            return PlaybackResult(False, f"pychromecast missing: {e}")
        cast = None
        browser = None
        try:
            casts, browser = pychromecast.get_listed_chromecasts(friendly_names=[name], timeout=5.0)
            if not casts:
                return PlaybackResult(False, f"device {name!r} not discovered")
            cast = casts[0]
            cast.wait()
            cast.set_volume(max(0.0, min(1.0, volume / 100.0)))
            mc = cast.media_controller
            t_play = time.monotonic()
            mc.play_media(url, content_type)
            mc.block_until_active(timeout=5.0)
            # Phase 1: wait until the NEW clip is actually playing. Right
            # after play_media the media status can still report the
            # PREVIOUS clip's IDLE (reason FINISHED), so jumping straight to
            # the end-of-stream wait can return *instantly* — before any
            # audio plays. That lets the orchestrator finish the turn and
            # re-open the mic while the cast is still playing the reply, which
            # the (separate) Voice PE mic then captures as a self-echo. Wait
            # (bounded) for it to start before waiting for it to finish.
            while not mc.status.player_is_playing:
                if time.monotonic() - t_play > _PLAY_START_TIMEOUT_S:
                    break  # never observed playing (ultra-short/cached clip)
                time.sleep(0.1)
            # Phase 2: wait for end-of-stream, but bound by the clip's known
            # duration. Some receivers report IDLE many seconds late (a
            # missed status push picked up on the next periodic update),
            # which would otherwise hold the whole turn — and the device LED
            # — open. `expected_ms` (from the TTS backend) makes the wait
            # device-independent; `_PLAY_GRACE_S` covers cast buffering.
            deadline = (
                t_play + expected_ms / 1000.0 + _PLAY_GRACE_S if expected_ms else None
            )
            t1 = time.monotonic()
            while not mc.status.player_is_idle:
                if deadline is not None and time.monotonic() >= deadline:
                    break  # clip should have finished; don't wait for a late IDLE
                if time.monotonic() - t1 > _PLAY_FINISH_TIMEOUT_S:
                    return PlaybackResult(False, "playback timeout")
                time.sleep(0.25)
            return PlaybackResult(True)
        except Exception as e:
            return PlaybackResult(False, str(e))
        finally:
            # Always tear down the connection + browser so no
            # reconnecting socket-worker threads are left behind.
            ChromecastPlayer._cleanup(cast, browser)

    @staticmethod
    def _cleanup(cast: object | None, browser: object | None) -> None:
        if cast is not None:
            try:
                # `disconnect(timeout=...)` stops the socket client AND joins
                # its worker thread, so no reconnecting zombie thread is left
                # hammering the device. NOTE: pychromecast's signature is
                # `disconnect(timeout=None)` — it has NO `blocking` keyword
                # (passing one raises TypeError, which the except below would
                # swallow, silently leaving the connection — and a reconnect
                # storm — alive). `timeout` is finite so teardown can't block
                # forever.
                cast.disconnect(timeout=5.0)  # type: ignore[attr-defined]
            except Exception:
                pass
        if browser is not None:
            try:
                browser.stop_discovery()  # type: ignore[attr-defined]
            except Exception:
                pass

