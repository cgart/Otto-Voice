from otto_voice.capture.ringbuffer import RingBuffer


def test_capacity_seconds():
    rb = RingBuffer(sample_rate_hz=16000, seconds=2.0)
    assert rb.capacity_bytes == 16000 * 2 * 2
    assert rb.capacity_seconds == 2.0


def test_append_under_capacity_extracts_full_content():
    rb = RingBuffer(16000, 2.0)
    frame = b"\x01\x02" * 100
    rb.append(frame)
    out = rb.extract_last(2.0)
    assert out == frame


def test_extract_returns_only_what_was_written():
    rb = RingBuffer(16000, 2.0)
    rb.append(b"\x01\x02" * 50)
    out = rb.extract_last(2.0)
    assert len(out) == 100  # 50 samples × 2 bytes
    assert out == b"\x01\x02" * 50


def test_overwrite_keeps_only_tail():
    rb = RingBuffer(sample_rate_hz=16000, seconds=0.01)  # 320 bytes
    a = b"\xaa\xaa" * 200       # 400 bytes total in 0.0125s of audio
    b = b"\xbb\xbb" * 200       # another 400 bytes
    rb.append(a)
    rb.append(b)
    last = rb.extract_last(0.01)
    # Capacity is 320 bytes; should be all 0xbb (the tail).
    assert len(last) == 320
    assert last == b"\xbb\xbb" * 160


def test_wraparound_correctness():
    rb = RingBuffer(16000, 0.01)  # 320 bytes
    rb.append(b"\xaa" * 200)
    rb.append(b"\xbb" * 200)
    out = rb.extract_last(0.01)
    # Last 320 bytes: 120 from the "aa" run (after first 80 overwritten), then 200 "bb".
    assert len(out) == 320
    assert out.count(b"\xaa") == 120
    assert out.count(b"\xbb") == 200


def test_extract_more_than_written_truncates():
    rb = RingBuffer(16000, 5.0)
    rb.append(b"\x00\x01" * 16000)  # 1 second
    out = rb.extract_last(3.0)
    assert len(out) == 32000  # only 1s available


def test_partial_extract_recent_only():
    rb = RingBuffer(16000, 5.0)
    rb.append(b"\xaa\xaa" * 16000)  # 1s of 0xaa
    rb.append(b"\xbb\xbb" * 16000)  # 1s of 0xbb
    out = rb.extract_last(0.5)
    # 0.5s = 8000 samples = 16000 bytes, all from the 0xbb tail
    assert len(out) == 16000
    assert out == b"\xbb\xbb" * 8000


def test_reject_odd_byte_frame():
    rb = RingBuffer(16000, 1.0)
    try:
        rb.append(b"\x00\x00\x00")
    except ValueError:
        return
    raise AssertionError("should have raised")


def test_frame_larger_than_capacity():
    rb = RingBuffer(16000, 0.01)  # 320 bytes
    big = b"\xcc\xcc" * 1000      # 2000 bytes
    rb.append(big)
    out = rb.extract_last(0.01)
    assert out == b"\xcc\xcc" * 160  # last 320 bytes
