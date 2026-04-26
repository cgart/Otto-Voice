"""Frame-level energy + silence/end-of-utterance detection.

Spec §8.2. Pure stateful detector — no I/O, no async. Designed so the
capture session can call `update(pcm16_chunk)` for each incoming chunk
and check `should_stop()` to decide whether to seal the utterance.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np


@dataclass(slots=True)
class SilenceParams:
    fixed_threshold: float = 520.0
    speech_peak_threshold: float = 1500.0
    silence_ratio: float = 0.20
    silence_duration_ms: int = 1500
    smoothing_alpha: float = 0.2  # EMA factor for smoothed energy


def rms_energy(pcm16: bytes) -> float:
    """RMS energy of a PCM16-LE chunk. Returns 0.0 for an empty chunk."""
    if not pcm16:
        return 0.0
    arr = np.frombuffer(pcm16, dtype=np.int16).astype(np.float32)
    if arr.size == 0:
        return 0.0
    rms = float(math.sqrt(float(np.mean(arr * arr))))
    return rms


class SilenceDetector:
    """Maintains smoothed energy + dynamic threshold across a turn."""

    def __init__(self, params: SilenceParams, sample_rate_hz: int = 16000) -> None:
        self._p = params
        self._sample_rate = sample_rate_hz
        self._smoothed: float = 0.0
        self._peak: float = 0.0
        self._silence_run_ms: float = 0.0
        self._speech_seen_ms: float = 0.0

    @property
    def smoothed(self) -> float:
        return self._smoothed

    @property
    def peak(self) -> float:
        return self._peak

    @property
    def speech_duration_ms(self) -> float:
        return self._speech_seen_ms

    def threshold(self) -> float:
        if self._peak >= self._p.speech_peak_threshold:
            return max(self._p.fixed_threshold, self._peak * self._p.silence_ratio)
        return self._p.fixed_threshold

    def update(self, pcm16: bytes) -> None:
        if not pcm16:
            return
        # Process the chunk in fixed-size sub-windows so the EMA is
        # time-invariant: a long quiet chunk decays smoothed energy
        # more than a short one.
        window_ms = 20
        window_bytes = int(self._sample_rate * window_ms / 1000) * 2
        if window_bytes <= 0:
            window_bytes = len(pcm16)
        a = self._p.smoothing_alpha
        for i in range(0, len(pcm16), window_bytes):
            sub = pcm16[i : i + window_bytes]
            if not sub:
                continue
            sub_ms = (len(sub) // 2) / self._sample_rate * 1000.0
            e = rms_energy(sub)
            self._smoothed = a * e + (1.0 - a) * self._smoothed
            if self._smoothed > self._peak:
                self._peak = self._smoothed
            threshold = self.threshold()
            if self._smoothed >= threshold:
                self._speech_seen_ms += sub_ms
                self._silence_run_ms = 0.0
            else:
                self._silence_run_ms += sub_ms

    def should_stop(self) -> bool:
        return self._silence_run_ms >= self._p.silence_duration_ms

    def reset(self) -> None:
        self._smoothed = 0.0
        self._peak = 0.0
        self._silence_run_ms = 0.0
        self._speech_seen_ms = 0.0
