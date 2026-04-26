"""Shared fixtures."""
from __future__ import annotations

import math
import struct

import pytest


def _silence_pcm16(duration_ms: int, sample_rate: int = 16000) -> bytes:
    n_samples = int(sample_rate * duration_ms / 1000)
    return b"\x00\x00" * n_samples


def _tone_pcm16(duration_ms: int, freq_hz: float = 440.0, amplitude: int = 8000, sample_rate: int = 16000) -> bytes:
    n_samples = int(sample_rate * duration_ms / 1000)
    out = bytearray()
    for i in range(n_samples):
        v = int(amplitude * math.sin(2 * math.pi * freq_hz * i / sample_rate))
        out += struct.pack("<h", v)
    return bytes(out)


@pytest.fixture
def silence_pcm16():
    return _silence_pcm16


@pytest.fixture
def tone_pcm16():
    return _tone_pcm16
