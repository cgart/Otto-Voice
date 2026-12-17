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
# Bound on total time spent in one play() call (including one retry).
# discovery_timeout + _PLAY_START_TIMEOUT_S + max_expected + _PLAY_GRACE_S
# = ~5 + 5 + 60 + 3 ≈ 73 s, rounded up.
_MAX_PLAY_WALL_S = 80.0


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
            return self._start_browser_locked()

    def _start_browser_locked(self) -> bool:
        """Create and start a fresh browser + Zeroconf instance.

        Caller must hold `self._lock`. Sets `self._started` to True.
        """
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
        self._browser = CastBrowser(
            SimpleCastListener(
                add_callback=lambda *a: None,
                remove_callback=lambda *a: None,
                update_callback=lambda *a: None,
            ),
            self._zconf,
        )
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

    def _restart_browser(self) -> None:
        """Close the current browser + Zeroconf and start fresh ones.

        Thread-safe: holds `self._lock` so a concurrent list/play does
        not observe or use a half-closed Zeroconf instance.
        """
        with self._lock:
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
            self._started = False
            self._warmed = False
            self._start_browser_locked()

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
        with self._lock:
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
        """Find the device's CastInfo in the cache, polling for up to
        `_discover_timeout` in case discovery hasn't completed yet."""
        info = self._find_info(name)
        if info is not None:
            return info
        deadline = time.monotonic() + self._discover_timeout
        while time.monotonic() < deadline:
            time.sleep(0.2)
            info = self._find_info(name)
            if info is not None:
                return info
        return None

    def _play_one_attempt(
        self,
        name: str,
        url: str,
        content_type: str,
        volume: int,
        expected_ms: int | None,
        t_start: float,
        pychromecast,
    ) -> tuple[PlaybackResult | None, object | None]:
        """Single raw play attempt: connect → play → wait → detect failure.

        Returns `(result, cast)` where `cast` is the connected device
        (for cleanup).  When `result` is None the attempt was aborted
        because the wall-clock budget was exhausted.
        """
        # Check wall-clock budget.
        if time.monotonic() - t_start > _MAX_PLAY_WALL_S:
            return None, None

        info = self._resolve_info(name)
        if info is None:
            known = ", ".join(sorted(self._discovered_names())) or "none"
            return PlaybackResult(False, f"device {name!r} not discovered (known: {known})"), None

        cast = None
        try:
            cast = pychromecast.get_chromecast_from_cast_info(info, self._zconf)
            cast.wait()
            cast.set_volume(max(0.0, min(1.0, volume / 100.0)))
            mc = cast.media_controller
            t_play = time.monotonic()
            mc.play_media(url, content_type)
            mc.block_until_active(timeout=5.0)

            # Phase 1: wait until the NEW clip is actually playing.
            # Before the first media-status push after play_media, the
            # status may still reflect the PREVIOUS clip (IDLE / FINISHED).
            # We wait for either:
            #   a) player_is_playing → success, proceed to phase 2
            #   b) IDLE with idle_reason ERROR for the NEW clip → failure
            #   c) start timeout → check final state to decide
            saw_playing = False
            phase1_fail_reason = ""
            while not mc.status.player_is_playing:
                if time.monotonic() - t_play > _PLAY_START_TIMEOUT_S:
                    break
                # Check for early ERROR idle on the new clip (post-play_media
                # status that isn't the stale previous clip).
                if mc.status.player_is_idle and mc.status.idle_reason == "ERROR":
                    # Only trust this if the content_id matches our URL, or
                    # if it's the first status update after play (the stale
                    # clip's content_id would be different).
                    cid = mc.status.content_id
                    if cid and url in (cid, cid.rstrip("/")):
                        phase1_fail_reason = (
                            f"IDLE/ERROR on new clip (idle_reason=ERROR, "
                            f"player_state={mc.status.player_state})"
                        )
                        break
                    # Also treat any ERROR where content_id is None (race
                    # before the receiver sets it) as a failure — the
                    # previous clip should have been FINISHED, not ERROR.
                    if cid is None:
                        phase1_fail_reason = (
                            f"IDLE/ERROR before content_id set "
                            f"(idle_reason=ERROR, player_state={mc.status.player_state})"
                        )
                        break
                time.sleep(0.1)

            if phase1_fail_reason:
                log.warning(
                    "Cast playback failed on %r: %s",
                    name,
                    phase1_fail_reason,
                )
                return PlaybackResult(False, phase1_fail_reason), cast

            saw_playing = mc.status.player_is_playing

            # If we never saw PLAYING, check whether we should fail.
            if not saw_playing:
                # After the start timeout, if the receiver is IDLE/ERROR,
                # treat it as a failure.  If it's IDLE/FINISHED with a
                # different content_id, that's the stale previous clip
                # (we break in phase 1 without failing for that — it's
                # the "ultra-short/cached clip" legacy case).
                if mc.status.player_is_idle and mc.status.idle_reason == "ERROR":
                    cid = mc.status.content_id or ""
                    if url in cid or cid in url:
                        reason = (
                            f"never reached PLAYING, ended IDLE/ERROR "
                            f"(player_state={mc.status.player_state}, "
                            f"idle_reason={mc.status.idle_reason})"
                        )
                        log.warning("Cast playback failed on %r: %s", name, reason)
                        return PlaybackResult(False, reason), cast
                    # content_id doesn't match — stale previous clip.
                    # Fall through to phase 2.
                else:
                    # Never saw PLAYING but also not IDLE. Could be
                    # BUFFERING that timed out, or a very slow receiver.
                    # Treat as failure — we break after the start timeout.
                    reason = (
                        f"never reached PLAYING within {_PLAY_START_TIMEOUT_S}s "
                        f"(player_state={mc.status.player_state})"
                    )
                    log.warning("Cast playback failed on %r: %s", name, reason)
                    return PlaybackResult(False, reason), cast

            # Phase 2: wait for end-of-stream, bounded by the clip's
            # expected duration.
            deadline = (
                t_play + expected_ms / 1000.0 + _PLAY_GRACE_S if expected_ms else None
            )
            t1 = time.monotonic()
            while not mc.status.player_is_idle:
                if deadline is not None and time.monotonic() >= deadline:
                    break
                if time.monotonic() - t1 > _PLAY_FINISH_TIMEOUT_S:
                    return PlaybackResult(False, "playback timeout"), cast
                time.sleep(0.25)

            # Final check: if we ended IDLE with ERROR (can happen if the
            # receiver crashed mid-stream), report failure.
            if mc.status.player_is_idle and mc.status.idle_reason == "ERROR":
                cid = mc.status.content_id or ""
                if url in cid or cid in url:
                    reason = (
                        f"playback ended IDLE/ERROR "
                        f"(player_state={mc.status.player_state}, "
                        f"idle_reason={mc.status.idle_reason})"
                    )
                    log.warning("Cast playback failed on %r: %s", name, reason)
                    return PlaybackResult(False, reason), cast

            return PlaybackResult(True), cast
        except Exception as e:
            log.warning("Cast playback exception on %r: %s", name, e)
            return PlaybackResult(False, str(e)), cast

    def _play_blocking(
        self, name: str, url: str, content_type: str, volume: int, expected_ms: int | None = None
    ) -> PlaybackResult:
        """Play a clip on a named device with one retry on failure.

        On any failure (connection error, device unreachable, receiver
        reports ERROR, never reaches PLAYING):
        1. Stop the current browser + Zeroconf and start fresh ones.
        2. Wait (poll) for the device to appear in the new browser cache.
        3. Reconnect and retry the play exactly once.

        Never retries more than once per clip.  Wall-clock budget is
        bounded by _MAX_PLAY_WALL_S.
        """
        try:
            import pychromecast  # type: ignore
        except Exception as e:  # pragma: no cover
            return PlaybackResult(False, f"pychromecast missing: {e}")
        if not self._ensure_browser():
            return PlaybackResult(False, "cast discovery unavailable")

        t_start = time.monotonic()

        # --- first attempt ---
        result, cast = self._play_one_attempt(
            name, url, content_type, volume, expected_ms, t_start, pychromecast
        )
        ChromecastPlayer._cleanup_cast(cast)

        if result is None:
            return PlaybackResult(False, "playback wall-time budget exhausted")
        if result.ok:
            return result

        # --- retry once ---
        first_detail = result.detail
        log.info(
            "Cast playback retry for %r after: %s",
            name,
            first_detail,
        )

        # Restart browser + Zeroconf for a completely fresh discovery
        # state.  Evicting the device from the old browser cache is not
        # enough: Zeroconf won't re-announce a service just because we
        # deleted it, so the retry would usually fail.
        self._restart_browser()

        result2, cast2 = self._play_one_attempt(
            name, url, content_type, volume, expected_ms, t_start, pychromecast
        )
        ChromecastPlayer._cleanup_cast(cast2)

        if result2 is None:
            return PlaybackResult(False, f"retry budget exhausted; first: {first_detail}")

        if result2.ok:
            log.info("Cast playback retry succeeded for %r", name)
        else:
            log.warning(
                "Cast playback retry failed for %r: %s (first: %s)",
                name,
                result2.detail,
                first_detail,
            )
        return result2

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

