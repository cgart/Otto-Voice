from otto_voice.capture.capture import CaptureParams, CaptureResult, CaptureSession
from otto_voice.capture.silence import SilenceDetector, SilenceParams


def _silence_det(silence_ms=400):
    return SilenceDetector(SilenceParams(silence_duration_ms=silence_ms))


def _silence_bytes(ms: int, sr: int = 16000) -> bytes:
    n = int(sr * ms / 1000)
    return b"\x00\x00" * n


def test_capture_seal_ok_with_speech(tone_pcm16):
    det = _silence_det()
    cap = CaptureSession(
        satellite_id="s1",
        room_id="r1",
        prebuffer=tone_pcm16(500),
        params=CaptureParams(min_speech_ms=200, max_utterance_seconds=5),
        silence=det,
    )
    cap.feed(tone_pcm16(800))
    cap.feed(_silence_bytes(600))
    assert cap.is_done()
    status, clip = cap.seal()
    assert status == CaptureResult.OK
    assert clip is not None
    assert clip.satellite_id == "s1"
    assert clip.duration_ms > 0
    assert len(clip.pcm16) > 0


def test_capture_too_short_drops(tone_pcm16):
    det = _silence_det(silence_ms=200)
    cap = CaptureSession(
        satellite_id="s1",
        room_id="r1",
        prebuffer=b"",
        params=CaptureParams(min_speech_ms=500, max_utterance_seconds=5),
        silence=det,
    )
    cap.feed(tone_pcm16(100))
    cap.feed(_silence_bytes(400))
    status, clip = cap.seal()
    assert status == CaptureResult.TOO_SHORT
    assert clip is None


def test_capture_timeout_seals(tone_pcm16):
    det = _silence_det(silence_ms=10000)  # silence detector will not fire
    cap = CaptureSession(
        satellite_id="s1",
        room_id="r1",
        prebuffer=b"",
        params=CaptureParams(min_speech_ms=200, max_utterance_seconds=1),
        silence=det,
    )
    # Push >1s of speech
    cap.feed(tone_pcm16(600))
    cap.feed(tone_pcm16(600))
    assert cap.is_timeout()
    assert cap.is_done()
    status, clip = cap.seal()
    assert status == CaptureResult.TIMEOUT
    assert clip is not None


def test_prebuffer_included_in_clip(tone_pcm16):
    det = _silence_det(silence_ms=300)
    pre = tone_pcm16(500)
    cap = CaptureSession(
        satellite_id="s1",
        room_id="r1",
        prebuffer=pre,
        params=CaptureParams(min_speech_ms=200, max_utterance_seconds=5),
        silence=det,
    )
    cap.feed(tone_pcm16(400))
    cap.feed(_silence_bytes(500))
    status, clip = cap.seal()
    assert clip is not None
    assert clip.pcm16.startswith(pre)
