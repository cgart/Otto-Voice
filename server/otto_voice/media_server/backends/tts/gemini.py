"""Gemini native TTS adapter — returns MP3 (transcoded if necessary).

Gemini may return PCM/WAV; we transcode to MP3 with ffmpeg via subprocess
for a uniform output contract. ffmpeg must be present in the container.
"""
from __future__ import annotations

import asyncio

from .base import TtsError, TtsRequest, TtsResult, TtsTimeout


async def _wav_to_mp3(wav: bytes) -> bytes:
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-loglevel", "error",
        "-i", "pipe:0",
        "-f", "mp3",
        "-codec:a", "libmp3lame",
        "-b:a", "128k",
        "pipe:1",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await proc.communicate(input=wav)
    if proc.returncode != 0:
        raise TtsError("FFMPEG", err.decode("utf-8", "replace")[:300])
    return out


class GeminiTtsBackend:
    name = "gemini"

    def __init__(self, *, api_key: str, voice: str = "Aoede") -> None:
        self._api_key = api_key
        self._voice = voice
        self._client = None  # lazily constructed, reused across turns

    async def synthesize(self, req: TtsRequest, *, budget_ms: int = 8000) -> TtsResult:
        try:
            return await asyncio.wait_for(self._synth(req), timeout=budget_ms / 1000.0)
        except asyncio.TimeoutError as e:
            raise TtsTimeout("gemini tts timeout") from e

    async def _synth(self, req: TtsRequest) -> TtsResult:
        try:
            from google import genai  # type: ignore
            from google.genai import types as gtypes  # type: ignore
        except Exception as e:  # pragma: no cover
            raise TtsError("MISSING_SDK", str(e)) from e
        if self._client is None:
            self._client = genai.Client(api_key=self._api_key)
        client = self._client
        try:
            resp = await asyncio.to_thread(
                client.models.generate_content,
                model="gemini-2.5-flash-preview-tts",
                contents=req.text,
                config=gtypes.GenerateContentConfig(
                    response_modalities=["AUDIO"],
                    speech_config=gtypes.SpeechConfig(
                        voice_config=gtypes.VoiceConfig(
                            prebuilt_voice_config=gtypes.PrebuiltVoiceConfig(
                                voice_name=self._voice
                            )
                        )
                    ),
                ),
            )
        except Exception as e:
            raise TtsError("GEMINI_TTS_CALL", str(e)) from e

        try:
            audio_bytes = resp.candidates[0].content.parts[0].inline_data.data
        except (AttributeError, IndexError, KeyError) as e:
            raise TtsError("GEMINI_TTS_PARSE", str(e)) from e

        # Gemini returns 24 kHz PCM16 raw; wrap in WAV then transcode.
        from ....core.wav import pcm16_to_wav
        wav = pcm16_to_wav(audio_bytes, sample_rate_hz=24000, channels=1)
        # Exact duration from the PCM (2 bytes/sample @ 24000 Hz) — used to
        # bound the cast playback wait.
        duration_ms = round(len(audio_bytes) / 2 / 24000 * 1000)
        mp3 = await _wav_to_mp3(wav)
        return TtsResult(audio=mp3, mime="audio/mpeg", duration_estimate_ms=duration_ms)
