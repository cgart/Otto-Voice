from otto_voice.capture.silence import SilenceDetector, SilenceParams, rms_energy


def test_rms_energy_silence_is_zero(silence_pcm16):
    assert rms_energy(silence_pcm16(100)) == 0.0


def test_rms_energy_tone_is_positive(tone_pcm16):
    e = rms_energy(tone_pcm16(100))
    assert e > 1000


def test_silence_detector_stops_after_quiet_period(silence_pcm16, tone_pcm16):
    det = SilenceDetector(SilenceParams(silence_duration_ms=400))
    # 1s of speech (loud tone)
    det.update(tone_pcm16(1000))
    assert det.peak > 0
    assert not det.should_stop()
    # 1s of silence → should trigger stop after EMA decays + silence_duration_ms passes
    det.update(silence_pcm16(1000))
    assert det.should_stop()


def test_silence_detector_does_not_stop_during_speech(tone_pcm16):
    det = SilenceDetector(SilenceParams(silence_duration_ms=500))
    for _ in range(20):
        det.update(tone_pcm16(100))
    assert not det.should_stop()


def test_dynamic_threshold_after_loud_peak(tone_pcm16, silence_pcm16):
    # If peak goes high, threshold becomes max(fixed, peak * ratio).
    det = SilenceDetector(
        SilenceParams(
            fixed_threshold=100,
            speech_peak_threshold=500,
            silence_ratio=0.5,
            silence_duration_ms=400,
        )
    )
    det.update(tone_pcm16(500, amplitude=20000))
    # After loud peak, dynamic threshold should be > fixed_threshold
    assert det.threshold() > 100


def test_min_speech_tracking(tone_pcm16, silence_pcm16):
    det = SilenceDetector(SilenceParams(silence_duration_ms=200))
    det.update(tone_pcm16(150))
    assert det.speech_duration_ms >= 150
