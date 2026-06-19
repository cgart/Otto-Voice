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
        from ....core.wav import pcm16_to_wav
        wav = pcm16_to_wav(wav_raw, sample_rate_hz=22050, channels=1)
        # Exact duration from the PCM (2 bytes/sample @ 22050 Hz) — used to
        # bound the cast playback wait.
        duration_ms = round(len(wav_raw) / 2 / 22050 * 1000)
        mp3 = await _wav_to_mp3(wav)
        return TtsResult(audio=mp3, mime="audio/mpeg", duration_estimate_ms=duration_ms)
