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

    Two independent cadences:
      * *measure* — `observe(pcm16)` computes an RMS and updates the
        EMA-smoothed `current_rms` at most once per
        `measure_interval_seconds` (a CPU saver; between ticks it does
        not touch the audio).
      * *report* — `observe` returns the current smoothed RMS at most
        once per `report_interval_seconds` (so the caller logs /
        broadcasts it on that cadence), else ``None``.

    The two cadences are decoupled: you can measure often (responsive
    auto-volume) while reporting rarely (quiet logs), or vice versa.
    """

    def __init__(
        self,
        *,
        measure_interval_seconds: float,
        report_interval_seconds: float | None = None,
        smoothing_alpha: float = 0.4,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._measure_interval = measure_interval_seconds
        # Default the report cadence to the measure cadence.
        self._report_interval = (
            report_interval_seconds
            if report_interval_seconds is not None
            else measure_interval_seconds
        )
        self._alpha = smoothing_alpha
        self._clock = clock
        self._last_measure_at: float | None = None
        self._last_report_at: float | None = None
        self.current_rms: float | None = None

    def observe(self, pcm16: bytes) -> float | None:
        now = self._clock()
        # Measure: refresh the smoothed estimate on the measure cadence.
        if self._last_measure_at is None or now - self._last_measure_at >= self._measure_interval:
            self._last_measure_at = now
            rms = rms_energy(pcm16)
            if self.current_rms is None:
                self.current_rms = rms
            else:
                self.current_rms = self._alpha * rms + (1.0 - self._alpha) * self.current_rms
        # Report: surface the current estimate on the report cadence.
        if self.current_rms is not None and (
            self._last_report_at is None or now - self._last_report_at >= self._report_interval
        ):
            self._last_report_at = now
            return self.current_rms
        return None
