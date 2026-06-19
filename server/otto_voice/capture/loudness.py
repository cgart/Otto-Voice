"""Ambient room-loudness monitor for automatic volume profiles.

Spec §13 v3. Samples the incoming ambient audio at most once per
configured interval (a CPU saver — we do *not* compute RMS on every
frame) and keeps an EMA-smoothed estimate of the room's loudness. The
orchestrator feeds idle (non-turn) frames in and the `AutoProfileSelector`
reads `current_rms` to choose a playback profile.
"""
from __future__ import annotations

import time
from typing import Callable

from .silence import rms_energy


class LoudnessMonitor:
    """Tracks ambient room loudness from periodically sampled frames.

    `observe(pcm16)` is called on every ambient frame but only computes
    an RMS — and updates the estimate — when `sample_interval_seconds`
    have elapsed since the last sample. It returns the (smoothed) RMS on
    a sampling tick so the caller can log it, else ``None``.
    """

    def __init__(
        self,
        *,
        sample_interval_seconds: float,
        smoothing_alpha: float = 0.4,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._interval = sample_interval_seconds
        self._alpha = smoothing_alpha
        self._clock = clock
        self._last_sample_at: float | None = None
        self.current_rms: float | None = None

    def observe(self, pcm16: bytes) -> float | None:
        now = self._clock()
        if self._last_sample_at is not None and now - self._last_sample_at < self._interval:
            return None
        self._last_sample_at = now
        rms = rms_energy(pcm16)
        if self.current_rms is None:
            self.current_rms = rms
        else:
            self.current_rms = self._alpha * rms + (1.0 - self._alpha) * self.current_rms
        return self.current_rms
