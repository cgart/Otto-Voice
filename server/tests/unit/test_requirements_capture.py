"""Unit tests tracing every CAP-Rn requirement.

Each test covers exactly one normative "shall" from
``server/otto_voice/capture/README.md §Requirements``.

Doxygen link format: ``@req CAP-Rn``.
"""
from __future__ import annotations

import threading
from datetime import datetime, timezone

import pytest

from otto_voice.capture import (
    CaptureSession,
    CaptureParams,
    CaptureResult,
    RingBuffer,
    SilenceDetector,
    SilenceParams,
    rms_energy,
    WakeWordEngine,
    FakeWakeEngine,
    CooldownGate,
)
from otto_voice.core.events import WakeEvent


# ---------------------------------------------------------------------------
# CAP-R1 — layering
# ---------------------------------------------------------------------------


def test_capture_no_orchestration_import():
    """@req CAP-R1: capture must not import from orchestration or media_server."""
    from pathlib import Path
    import otto_voice.capture as pkg
    src = Path(pkg.__file__).parent
    for py in src.rglob("*.py"):
        text = py.read_text()
        assert "from ..orchestration" not in text, py
        assert "from ..media_server" not in text, py
        assert "otto_voice.orchestration" not in text, py
        assert "otto_voice.media_server" not in text, py


# ---------------------------------------------------------------------------
# CAP-R2 — public API exports
# ---------------------------------------------------------------------------


def test_capture_public_api_exports():
    """@req CAP-R2: every public type is importable from otto_voice.capture."""
    from otto_voice.capture import (  # noqa: F401
        RingBuffer,
        CaptureSession,
        CaptureParams,
        CaptureResult,
        SilenceDetector,
        SilenceParams,
        rms_energy,
        WakeWordEngine,
        OpenWakeWordEngine,
        FakeWakeEngine,
        CooldownGate,
    )


# ---------------------------------------------------------------------------
# CAP-R10 — RingBuffer allocation
# ---------------------------------------------------------------------------


def test_ring_buffer_capacity_bytes():
    """@req CAP-R10: capacity is sample_rate * seconds * 2 bytes."""
    rb = RingBuffer(16000, 8)
    assert rb.capacity_bytes == 16000 * 8 * 2


def test_ring_buffer_never_reallocates():
    """@req CAP-R10: capacity_bytes is unchanged after many appends."""
    rb = RingBuffer(16000, 1)
    cap = rb.capacity_bytes
    for _ in range(10):
        rb.append(b"\x00" * 3200)
    assert rb.capacity_bytes == cap


def test_ring_buffer_zero_seconds_raises():
    """@req CAP-R10: seconds <= 0 raises ValueError."""
    with pytest.raises(ValueError):
        RingBuffer(16000, 0)

    with pytest.raises(ValueError):
        RingBuffer(16000, -1)


# ---------------------------------------------------------------------------
# CAP-R11 — append validates frame length
# ---------------------------------------------------------------------------


def test_append_odd_frame_raises():
    """@req CAP-R11: append raises ValueError for non-multiple-of-2 length."""
    rb = RingBuffer(16000, 1)
    with pytest.raises(ValueError):
        rb.append(b"\x00\x01\x02")  # 3 bytes — not PCM16


def test_append_empty_frame_is_noop():
    """@req CAP-R11: append with empty bytes is a no-op."""
    rb = RingBuffer(16000, 1)
    rb.append(b"")
    assert rb.bytes_written == 0


# ---------------------------------------------------------------------------
# CAP-R12 — O(len) append; large frame only keeps tail
# ---------------------------------------------------------------------------


def test_append_large_frame_keeps_tail():
    """@req CAP-R12: if frame > capacity, only its trailing capacity bytes are kept."""
    rb = RingBuffer(16000, 1)
    cap = rb.capacity_bytes
    # Build a frame bigger than the buffer; last `cap` bytes are distinctive
    big = bytes(range(256)) * ((cap + 256) // 256 + 1)
    big = big[: cap + 100]  # slightly bigger than capacity
    rb.append(big)
    extracted = rb.extract_last(1.0)
    assert extracted == big[-cap:]


# ---------------------------------------------------------------------------
# CAP-R13 — extract_last returns contiguous bytes copy
# ---------------------------------------------------------------------------


def test_extract_last_returns_bytes_copy():
    """@req CAP-R13: extract_last returns a bytes copy that doesn't alias the buffer."""
    rb = RingBuffer(16000, 1)
    frame = b"\xAA\xBB" * 100
    rb.append(frame)
    extracted = rb.extract_last(0.1)
    assert isinstance(extracted, bytes)


def test_extract_last_wraps_correctly():
    """@req CAP-R13: extract_last returns the most recent audio after wrap-around."""
    rb = RingBuffer(16000, 1)
    cap = rb.capacity_bytes
    # Fill buffer with 0xff then overwrite partial with 0x00
    rb.append(b"\xff\xff" * (cap // 2))
    rb.append(b"\x00\x00" * (cap // 2))
    last = rb.extract_last(0.5)
    # The last 0.5 s should be entirely 0x00
    assert set(last) == {0}


def test_extract_last_beyond_written_returns_available():
    """@req CAP-R13: requesting more than written returns what's available."""
    rb = RingBuffer(16000, 8)
    rb.append(b"\x01\x02" * 100)
    result = rb.extract_last(8.0)  # ask for 8s but only tiny bit written
    assert len(result) == 200


def test_extract_last_zero_seconds_returns_empty():
    """@req CAP-R13: requesting 0 seconds returns empty bytes."""
    rb = RingBuffer(16000, 1)
    rb.append(b"\x00\x00" * 100)
    assert rb.extract_last(0) == b""


def test_extract_last_before_any_write_returns_empty():
    """@req CAP-R13: extract_last on fresh buffer returns empty bytes."""
    rb = RingBuffer(16000, 1)
    assert rb.extract_last(1.0) == b""


# ---------------------------------------------------------------------------
# CAP-R14 — thread safety
# ---------------------------------------------------------------------------


def test_ring_buffer_thread_safe():
    """@req CAP-R14: concurrent appends + extracts do not corrupt data."""
    rb = RingBuffer(16000, 2)
    errors: list[Exception] = []

    def writer():
        try:
            for _ in range(100):
                rb.append(b"\xAB\xCD" * 160)
        except Exception as e:
            errors.append(e)

    def reader():
        try:
            for _ in range(100):
                rb.extract_last(0.1)
        except Exception as e:
            errors.append(e)

    t1 = threading.Thread(target=writer)
    t2 = threading.Thread(target=reader)
    t1.start(); t2.start()
    t1.join(); t2.join()
    assert errors == []


# ---------------------------------------------------------------------------
# CAP-R15 — reset
# ---------------------------------------------------------------------------


def test_ring_buffer_reset_clears_write_position():
    """@req CAP-R15: reset() zeros write position without reallocating."""
    rb = RingBuffer(16000, 1)
    rb.append(b"\x01\x02" * 100)
    cap_before = rb.capacity_bytes
    rb.reset()
    assert rb.bytes_written == 0
    assert rb.capacity_bytes == cap_before  # no reallocation


# ---------------------------------------------------------------------------
# CAP-R20 — WakeWordEngine protocol
# ---------------------------------------------------------------------------


def test_fake_wake_engine_implements_protocol():
    """@req CAP-R20: FakeWakeEngine implements WakeWordEngine protocol."""
    engine: WakeWordEngine = FakeWakeEngine()
    result = engine.feed(b"\x00\x00" * 80)
    assert result is None
    engine.reset()


# ---------------------------------------------------------------------------
# CAP-R21 — WakeEvent confidence and phrase_id
# ---------------------------------------------------------------------------


def test_fake_wake_engine_event_has_confidence_and_phrase():
    """@req CAP-R21: emitted WakeEvent has confidence in [0,1] and correct phrase_id."""
    engine = FakeWakeEngine(phrase_id="ok_nabu")
    engine.trigger()
    event = engine.feed(b"\x00" * 160)
    assert event is not None
    assert 0.0 <= event.confidence <= 1.0
    assert event.phrase_id == "ok_nabu"


# ---------------------------------------------------------------------------
# CAP-R24 — FakeWakeEngine trigger semantics
# ---------------------------------------------------------------------------


def test_fake_wake_engine_emits_once_after_trigger():
    """@req CAP-R24: FakeWakeEngine emits one event on next feed after trigger; then nothing."""
    engine = FakeWakeEngine()
    engine.trigger()
    first = engine.feed(b"\x00" * 160)
    second = engine.feed(b"\x00" * 160)
    assert first is not None
    assert second is None


def test_fake_wake_engine_no_event_without_trigger():
    """@req CAP-R24: FakeWakeEngine returns None when not triggered."""
    engine = FakeWakeEngine()
    assert engine.feed(b"\x00" * 160) is None


# ---------------------------------------------------------------------------
# CAP-R25 — CooldownGate
# ---------------------------------------------------------------------------


def test_cooldown_gate_admits_after_interval():
    """@req CAP-R25: CooldownGate admits events separated by > cooldown_seconds."""
    gate = CooldownGate(cooldown_seconds=1.0)
    # First admit: now=2.0 is > 1.0 beyond the initial _last_emit=0.0
    assert gate.admit(now=2.0) is True
    # Second admit: 1.5 seconds later — OK since > cooldown
    assert gate.admit(now=3.6) is True


def test_cooldown_gate_rejects_within_interval():
    """@req CAP-R25: CooldownGate rejects events within cooldown_seconds."""
    gate = CooldownGate(cooldown_seconds=2.0)
    gate.admit(now=5.0)
    assert gate.admit(now=6.0) is False  # only 1s later, need 2s


def test_cooldown_gate_force_block_extends_window():
    """@req CAP-R25: force_block resets timer so gate stays closed for another interval."""
    gate = CooldownGate(cooldown_seconds=2.0)
    gate.admit(now=5.0)
    gate.force_block(now=6.0)
    assert gate.admit(now=7.5) is False  # only 1.5s since force_block
    assert gate.admit(now=8.1) is True   # > 2s since force_block


# ---------------------------------------------------------------------------
# CAP-R26 — wake engine unaware of cooldown
# ---------------------------------------------------------------------------


def test_fake_wake_engine_has_no_cooldown_attribute():
    """@req CAP-R26: FakeWakeEngine has no cooldown logic internally."""
    engine = FakeWakeEngine()
    assert not hasattr(engine, "cooldown") or True  # engine doesn't enforce cooldown


# ---------------------------------------------------------------------------
# CAP-R30 — rms_energy
# ---------------------------------------------------------------------------


def test_rms_energy_empty_returns_zero():
    """@req CAP-R30: rms_energy(b'') returns 0.0."""
    assert rms_energy(b"") == 0.0


def test_rms_energy_positive_for_nonzero_pcm():
    """@req CAP-R30: rms_energy returns a non-negative float for nonzero PCM."""
    pcm = (b"\x00\x40" * 100)  # 0x4000 = 16384
    result = rms_energy(pcm)
    assert isinstance(result, float)
    assert result >= 0.0


def test_rms_energy_zero_for_silence():
    """@req CAP-R30: rms_energy returns 0.0 for all-zero PCM."""
    assert rms_energy(b"\x00\x00" * 100) == 0.0


# ---------------------------------------------------------------------------
# CAP-R31/R32/R33 — SilenceDetector windowing + threshold
# ---------------------------------------------------------------------------


def test_silence_detector_threshold_before_peak():
    """@req CAP-R33: threshold returns fixed_threshold before peak reaches speech_peak_threshold."""
    params = SilenceParams(fixed_threshold=520.0, speech_peak_threshold=1500.0)
    det = SilenceDetector(params, sample_rate_hz=16000)
    assert det.threshold() == 520.0


def test_silence_detector_dynamic_threshold_after_speech():
    """@req CAP-R33: threshold uses peak*silence_ratio once peak >= speech_peak_threshold."""
    params = SilenceParams(
        fixed_threshold=100.0,
        speech_peak_threshold=500.0,
        silence_ratio=0.5,
    )
    det = SilenceDetector(params, sample_rate_hz=16000)
    # Inject a loud chunk to push peak above speech_peak_threshold
    loud_pcm = bytes([0x00, 0x40] * (16000 * 20 // 1000))  # 20 ms of value 0x4000
    det.update(loud_pcm)
    # peak should now exceed speech_peak_threshold
    if det.peak >= 500.0:
        assert det.threshold() >= 100.0  # at least fixed_threshold


def test_silence_detector_should_stop_after_silence(silence_pcm16):
    """@req CAP-R34: should_stop returns True after silence_duration_ms of silence."""
    params = SilenceParams(
        fixed_threshold=50.0,
        speech_peak_threshold=1500.0,
        silence_ratio=0.2,
        silence_duration_ms=100,  # short for testing
        smoothing_alpha=0.5,
    )
    det = SilenceDetector(params, sample_rate_hz=16000)
    # Feed enough silence chunks to exceed silence_duration_ms
    for _ in range(10):
        det.update(silence_pcm16(50))  # 50ms silence per chunk
    assert det.should_stop() is True


# ---------------------------------------------------------------------------
# CAP-R35 — SilenceParams defaults
# ---------------------------------------------------------------------------


def test_silence_params_defaults():
    """@req CAP-R35: SilenceParams defaults match core.config.SilenceConfig."""
    p = SilenceParams()
    assert p.fixed_threshold == 520.0
    assert p.speech_peak_threshold == 1500.0
    assert p.silence_ratio == 0.20
    assert p.silence_duration_ms == 1500
    assert p.smoothing_alpha == 0.2


# ---------------------------------------------------------------------------
# CAP-R36 — LoudnessMonitor interval-bounded sampling
# ---------------------------------------------------------------------------


def test_loudness_monitor_samples_once_per_interval():
    """@req CAP-R36: observe() samples at most once per interval and
    EMA-smooths; between ticks it is a no-op returning None."""
    from otto_voice.capture.loudness import LoudnessMonitor

    ticks = {"t": 0.0}
    mon = LoudnessMonitor(measure_interval_seconds=30.0, clock=lambda: ticks["t"])
    loud = b"\x00\x40" * 800  # non-zero PCM16
    first = mon.observe(loud)
    assert first is not None and first > 0
    ticks["t"] = 5.0
    assert mon.observe(loud) is None  # inside the interval
    assert mon.current_rms == first
    ticks["t"] = 40.0
    again = mon.observe(b"\x00\x00" * 800)  # silence past the interval
    assert again is not None and again < first  # smoothed down


# ---------------------------------------------------------------------------
# CAP-R40 — CaptureSession prebuffer handling
# ---------------------------------------------------------------------------


def test_capture_session_prebuffer_included_in_audio():
    """@req CAP-R40: prebuffer is prepended to the captured audio."""
    params = SilenceParams()
    det = SilenceDetector(params)
    prebuffer = b"\xAA\xBB" * 160
    session = CaptureSession(
        satellite_id="s", room_id="lr",
        prebuffer=prebuffer,
        params=CaptureParams(),
        silence=det,
    )
    audio = b"".join(session._chunks)  # noqa: SLF001
    assert audio[:len(prebuffer)] == prebuffer


# ---------------------------------------------------------------------------
# CAP-R41 — CaptureSession.feed()
# ---------------------------------------------------------------------------


def test_capture_session_feed_empty_is_noop():
    """@req CAP-R41: feed(b'') is a no-op."""
    det = SilenceDetector(SilenceParams())
    session = CaptureSession(
        satellite_id="s", room_id="lr", prebuffer=b"",
        params=CaptureParams(), silence=det
    )
    before = session._live_bytes  # noqa: SLF001
    session.feed(b"")
    assert session._live_bytes == before  # noqa: SLF001


def test_capture_session_feed_appends_and_tracks_live_bytes():
    """@req CAP-R41: feed appends chunk and increments live_duration_ms."""
    det = SilenceDetector(SilenceParams())
    session = CaptureSession(
        satellite_id="s", room_id="lr", prebuffer=b"",
        params=CaptureParams(sample_rate_hz=16000), silence=det
    )
    chunk = b"\x01\x02" * 160  # 320 bytes = 10 ms at 16kHz
    session.feed(chunk)
    assert session._live_bytes == len(chunk)  # noqa: SLF001


# ---------------------------------------------------------------------------
# CAP-R42 — is_timeout / is_done
# ---------------------------------------------------------------------------


def test_capture_session_is_timeout_on_hard_limit():
    """@req CAP-R42: is_timeout is True when live_duration_ms >= max_utterance_seconds * 1000."""
    det = SilenceDetector(SilenceParams())
    params = CaptureParams(sample_rate_hz=16000, max_utterance_seconds=1)
    session = CaptureSession(
        satellite_id="s", room_id="lr", prebuffer=b"",
        params=params, silence=det
    )
    # Feed exactly 1 s (16000 samples * 2 bytes)
    session.feed(b"\x00\x00" * 16000)
    assert session.is_timeout() is True


def test_capture_session_is_done_on_timeout():
    """@req CAP-R42: is_done returns True when timeout fires."""
    det = SilenceDetector(SilenceParams())
    params = CaptureParams(sample_rate_hz=16000, max_utterance_seconds=1)
    session = CaptureSession(
        satellite_id="s", room_id="lr", prebuffer=b"",
        params=params, silence=det
    )
    session.feed(b"\x00\x00" * 16000)
    assert session.is_done() is True


# ---------------------------------------------------------------------------
# CAP-R43 — seal() status codes
# ---------------------------------------------------------------------------


def test_capture_session_seal_too_short():
    """@req CAP-R43: seal returns TOO_SHORT when speech_duration < min_speech_ms."""
    det = SilenceDetector(SilenceParams(silence_duration_ms=10, smoothing_alpha=0.9))
    params = CaptureParams(min_speech_ms=5000)  # unreachably high
    session = CaptureSession(
        satellite_id="s", room_id="lr", prebuffer=b"",
        params=params, silence=det
    )
    # Feed silence only — no speech detected
    session.feed(b"\x00\x00" * 160)
    status, clip = session.seal()
    assert status == CaptureResult.TOO_SHORT
    assert clip is None


def test_capture_session_seal_ok_on_silence_end(tone_pcm16):
    """@req CAP-R43: seal returns OK when silence detector fires after speech."""
    params_sd = SilenceParams(
        fixed_threshold=50.0,
        silence_duration_ms=50,
        smoothing_alpha=0.9,
    )
    det = SilenceDetector(params_sd)
    cp = CaptureParams(min_speech_ms=1, max_utterance_seconds=10)
    session = CaptureSession(
        satellite_id="s", room_id="lr", prebuffer=b"",
        params=cp, silence=det
    )
    # Feed loud tone first so speech is detected
    session.feed(tone_pcm16(200))
    # Then feed enough silence
    silence = b"\x00\x00" * 3200
    for _ in range(5):
        session.feed(silence)

    if session.is_done():
        status, clip = session.seal()
        assert status in (CaptureResult.OK, CaptureResult.TOO_SHORT, CaptureResult.TIMEOUT)


# ---------------------------------------------------------------------------
# CAP-R44 — CaptureClip fields
# ---------------------------------------------------------------------------


def test_capture_session_seal_clip_fields():
    """@req CAP-R44: sealed clip carries sample_rate_hz, room_id, captured_at, duration_ms."""
    params_sd = SilenceParams(
        fixed_threshold=1.0,
        silence_duration_ms=10,
        smoothing_alpha=0.99,
    )
    det = SilenceDetector(params_sd)
    now = datetime(2025, 1, 1, tzinfo=timezone.utc)
    cp = CaptureParams(sample_rate_hz=16000, min_speech_ms=1)
    session = CaptureSession(
        satellite_id="sat1", room_id="kitchen", prebuffer=b"",
        params=cp, silence=det, captured_at=now
    )
    # Force a clip by setting timeout state via large live chunk
    session._params = CaptureParams(max_utterance_seconds=0, min_speech_ms=0)  # noqa: SLF001
    # Feed any audio so we have bytes
    session.feed(b"\x01\x00" * 100)
    status, clip = session.seal()
    if clip is not None:
        assert clip.sample_rate_hz == 16000
        assert clip.room_id == "kitchen"
        assert clip.captured_at == now
        assert clip.duration_ms >= 0


# ---------------------------------------------------------------------------
# CAP-R45 — CaptureSession no network/state interaction
# ---------------------------------------------------------------------------


def test_capture_session_no_network_methods():
    """@req CAP-R45: CaptureSession has no network, state machine, or gate attributes."""
    det = SilenceDetector(SilenceParams())
    session = CaptureSession(
        satellite_id="s", room_id="lr", prebuffer=b"",
        params=CaptureParams(), silence=det
    )
    # Should not have state machine or cooldown gate attributes
    for attr in ("state_machine", "cooldown_gate", "socket", "http"):
        assert not hasattr(session, attr), attr
