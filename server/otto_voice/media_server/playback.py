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


@dataclass(slots=True)
class PlaybackResult:
    ok: bool
    detail: str = ""


class Player(Protocol):
    async def list_devices(self) -> list[str]: ...
    async def play(self, friendly_name: str, url: str, *, content_type: str, volume: int) -> PlaybackResult: ...


class FakePlayer:
    """Test player. Records every call and resolves immediately."""

    def __init__(self, devices: list[str] | None = None) -> None:
        self.devices = devices or ["Living Room speaker", "Kitchen speaker"]
        self.calls: list[tuple[str, str, str, int]] = []

    async def list_devices(self) -> list[str]:
        return list(self.devices)

    async def play(self, friendly_name: str, url: str, *, content_type: str, volume: int) -> PlaybackResult:
        if friendly_name not in self.devices:
            return PlaybackResult(False, f"unknown device {friendly_name}")
        self.calls.append((friendly_name, url, content_type, volume))
        return PlaybackResult(True)


class ChromecastPlayer:
    def __init__(self) -> None:
        self._cached: list[str] = []

    async def list_devices(self) -> list[str]:
        names = await asyncio.to_thread(self._discover_names)
        self._cached = names
        return names

    @staticmethod
    def _discover_names() -> list[str]:
        try:
            import pychromecast  # type: ignore
        except Exception as e:  # pragma: no cover
            log.warning("pychromecast import failed: %s", e)
            return []
        casts, browser = pychromecast.get_chromecasts(timeout=5.0)
        names = [c.name for c in casts]
        try:
            browser.stop_discovery()
        except Exception:
            pass
        return names

    async def play(
        self,
        friendly_name: str,
        url: str,
        *,
        content_type: str,
        volume: int,
    ) -> PlaybackResult:
        return await asyncio.to_thread(self._play_blocking, friendly_name, url, content_type, volume)

    @staticmethod
    def _play_blocking(name: str, url: str, content_type: str, volume: int) -> PlaybackResult:
        try:
            import pychromecast  # type: ignore
        except Exception as e:  # pragma: no cover
            return PlaybackResult(False, f"pychromecast missing: {e}")
        try:
            casts, browser = pychromecast.get_listed_chromecasts(friendly_names=[name], timeout=5.0)
            if not casts:
                return PlaybackResult(False, f"device {name!r} not discovered")
            cast = casts[0]
            cast.wait()
            cast.set_volume(max(0.0, min(1.0, volume / 100.0)))
            mc = cast.media_controller
            mc.play_media(url, content_type)
            mc.block_until_active(timeout=5.0)
            # Wait for end-of-stream.
            t0 = time.monotonic()
            while not mc.status.player_is_idle:
                time.sleep(0.5)
                if time.monotonic() - t0 > 60:
                    return PlaybackResult(False, "playback timeout")
            try:
                browser.stop_discovery()
            except Exception:
                pass
            return PlaybackResult(True)
        except Exception as e:
            return PlaybackResult(False, str(e))
