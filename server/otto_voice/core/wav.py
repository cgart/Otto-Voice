"""PCM16-LE ⇄ WAV codec helper.

Used by both the audio-understanding adapter (wraps captured PCM into a
WAV envelope before sending to Gemini) and the TTS adapters (wraps
synthesizer-emitted PCM before piping to ffmpeg). Lives in `core` so
neither side has to depend on the other.
"""
from __future__ import annotations

import io
import struct


def pcm16_to_wav(pcm16: bytes, sample_rate_hz: int = 16000, channels: int = 1) -> bytes:
    """Wrap PCM16-LE bytes into a WAV container."""
    bits_per_sample = 16
    byte_rate = sample_rate_hz * channels * bits_per_sample // 8
    block_align = channels * bits_per_sample // 8
    data_size = len(pcm16)
    buf = io.BytesIO()
    buf.write(b"RIFF")
    buf.write(struct.pack("<I", 36 + data_size))
    buf.write(b"WAVE")
    buf.write(b"fmt ")
    buf.write(
        struct.pack(
            "<IHHIIHH",
            16,
            1,
            channels,
            sample_rate_hz,
            byte_rate,
            block_align,
            bits_per_sample,
        )
    )
    buf.write(b"data")
    buf.write(struct.pack("<I", data_size))
    buf.write(pcm16)
    return buf.getvalue()
