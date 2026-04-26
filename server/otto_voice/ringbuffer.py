"""Rolling in-memory PCM16 ring buffer.

Spec §6.3. 8 s default, 5–15 s configurable. Single-producer (ingest)
single-consumer (capture extraction) usage in v1.

Design notes:
- Stores bytes in a fixed-size bytearray.
- `append(frame)` is O(len(frame)) and never allocates.
- `extract_last(seconds)` returns a bytes slice copy of the last N
  seconds (truncated to whatever's actually been written so far).
- Frames are PCM16-LE; the buffer is byte-addressed but we expose
  duration helpers in seconds.
"""
from __future__ import annotations

import threading

BYTES_PER_SAMPLE = 2  # PCM16


class RingBuffer:
    def __init__(self, sample_rate_hz: int, seconds: float) -> None:
        if seconds <= 0:
            raise ValueError("seconds must be > 0")
        self._sample_rate = sample_rate_hz
        self._capacity = int(sample_rate_hz * seconds) * BYTES_PER_SAMPLE
        self._buf = bytearray(self._capacity)
        self._write_pos = 0          # next byte to write into _buf
        self._total_written = 0      # bytes written across the lifetime
        self._lock = threading.Lock()

    # --- properties -----------------------------------------------------

    @property
    def capacity_bytes(self) -> int:
        return self._capacity

    @property
    def capacity_seconds(self) -> float:
        return self._capacity / (self._sample_rate * BYTES_PER_SAMPLE)

    @property
    def bytes_written(self) -> int:
        return self._total_written

    # --- mutate ---------------------------------------------------------

    def append(self, frame: bytes) -> None:
        if not frame:
            return
        if len(frame) % BYTES_PER_SAMPLE != 0:
            raise ValueError("frame length must be multiple of 2 (PCM16)")
        with self._lock:
            n = len(frame)
            if n >= self._capacity:
                # Frame is bigger than the buffer; keep only the tail.
                tail = frame[-self._capacity :]
                self._buf[: self._capacity] = tail
                self._write_pos = 0
                self._total_written += n
                return
            end = self._write_pos + n
            if end <= self._capacity:
                self._buf[self._write_pos : end] = frame
                self._write_pos = end % self._capacity
            else:
                first = self._capacity - self._write_pos
                self._buf[self._write_pos : self._capacity] = frame[:first]
                self._buf[0 : n - first] = frame[first:]
                self._write_pos = n - first
            self._total_written += n

    # --- read -----------------------------------------------------------

    def extract_last(self, seconds: float) -> bytes:
        """Return the most recent `seconds` of audio as a contiguous
        bytes copy. Truncated when fewer bytes have been written so far.
        """
        want_bytes = int(seconds * self._sample_rate) * BYTES_PER_SAMPLE
        with self._lock:
            available = min(self._total_written, self._capacity)
            n = min(want_bytes, available)
            if n == 0:
                return b""
            start = (self._write_pos - n) % self._capacity
            if start + n <= self._capacity:
                return bytes(self._buf[start : start + n])
            first = self._capacity - start
            return bytes(self._buf[start:]) + bytes(self._buf[: n - first])

    def reset(self) -> None:
        with self._lock:
            self._write_pos = 0
            self._total_written = 0
