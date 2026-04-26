"""Gemini multimodal audio-understanding adapter.

Spec §9.5. Submits the captured PCM clip and parses a strict JSON
response into the canonical AudioUnderstanding schema.

The Gemini SDK is imported lazily so unit tests can use the
FakeAudioUnderstandingBackend without needing the real lib installed.
"""
from __future__ import annotations

import asyncio
import io
import json
import logging
import struct

from .base import (
    AudioClip,
    AudioUnderstanding,
    BackendError,
    BackendTimeout,
    parse_understanding_json,
)

log = logging.getLogger(__name__)


PROMPT = """You will receive an audio clip captured by a home voice assistant.
Analyze the clip and return ONLY a JSON object with this exact schema:

{
  "speaker": "<guessed identity or 'unknown'>",
  "heard": "<verbatim transcript>",
  "tone": "<short emotional/delivery description>",
  "background": {"type": "<broad category>", "detail": "<short detail>"},
  "actions": ["<non-verbal action>", ...],
  "scene": "<short acoustic situation>",
  "is_intelligible_speech": <true|false>,
  "is_directed_at_assistant": <true|false>
}

Rules:
- "is_intelligible_speech" is false ONLY for clear non-speech or unusable speech.
- "is_directed_at_assistant" is true only if the user appears to be addressing the assistant.
- Do NOT include any other fields.
- Do NOT wrap the JSON in markdown.
- Output the JSON object and nothing else.
"""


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
    buf.write(struct.pack("<IHHIIHH", 16, 1, channels, sample_rate_hz, byte_rate, block_align, bits_per_sample))
    buf.write(b"data")
    buf.write(struct.pack("<I", data_size))
    buf.write(pcm16)
    return buf.getvalue()


class GeminiAudioUnderstandingBackend:
    name = "gemini"

    def __init__(self, *, api_key: str, model: str = "gemini-2.5-pro", timeout_ms: int = 20000) -> None:
        self._api_key = api_key
        self._model = model
        self._timeout_ms = timeout_ms

    async def understand(
        self,
        clip: AudioClip,
        *,
        budget_ms: int | None = None,
    ) -> AudioUnderstanding:
        timeout_ms = budget_ms if budget_ms is not None else self._timeout_ms
        log.info(
            "Gemini AU request start model=%s duration_ms=%s timeout_ms=%s bytes=%s",
            self._model,
            clip.duration_ms,
            timeout_ms,
            len(clip.pcm16),
        )
        try:
            result = await asyncio.wait_for(self._understand(clip), timeout=timeout_ms / 1000.0)
            log.info("Gemini AU request ok model=%s duration_ms=%s", self._model, clip.duration_ms)
            return result
        except asyncio.TimeoutError as e:
            log.warning("Gemini AU timeout model=%s duration_ms=%s timeout_ms=%s", self._model, clip.duration_ms, timeout_ms)
            raise BackendTimeout("gemini timeout") from e

    async def _understand(self, clip: AudioClip) -> AudioUnderstanding:
        try:
            from google import genai  # type: ignore
            from google.genai import types as gtypes  # type: ignore
        except Exception as e:  # pragma: no cover - import-time guard
            raise BackendError("MISSING_SDK", str(e)) from e

        wav = pcm16_to_wav(clip.pcm16, clip.sample_rate_hz, clip.channels)
        client = genai.Client(api_key=self._api_key)
        try:
            resp = await asyncio.to_thread(
                client.models.generate_content,
                model=self._model,
                contents=[
                    gtypes.Part.from_bytes(data=wav, mime_type="audio/wav"),
                    PROMPT,
                ],
                config=gtypes.GenerateContentConfig(
                    response_mime_type="application/json",
                    temperature=0.2,
                ),
            )
        except Exception as e:
            raise BackendError("GEMINI_CALL", str(e)) from e

        text = (resp.text or "").strip()
        if not text:
            raise BackendError("EMPTY", "no text returned")
        # Try direct parse; if Gemini wrapped output in fences, strip them.
        if text.startswith("```"):
            text = text.strip("`").lstrip("json").strip()
        return parse_understanding_json(text)
