"""Local Piper TTS adapter — runs `piper` subprocess, transcodes to MP3."""
from __future__ import annotations

import asyncio

from .base import TtsError, TtsRequest, TtsResult, TtsTimeout
from .gemini import _wav_to_mp3  # reuse transcode helper


class PiperTtsBackend:
    name = "piper"

    def __init__(self, *, voice_path: str) -> None:
        self._voice_path = voice_path

    async def synthesize(self, req: TtsRequest, *, budget_ms: int = 8000) -> TtsResult:
        try:
            return await asyncio.wait_for(self._synth(req), timeout=budget_ms / 1000.0)
        except asyncio.TimeoutError as e:
            raise TtsTimeout("piper timeout") from e

    async def _synth(self, req: TtsRequest) -> TtsResult:
        proc = await asyncio.create_subprocess_exec(
            "piper",
            "--model", self._voice_path,
            "--output_raw",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        wav_raw, err = await proc.communicate(input=req.text.encode("utf-8"))
        if proc.returncode != 0:
            raise TtsError("PIPER", err.decode("utf-8", "replace")[:300])
        # Piper --output_raw emits 22050 Hz PCM16 mono.
        from ..audio_understanding.gemini import pcm16_to_wav
        wav = pcm16_to_wav(wav_raw, sample_rate_hz=22050, channels=1)
        mp3 = await _wav_to_mp3(wav)
        return TtsResult(audio=mp3, mime="audio/mpeg")
