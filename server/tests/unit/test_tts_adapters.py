"""TTS backend adapter tests with SDKs / ffmpeg / piper subprocess mocked.

ElevenLabs:
  - text_to_speech.convert returns a stream of bytes chunks (and rare
    non-bytes items that must be ignored).
  - SDK exception is wrapped as TtsError(ELEVENLABS_CALL).
  - asyncio.TimeoutError -> TtsTimeout.

Gemini TTS:
  - generate_content returns a candidate whose inline_data.data is
    raw PCM16; the adapter wraps it as WAV and pipes to ffmpeg.
  - SDK exception -> TtsError(GEMINI_TTS_CALL).
  - Missing field in response -> TtsError(GEMINI_TTS_PARSE).
  - ffmpeg subprocess success / non-zero return code (FFMPEG error).
  - asyncio.TimeoutError -> TtsTimeout.

Piper:
  - subprocess success -> WAV wrapped + transcoded -> MP3.
  - subprocess non-zero -> TtsError(PIPER).
  - asyncio.TimeoutError -> TtsTimeout.
"""
from __future__ import annotations

import asyncio
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock

import pytest

from otto_voice.media_server.backends.tts import TtsError, TtsRequest, TtsResult, TtsTimeout


# =========================================================================
# ElevenLabs
# =========================================================================


@pytest.fixture
def fake_elevenlabs(monkeypatch):
    pkg = ModuleType("elevenlabs")
    client_pkg = ModuleType("elevenlabs.client")

    state = {"chunks": [b"\xff\xfb", b"\x90\x44"], "raise": None}

    class _ElevenLabs:
        def __init__(self, *, api_key):
            self.api_key = api_key
            self.text_to_speech = SimpleNamespace(convert=self._convert)

        def _convert(self, *, voice_id, text, output_format):
            if state["raise"]:
                raise state["raise"]
            state["last_voice_id"] = voice_id
            state["last_text"] = text
            state["last_format"] = output_format
            # Mix in a non-bytes item to exercise the isinstance guard.
            return iter(state["chunks"] + ["non-bytes-noise"])

    client_pkg.ElevenLabs = _ElevenLabs  # type: ignore[attr-defined]
    pkg.client = client_pkg  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "elevenlabs", pkg)
    monkeypatch.setitem(sys.modules, "elevenlabs.client", client_pkg)
    return state


@pytest.mark.asyncio
async def test_elevenlabs_synthesize_concatenates_byte_chunks(fake_elevenlabs):
    from otto_voice.media_server.backends.tts.elevenlabs import ElevenLabsTtsBackend

    backend = ElevenLabsTtsBackend(api_key="K", voice_id="V1")
    out = await backend.synthesize(TtsRequest(text="hi otto"))
    assert isinstance(out, TtsResult)
    assert out.audio == b"\xff\xfb\x90\x44"  # non-bytes was skipped
    assert out.mime == "audio/mpeg"
    # 128 kbps == 16 bytes/ms; this duration bounds the cast playback wait.
    assert out.duration_estimate_ms == round(len(out.audio) / 16)
    assert fake_elevenlabs["last_voice_id"] == "V1"
    assert fake_elevenlabs["last_text"] == "hi otto"
    assert fake_elevenlabs["last_format"] == "mp3_44100_128"


@pytest.mark.asyncio
async def test_elevenlabs_sdk_exception_wrapped(fake_elevenlabs):
    from otto_voice.media_server.backends.tts.elevenlabs import ElevenLabsTtsBackend

    fake_elevenlabs["raise"] = RuntimeError("rate limited")
    backend = ElevenLabsTtsBackend(api_key="K", voice_id="V1")
    with pytest.raises(TtsError) as ei:
        await backend.synthesize(TtsRequest(text="hi"))
    assert ei.value.code == "ELEVENLABS_CALL"
    assert "rate limited" in ei.value.detail


@pytest.mark.asyncio
async def test_elevenlabs_timeout_wrapped(monkeypatch, fake_elevenlabs):
    from otto_voice.media_server.backends.tts.elevenlabs import ElevenLabsTtsBackend

    async def _to(coro, *, timeout):
        coro.close()
        raise asyncio.TimeoutError()

    monkeypatch.setattr(asyncio, "wait_for", _to)
    backend = ElevenLabsTtsBackend(api_key="K", voice_id="V1")
    with pytest.raises(TtsTimeout):
        await backend.synthesize(TtsRequest(text="hi"))


# =========================================================================
# Gemini TTS
# =========================================================================


@pytest.fixture
def fake_genai_tts(monkeypatch):
    """Install fake google.genai modules for the TTS path."""
    pkg_google = ModuleType("google")
    mod_genai = ModuleType("google.genai")
    mod_types = ModuleType("google.genai.types")

    state = {"raise_call": None, "raise_parse": False, "audio": b"\x01\x02\x03\x04"}

    def _generate(*, model, contents, config):
        if state["raise_call"]:
            raise state["raise_call"]
        if state["raise_parse"]:
            return SimpleNamespace(candidates=[])  # missing fields
        cand = SimpleNamespace(
            content=SimpleNamespace(
                parts=[SimpleNamespace(inline_data=SimpleNamespace(data=state["audio"]))]
            )
        )
        return SimpleNamespace(candidates=[cand])

    client_inst = MagicMock(name="ClientInst")
    client_inst.models.generate_content = _generate
    client_factory = MagicMock(return_value=client_inst)
    mod_genai.Client = client_factory  # type: ignore[attr-defined]
    state["client_factory"] = client_factory
    for name in ("GenerateContentConfig", "SpeechConfig", "VoiceConfig", "PrebuiltVoiceConfig"):
        setattr(mod_types, name, MagicMock(name=name))
    mod_genai.types = mod_types  # type: ignore[attr-defined]
    pkg_google.genai = mod_genai  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "google", pkg_google)
    monkeypatch.setitem(sys.modules, "google.genai", mod_genai)
    monkeypatch.setitem(sys.modules, "google.genai.types", mod_types)
    return state


def _patch_ffmpeg(monkeypatch, *, returncode: int = 0, stderr: bytes = b"", stdout: bytes = b"MP3"):
    """Patch asyncio.create_subprocess_exec for the ffmpeg path."""
    async def _factory(*args, **kwargs):
        proc = MagicMock()
        proc.returncode = returncode

        async def _comm(input):
            return stdout, stderr

        proc.communicate = _comm
        return proc

    import otto_voice.media_server.backends.tts.gemini as gm
    monkeypatch.setattr(gm.asyncio, "create_subprocess_exec", _factory)
    return _factory


@pytest.mark.asyncio
async def test_gemini_tts_happy_path(monkeypatch, fake_genai_tts):
    _patch_ffmpeg(monkeypatch, returncode=0, stdout=b"MP3DATA")
    from otto_voice.media_server.backends.tts.gemini import GeminiTtsBackend

    backend = GeminiTtsBackend(api_key="K", voice="Aoede")
    out = await backend.synthesize(TtsRequest(text="hello"))
    assert out.audio == b"MP3DATA"
    assert out.mime == "audio/mpeg"


@pytest.mark.asyncio
async def test_gemini_tts_sdk_exception_wrapped(monkeypatch, fake_genai_tts):
    _patch_ffmpeg(monkeypatch)
    fake_genai_tts["raise_call"] = RuntimeError("quota")
    from otto_voice.media_server.backends.tts.gemini import GeminiTtsBackend

    backend = GeminiTtsBackend(api_key="K")
    with pytest.raises(TtsError) as ei:
        await backend.synthesize(TtsRequest(text="hi"))
    assert ei.value.code == "GEMINI_TTS_CALL"


@pytest.mark.asyncio
async def test_gemini_tts_parse_error(monkeypatch, fake_genai_tts):
    _patch_ffmpeg(monkeypatch)
    fake_genai_tts["raise_parse"] = True
    from otto_voice.media_server.backends.tts.gemini import GeminiTtsBackend

    backend = GeminiTtsBackend(api_key="K")
    with pytest.raises(TtsError) as ei:
        await backend.synthesize(TtsRequest(text="hi"))
    assert ei.value.code == "GEMINI_TTS_PARSE"


@pytest.mark.asyncio
async def test_gemini_tts_ffmpeg_failure_raises(monkeypatch, fake_genai_tts):
    _patch_ffmpeg(monkeypatch, returncode=1, stderr=b"bad codec")
    from otto_voice.media_server.backends.tts.gemini import GeminiTtsBackend

    backend = GeminiTtsBackend(api_key="K")
    with pytest.raises(TtsError) as ei:
        await backend.synthesize(TtsRequest(text="hi"))
    assert ei.value.code == "FFMPEG"
    assert "bad codec" in ei.value.detail


@pytest.mark.asyncio
async def test_gemini_tts_timeout_propagates(monkeypatch, fake_genai_tts):
    _patch_ffmpeg(monkeypatch)

    async def _to(coro, *, timeout):
        coro.close()
        raise asyncio.TimeoutError()

    monkeypatch.setattr(asyncio, "wait_for", _to)
    from otto_voice.media_server.backends.tts.gemini import GeminiTtsBackend

    backend = GeminiTtsBackend(api_key="K")
    with pytest.raises(TtsTimeout):
        await backend.synthesize(TtsRequest(text="hi"))


# =========================================================================
# Piper
# =========================================================================


def _patch_piper_proc(monkeypatch, *, returncode: int = 0, stdout=b"\x00\x00\x01\x00", stderr=b""):
    async def _factory(*args, **kwargs):
        proc = MagicMock()
        proc.returncode = returncode

        async def _comm(input):
            return stdout, stderr

        proc.communicate = _comm
        return proc

    import otto_voice.media_server.backends.tts.piper as pp
    # Both piper subprocess and ffmpeg subprocess go through the same
    # patched factory; this is sufficient because the test asserts on
    # the final returned audio bytes only.
    monkeypatch.setattr(pp.asyncio, "create_subprocess_exec", _factory)


@pytest.mark.asyncio
async def test_piper_happy_path(monkeypatch):
    """Patch ffmpeg path inside the gemini module since piper imports
    its _wav_to_mp3 helper from there."""
    import otto_voice.media_server.backends.tts.gemini as gm

    async def _factory(*args, **kwargs):
        proc = MagicMock()
        proc.returncode = 0

        async def _comm(input):
            # If args[0] == "piper" return raw PCM, if "ffmpeg" return MP3.
            if args[0] == "piper":
                return b"\x00\x00\x01\x00", b""
            return b"MP3OUT", b""

        proc.communicate = _comm
        return proc

    monkeypatch.setattr(gm.asyncio, "create_subprocess_exec", _factory)
    import otto_voice.media_server.backends.tts.piper as pp
    monkeypatch.setattr(pp.asyncio, "create_subprocess_exec", _factory)

    from otto_voice.media_server.backends.tts.piper import PiperTtsBackend
    backend = PiperTtsBackend(voice_path="/x.onnx")
    out = await backend.synthesize(TtsRequest(text="hello"))
    assert out.audio == b"MP3OUT"
    assert out.mime == "audio/mpeg"


@pytest.mark.asyncio
async def test_piper_subprocess_failure(monkeypatch):
    _patch_piper_proc(monkeypatch, returncode=1, stderr=b"model missing")
    from otto_voice.media_server.backends.tts.piper import PiperTtsBackend
    backend = PiperTtsBackend(voice_path="/x.onnx")
    with pytest.raises(TtsError) as ei:
        await backend.synthesize(TtsRequest(text="hi"))
    assert ei.value.code == "PIPER"
    assert "model missing" in ei.value.detail


@pytest.mark.asyncio
async def test_piper_timeout(monkeypatch):
    _patch_piper_proc(monkeypatch)

    async def _to(coro, *, timeout):
        coro.close()
        raise asyncio.TimeoutError()

    monkeypatch.setattr(asyncio, "wait_for", _to)
    from otto_voice.media_server.backends.tts.piper import PiperTtsBackend
    backend = PiperTtsBackend(voice_path="/x.onnx")
    with pytest.raises(TtsTimeout):
        await backend.synthesize(TtsRequest(text="hi"))


@pytest.mark.asyncio
async def test_gemini_tts_client_reused_across_calls(monkeypatch, fake_genai_tts):
    """The genai Client is constructed once per backend instance."""
    _patch_ffmpeg(monkeypatch, returncode=0, stdout=b"MP3DATA")
    from otto_voice.media_server.backends.tts.gemini import GeminiTtsBackend

    backend = GeminiTtsBackend(api_key="K", voice="Aoede")
    await backend.synthesize(TtsRequest(text="one"))
    await backend.synthesize(TtsRequest(text="two"))
    assert fake_genai_tts["client_factory"].call_count == 1
