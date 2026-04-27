"""Shared fixtures.

Includes:
- PCM16 audio generators (silence, tone, white noise)
- WAV file writers (real on-disk fixtures for backends that consume files)
- Helpers to install fake SDK modules into sys.modules so production code
  that lazy-imports google-genai / elevenlabs / openwakeword / pychromecast
  can be exercised without the real libs.
- Lightweight homeassistant.* stubs so the custom integration can be
  imported without the real HA framework dependency tree.
"""
from __future__ import annotations

import io
import math
import struct
import sys
import wave
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Iterator
from unittest.mock import MagicMock

import pytest

from tests._ha_stubs import install_homeassistant_stubs

# Install HA framework stubs at import time so the custom_components
# package can be imported by any test that wants to exercise it.
install_homeassistant_stubs()


# --------------------------------------------------------------------------
# PCM16 generators (used by many tests, parameterized by helpers below)
# --------------------------------------------------------------------------

def _silence_pcm16(duration_ms: int, sample_rate: int = 16000) -> bytes:
    n_samples = int(sample_rate * duration_ms / 1000)
    return b"\x00\x00" * n_samples


def _tone_pcm16(
    duration_ms: int,
    freq_hz: float = 440.0,
    amplitude: int = 8000,
    sample_rate: int = 16000,
) -> bytes:
    n_samples = int(sample_rate * duration_ms / 1000)
    out = bytearray()
    for i in range(n_samples):
        v = int(amplitude * math.sin(2 * math.pi * freq_hz * i / sample_rate))
        out += struct.pack("<h", v)
    return bytes(out)


def _white_noise_pcm16(
    duration_ms: int,
    amplitude: int = 1000,
    sample_rate: int = 16000,
    seed: int = 1234,
) -> bytes:
    """Deterministic pseudo-noise (LCG) for reproducible tests."""
    n_samples = int(sample_rate * duration_ms / 1000)
    out = bytearray()
    state = seed
    for _ in range(n_samples):
        state = (state * 1664525 + 1013904223) & 0xFFFFFFFF
        # Map to [-amplitude, amplitude]
        v = int(((state / 0xFFFFFFFF) - 0.5) * 2 * amplitude)
        out += struct.pack("<h", max(-32768, min(32767, v)))
    return bytes(out)


@pytest.fixture
def silence_pcm16():
    return _silence_pcm16


@pytest.fixture
def tone_pcm16():
    return _tone_pcm16


@pytest.fixture
def white_noise_pcm16():
    return _white_noise_pcm16


# --------------------------------------------------------------------------
# Real WAV file fixtures on disk
# --------------------------------------------------------------------------

def _write_wav(path: Path, pcm16: bytes, sample_rate: int = 16000) -> Path:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        w.writeframes(pcm16)
    return path


@pytest.fixture
def wav_tone_file(tmp_path: Path) -> Path:
    """500 ms 440 Hz sine wave WAV, real file on disk."""
    pcm = _tone_pcm16(500)
    return _write_wav(tmp_path / "tone.wav", pcm)


@pytest.fixture
def wav_silence_file(tmp_path: Path) -> Path:
    """500 ms silence WAV, real file on disk."""
    pcm = _silence_pcm16(500)
    return _write_wav(tmp_path / "silence.wav", pcm)


@pytest.fixture
def wav_speech_like_file(tmp_path: Path) -> Path:
    """A speech-shaped WAV: short tone + pause + tone + pause, ~2 s.

    Useful for capture/end-pointing tests that need a more realistic
    energy envelope than a flat sine wave.
    """
    pcm = (
        _tone_pcm16(400, freq_hz=180)         # vocal-ish low tone
        + _silence_pcm16(120)
        + _tone_pcm16(400, freq_hz=240)
        + _silence_pcm16(120)
        + _tone_pcm16(300, freq_hz=300)
        + _silence_pcm16(660)                  # trailing pause
    )
    return _write_wav(tmp_path / "speech_like.wav", pcm)


# --------------------------------------------------------------------------
# Fake SDK injection helpers (installed into sys.modules so lazy-import
# code paths in the modules under test can succeed without the real libs).
#
# Tests that need a *specific* SDK behavior should grab a handle to the
# returned MagicMock and configure it.
# --------------------------------------------------------------------------


@pytest.fixture
def install_fake_sdk():
    """Factory: install fake module(s) into sys.modules and yield handles.

    Usage:
        def test_x(install_fake_sdk):
            mods = install_fake_sdk(["google", "google.genai"])
            mods["google.genai"].Client.return_value = ...
    """
    installed: list[str] = []

    def _install(names: list[str]) -> dict[str, MagicMock]:
        out: dict[str, MagicMock] = {}
        for name in names:
            m = MagicMock(name=name)
            sys.modules[name] = m
            installed.append(name)
            out[name] = m
        return out

    yield _install

    # Cleanup so tests don't leak fake modules into other tests
    for name in installed:
        sys.modules.pop(name, None)


# --------------------------------------------------------------------------
# Free TCP port helper for spinning up real test servers locally.
# --------------------------------------------------------------------------

@pytest.fixture
def free_tcp_port():
    import socket

    def _get() -> int:
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        return port

    return _get
