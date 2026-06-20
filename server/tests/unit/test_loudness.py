"""Tests for the ambient room-loudness monitor (CAP-R36)."""
import math

from otto_voice.capture.loudness import LoudnessMonitor


def _tone(amp: int, n: int = 1600) -> bytes:
    out = bytearray()
    for i in range(n):
        v = int(amp * math.sin(2 * math.pi * 440 * i / 16000))
        out += int(v).to_bytes(2, "little", signed=True)
    return bytes(out)


class _FakeClock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


def test_first_frame_is_always_sampled():
    """@req CAP-R36: the very first observed frame produces a sample."""
    clock = _FakeClock()
    mon = LoudnessMonitor(measure_interval_seconds=30.0, clock=clock)
    rms = mon.observe(_tone(8000))
    assert rms is not None and rms > 0
    assert mon.current_rms == rms


def test_skips_frames_within_the_interval():
    """@req CAP-R36: between sampling ticks observe() is a cheap no-op
    (returns None, leaves the estimate unchanged)."""
    clock = _FakeClock()
    mon = LoudnessMonitor(measure_interval_seconds=30.0, clock=clock)
    first = mon.observe(_tone(8000))
    clock.t = 10.0  # still inside the 30 s window
    assert mon.observe(_tone(100)) is None
    assert mon.current_rms == first


def test_resamples_after_the_interval_and_smooths():
    """@req CAP-R36: a frame past the interval is sampled and EMA-smoothed
    toward the new level."""
    clock = _FakeClock()
    mon = LoudnessMonitor(measure_interval_seconds=30.0, smoothing_alpha=0.5, clock=clock)
    loud = mon.observe(_tone(16000))
    clock.t = 31.0
    quiet = mon.observe(_tone(0))  # silence
    assert quiet is not None
    # EMA with alpha=0.5 halves toward the new (zero) level.
    assert quiet < loud
    assert math.isclose(quiet, 0.5 * loud, rel_tol=1e-6)


def test_measure_and_report_intervals_are_independent():
    """@req CAP-R36: a short report interval surfaces the current estimate
    on its own cadence, between (longer) measure ticks."""
    clock = _FakeClock()
    mon = LoudnessMonitor(
        measure_interval_seconds=60.0, report_interval_seconds=10.0, clock=clock
    )
    first = mon.observe(_tone(8000))  # measures + reports on the first frame
    assert first is not None
    clock.t = 5.0   # before either interval
    assert mon.observe(_tone(8000)) is None
    clock.t = 12.0  # report interval elapsed, measure interval not
    again = mon.observe(_tone(100))
    assert again == first  # reported the unchanged (not re-measured) estimate


def test_reports_default_to_measure_cadence():
    """@req CAP-R36: omitting report_interval_seconds reports on the measure
    cadence."""
    clock = _FakeClock()
    mon = LoudnessMonitor(measure_interval_seconds=30.0, clock=clock)
    assert mon.observe(_tone(8000)) is not None
    clock.t = 15.0
    assert mon.observe(_tone(8000)) is None
    clock.t = 31.0
    assert mon.observe(_tone(8000)) is not None
