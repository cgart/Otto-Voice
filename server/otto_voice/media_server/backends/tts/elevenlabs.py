"""ElevenLabs TTS adapter — returns MP3."""
from __future__ import annotations

import asyncio

from .base import TtsError, TtsRequest, TtsResult, TtsTimeout


class ElevenLabsTtsBackend:
    name = "elevenlabs"

    def __init__(self, *, api_key: str, voice_id: str) -> None:
        self._api_key = api_key
        self._voice_id = voice_id

    async def synthesize(self, req: TtsRequest, *, budget_ms: int = 8000) -> TtsResult:
        try:
            return await asyncio.wait_for(self._synth(req), timeout=budget_ms / 1000.0)
        except asyncio.TimeoutError as e:
            raise TtsTimeout("elevenlabs timeout") from e

    async def _synth(self, req: TtsRequest) -> TtsResult:
        try:
            from elevenlabs.client import ElevenLabs  # type: ignore
        except Exception as e:  # pragma: no cover
            raise TtsError("MISSING_SDK", str(e)) from e
        client = ElevenLabs(api_key=self._api_key)
        try:
            audio_stream = await asyncio.to_thread(
                client.text_to_speech.convert,
                voice_id=self._voice_id,
                text=req.text,
                output_format="mp3_44100_128",
            )
            chunks: list[bytes] = []
            for chunk in audio_stream:
                if isinstance(chunk, (bytes, bytearray)):
                    chunks.append(bytes(chunk))
            audio = b"".join(chunks)
        except Exception as e:
            raise TtsError("ELEVENLABS_CALL", str(e)) from e
        # mp3_44100_128 is 128 kbps == 16 bytes/ms, so the byte length is a
        # good duration estimate (used to bound the cast playback wait).
        return TtsResult(
            audio=audio,
            mime="audio/mpeg",
            duration_estimate_ms=round(len(audio) / 16),
        )
