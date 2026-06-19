"""Gemini multimodal audio-understanding adapter tests.

The Gemini SDK is imported lazily inside ``_understand``. We pre-install
a fake ``google.genai`` module hierarchy with controllable behaviour:

- ``Client(api_key=...).models.generate_content(...)`` -> resp object
- ``resp.text`` -> str (or empty / fenced)

Covers:
- WAV wrapping helper produces a valid RIFF header.
- Happy path: SDK returns valid JSON -> parsed AudioUnderstanding.
- Fenced markdown response (```json ... ```) is stripped.
- Empty response raises BackendError(EMPTY).
- SDK exception is wrapped in BackendError(GEMINI_CALL).
- ``budget_ms`` overrides the constructor default.
- ``asyncio.TimeoutError`` propagates as BackendTimeout.
- ``AudioClip`` carries the WAV through unchanged: we use a real WAV
  fixture file to feed the path.
"""
from __future__ import annotations

import asyncio
import json
import struct
import sys
import wave
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType
from unittest.mock import MagicMock

import pytest

from otto_voice.orchestration.backends.audio_understanding import (
    AudioClip,
    AudioUnderstanding,
    BackendError,
    BackendTimeout,
)
from otto_voice.core.wav import pcm16_to_wav
from otto_voice.orchestration.backends.audio_understanding.gemini import (
    GeminiAudioUnderstandingBackend,
)


VALID_JSON = json.dumps(
    {
        "speaker": "Alex",
        "heard": "hi otto",
        "tone": "casual",
        "background": {"type": "quiet", "detail": ""},
        "actions": [],
        "scene": "kitchen",
        "is_intelligible_speech": True,
        "is_directed_at_assistant": True,
    }
)


# ----------------- pcm16_to_wav helper -------------------------------------


def test_pcm16_to_wav_produces_valid_riff_wave(tone_pcm16):
    pcm = tone_pcm16(20)
    wav = pcm16_to_wav(pcm, 16000, 1)
    assert wav[:4] == b"RIFF"
    assert wav[8:12] == b"WAVE"
    # Round-trip: parse the WAV with stdlib `wave` and ensure samples match.
    import io as _io
    with wave.open(_io.BytesIO(wav), "rb") as w:
        assert w.getnchannels() == 1
        assert w.getsampwidth() == 2
        assert w.getframerate() == 16000
        assert w.readframes(w.getnframes()) == pcm


def test_pcm16_to_wav_handles_empty_pcm():
    wav = pcm16_to_wav(b"")
    assert wav[:4] == b"RIFF"
    # data size is 0
    assert struct.unpack("<I", wav[40:44])[0] == 0


# ----------------- fake google.genai injection -----------------------------


@pytest.fixture
def fake_genai(monkeypatch):
    """Install a fake `google.genai` module hierarchy with a controllable
    Client / Part / GenerateContentConfig surface."""
    pkg_google = ModuleType("google")
    mod_genai = ModuleType("google.genai")
    mod_types = ModuleType("google.genai.types")

    # Programmable response object
    response_holder = {"text": VALID_JSON, "raise": None, "last_contents": None}

    def _generate_content(*, model, contents, config):
        response_holder["last_contents"] = contents
        if response_holder["raise"] is not None:
            raise response_holder["raise"]
        out = MagicMock()
        out.text = response_holder["text"]
        return out

    client_factory = MagicMock(name="Client")
    client_instance = MagicMock(name="ClientInstance")
    client_instance.models.generate_content = _generate_content
    client_factory.return_value = client_instance
    mod_genai.Client = client_factory  # type: ignore[attr-defined]

    mod_types.Part = MagicMock(name="Part")  # type: ignore[attr-defined]
    mod_types.Part.from_bytes = MagicMock(return_value=MagicMock(name="part-stub"))
    mod_types.GenerateContentConfig = MagicMock(name="Cfg")  # type: ignore[attr-defined]
    mod_genai.types = mod_types  # type: ignore[attr-defined]
    pkg_google.genai = mod_genai  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "google", pkg_google)
    monkeypatch.setitem(sys.modules, "google.genai", mod_genai)
    monkeypatch.setitem(sys.modules, "google.genai.types", mod_types)
    return response_holder, client_factory


def _clip_from_wav(path: Path) -> AudioClip:
    """Read a WAV fixture into an AudioClip."""
    with wave.open(str(path), "rb") as w:
        pcm = w.readframes(w.getnframes())
        sr = w.getframerate()
    duration_ms = int(len(pcm) / 2 / sr * 1000)
    return AudioClip(
        pcm16=pcm,
        sample_rate_hz=sr,
        captured_at=datetime.now(timezone.utc),
        duration_ms=duration_ms,
        satellite_id="sat1",
        room_id="lr",
    )


# ----------------- happy path ----------------------------------------------


@pytest.mark.asyncio
async def test_gemini_happy_path_with_real_wav_fixture(fake_genai, wav_speech_like_file):
    response_holder, client_factory = fake_genai
    backend = GeminiAudioUnderstandingBackend(api_key="K", model="gemini-x")
    clip = _clip_from_wav(wav_speech_like_file)
    out = await backend.understand(clip)
    assert isinstance(out, AudioUnderstanding)
    assert out.speaker == "Alex"
    assert out.is_intelligible_speech is True
    client_factory.assert_called_once_with(api_key="K")


@pytest.mark.asyncio
async def test_gemini_strips_markdown_code_fence(fake_genai, wav_silence_file):
    response_holder, _ = fake_genai
    response_holder["text"] = f"```json\n{VALID_JSON}\n```"
    backend = GeminiAudioUnderstandingBackend(api_key="K")
    out = await backend.understand(_clip_from_wav(wav_silence_file))
    assert out.heard == "hi otto"


@pytest.mark.asyncio
async def test_gemini_empty_response_raises_backend_error(fake_genai, wav_silence_file):
    response_holder, _ = fake_genai
    response_holder["text"] = "   "
    backend = GeminiAudioUnderstandingBackend(api_key="K")
    with pytest.raises(BackendError) as ei:
        await backend.understand(_clip_from_wav(wav_silence_file))
    assert ei.value.code == "EMPTY"


@pytest.mark.asyncio
async def test_gemini_response_text_none_treated_as_empty(fake_genai, wav_silence_file):
    response_holder, _ = fake_genai
    response_holder["text"] = None  # exercises (resp.text or "")
    backend = GeminiAudioUnderstandingBackend(api_key="K")
    with pytest.raises(BackendError) as ei:
        await backend.understand(_clip_from_wav(wav_silence_file))
    assert ei.value.code == "EMPTY"


@pytest.mark.asyncio
async def test_gemini_sdk_raises_wrapped_as_backend_error(fake_genai, wav_silence_file):
    response_holder, _ = fake_genai
    response_holder["raise"] = RuntimeError("network down")
    backend = GeminiAudioUnderstandingBackend(api_key="K")
    with pytest.raises(BackendError) as ei:
        await backend.understand(_clip_from_wav(wav_silence_file))
    assert ei.value.code == "GEMINI_CALL"
    assert "network down" in ei.value.detail


@pytest.mark.asyncio
async def test_gemini_budget_ms_overrides_default(fake_genai, wav_silence_file, monkeypatch):
    """budget_ms argument should override the constructor's timeout_ms."""
    response_holder, _ = fake_genai
    backend = GeminiAudioUnderstandingBackend(api_key="K", timeout_ms=99999)

    captured = {}

    async def _capture_wait_for(coro, *, timeout):
        captured["timeout"] = timeout
        return await coro

    monkeypatch.setattr(asyncio, "wait_for", _capture_wait_for)
    await backend.understand(_clip_from_wav(wav_silence_file), budget_ms=250)
    assert captured["timeout"] == pytest.approx(0.25)


@pytest.mark.asyncio
async def test_gemini_timeout_propagates_as_backend_timeout(fake_genai, wav_silence_file, monkeypatch):
    async def _hang(coro, *, timeout):
        coro.close()
        raise asyncio.TimeoutError()

    monkeypatch.setattr(asyncio, "wait_for", _hang)
    backend = GeminiAudioUnderstandingBackend(api_key="K", timeout_ms=10)
    with pytest.raises(BackendTimeout):
        await backend.understand(_clip_from_wav(wav_silence_file))


@pytest.mark.asyncio
async def test_gemini_default_budget_used_when_none(fake_genai, wav_silence_file, monkeypatch):
    """Calling without budget_ms must fall back to constructor default."""
    response_holder, _ = fake_genai
    backend = GeminiAudioUnderstandingBackend(api_key="K", timeout_ms=12345)
    captured = {}

    async def _capture_wait_for(coro, *, timeout):
        captured["timeout"] = timeout
        return await coro

    monkeypatch.setattr(asyncio, "wait_for", _capture_wait_for)
    await backend.understand(_clip_from_wav(wav_silence_file))
    assert captured["timeout"] == pytest.approx(12.345)


@pytest.mark.asyncio
async def test_client_is_reused_across_calls(fake_genai, tmp_path):
    """The genai Client is constructed once and reused per backend
    instance (avoids per-turn client construction overhead)."""
    response_holder, client_factory = fake_genai
    from otto_voice.orchestration.backends.audio_understanding.gemini import (
        GeminiAudioUnderstandingBackend,
    )

    backend = GeminiAudioUnderstandingBackend(api_key="K")
    clip = AudioClip(
        pcm16=b"\x00\x00" * 160,
        sample_rate_hz=16000,
        captured_at=datetime.now(timezone.utc),
        duration_ms=10,
        satellite_id="sat1",
        room_id="lr",
    )
    await backend.understand(clip)
    await backend.understand(clip)
    assert client_factory.call_count == 1


# ----------------- configurable prompt -------------------------------------


def test_gemini_au_config_prompt_defaults_to_shipped_prompt():
    """audio_understanding.gemini.prompt defaults to the shipped prompt."""
    from otto_voice.core.config import DEFAULT_GEMINI_AU_PROMPT, GeminiAuConfig

    assert GeminiAuConfig(api_key="k").prompt == DEFAULT_GEMINI_AU_PROMPT
    assert "Otto" in DEFAULT_GEMINI_AU_PROMPT  # the directedness rule


@pytest.mark.asyncio
async def test_gemini_uses_configured_prompt(fake_genai, wav_silence_file):
    """A configured prompt is what gets sent to Gemini (contents[1])."""
    response_holder, _ = fake_genai
    backend = GeminiAudioUnderstandingBackend(api_key="K", prompt="CUSTOM PROMPT XYZ")
    await backend.understand(_clip_from_wav(wav_silence_file))
    assert response_holder["last_contents"][1] == "CUSTOM PROMPT XYZ"


@pytest.mark.asyncio
async def test_gemini_blank_prompt_falls_back_to_default(fake_genai, wav_silence_file):
    """An empty/None prompt falls back to the shipped default."""
    from otto_voice.core.config import DEFAULT_GEMINI_AU_PROMPT

    response_holder, _ = fake_genai
    backend = GeminiAudioUnderstandingBackend(api_key="K")  # no prompt
    await backend.understand(_clip_from_wav(wav_silence_file))
    assert response_holder["last_contents"][1] == DEFAULT_GEMINI_AU_PROMPT
