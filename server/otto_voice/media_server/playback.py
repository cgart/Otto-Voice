"""Chromecast / Google Nest playback adapter.

Wraps `pychromecast`. The library is sync; we run blocking calls in a
thread executor and surface a clean async interface.

We expose a Player Protocol so tests can swap in a fake player.
"""
from __future__ import annotations

import asyncio
import logging
import threading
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
    """Plays media on Chromecast/Nest devices.

    A single long-lived `CastBrowser` runs in the background and keeps a
    live map of the devices on the LAN (mDNS only — it never opens a
    connection, so no reconnecting socket workers are left behind). Both
    `list_devices` and `play` read from that cache, so playback connects
    *directly* to the already-discovered device instead of doing a fresh,
    one-shot discovery on every call. That removes the per-play discovery
    latency and the intermittent "device not discovered" misses a 5 s
    one-shot scan produced when a device was slow to answer mDNS.
    """

    def __init__(self, discover_timeout: float = 5.0) -> None:
        self._discover_timeout = discover_timeout
        self._lock = threading.Lock()
        self._zconf = None        # zeroconf.Zeroconf (lazily created)
        self._browser = None      # pychromecast.discovery.CastBrowser
        self._started = False     # browser start attempted
        self._warmed = False      # initial discovery wait done

    # --- persistent discovery -------------------------------------------

    def _ensure_browser(self) -> bool:
        """Start the long-lived `CastBrowser` once (idempotent, thread-safe).

        Returns True when a browser is available. Uses `CastBrowser`
        (not `get_chromecasts`, which connects to every device): it only
        browses mDNS, so it can run forever without hammering devices.
        """
        with self._lock:
            if self._started:
                return self._browser is not None
            self._started = True
            try:
                import zeroconf  # type: ignore
                from pychromecast.discovery import (  # type: ignore
                    CastBrowser,
                    SimpleCastListener,
                )
            except Exception as e:  # pragma: no cover - import guard
                log.warning("pychromecast import failed: %s", e)
                return False
            self._zconf = zeroconf.Zeroconf()
            self._browser = CastBrowser(SimpleCastListener(), self._zconf)
            self._browser.start_discovery()
            return True

    def _device_infos(self) -> dict:
        return dict(self._browser.devices) if self._browser is not None else {}

    def _discovered_names(self) -> list[str]:
        return [i.friendly_name for i in self._device_infos().values() if i.friendly_name]

    def _find_info(self, name: str):
        for info in self._device_infos().values():
            if info.friendly_name == name:
                return info
        return None

    def _list_blocking(self) -> list[str]:
        if not self._ensure_browser():
            return []
        # On first start, give mDNS responses a moment to arrive before the
        # first read; subsequent calls read the warm cache immediately.
        if not self._warmed:
            self._warmed = True
            time.sleep(self._discover_timeout)
        return self._discovered_names()

    async def list_devices(self) -> list[str]:
        return await asyncio.to_thread(self._list_blocking)

    def close(self) -> None:
        """Stop the background browser and close zeroconf (on shutdown)."""
        if self._browser is not None:
            try:
                self._browser.stop_discovery()
            except Exception:
                pass
        if self._zconf is not None:
            try:
                self._zconf.close()
            except Exception:
                pass
        self._browser = None
        self._zconf = None

    # --- playback -------------------------------------------------------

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

    def _resolve_info(self, name: str):
        """Find the device's CastInfo in the cache, with one short grace
        retry in case discovery hasn't caught up yet."""
        info = self._find_info(name)
        if info is None:
            time.sleep(self._discover_timeout)
            info = self._find_info(name)
        return info

    def _play_blocking(
        self, name: str, url: str, content_type: str, volume: int, expected_ms: int | None = None
    ) -> PlaybackResult:
        try:
            import pychromecast  # type: ignore
        except Exception as e:  # pragma: no cover
            return PlaybackResult(False, f"pychromecast missing: {e}")
        if not self._ensure_browser():
            return PlaybackResult(False, "cast discovery unavailable")
        info = self._resolve_info(name)
        if info is None:
            known = ", ".join(sorted(self._discovered_names())) or "none"
            return PlaybackResult(False, f"device {name!r} not discovered (known: {known})")
        cast = None
        try:
            # Connect directly to the already-discovered device — no fresh
            # one-shot discovery on the play path.
            cast = pychromecast.get_chromecast_from_cast_info(info, self._zconf)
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
            # Disconnect the cast (stops + joins its socket worker so no
            # reconnecting zombie is left). The shared browser keeps running.
            ChromecastPlayer._cleanup_cast(cast)

    @staticmethod
    def _cleanup_cast(cast: object | None) -> None:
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

