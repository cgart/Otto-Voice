"""Gemini multimodal audio-understanding adapter.

Spec §9.5. Submits the captured PCM clip and parses a strict JSON
response into the canonical AudioUnderstanding schema.

The Gemini SDK is imported lazily so unit tests can use the
FakeAudioUnderstandingBackend without needing the real lib installed.
"""
from __future__ import annotations

import asyncio
import logging

# The AU prompt is configurable (`audio_understanding.gemini.prompt`); the
# default lives in core.config as the single source shared with the console
# editor. When no prompt is supplied the backend falls back to it.
from ....core.config import DEFAULT_GEMINI_AU_PROMPT
from ....core.wav import pcm16_to_wav
from .base import (
    AudioClip,
    AudioUnderstanding,
    BackendError,
    BackendTimeout,
    parse_understanding_json,
)

log = logging.getLogger(__name__)


class GeminiAudioUnderstandingBackend:
    name = "gemini"

    def __init__(
        self,
        *,
        api_key: str,
        model: str = "gemini-2.5-pro",
        prompt: str | None = None,
        timeout_ms: int = 20000,
    ) -> None:
        self._api_key = api_key
        self._model = model
        # Empty/None prompt falls back to the shipped default.
        self._prompt = prompt or DEFAULT_GEMINI_AU_PROMPT
        self._timeout_ms = timeout_ms
        self._client = None  # lazily constructed, reused across turns

    async def understand(
        self,
        clip: AudioClip,
        *,
        budget_ms: int | None = None,
        effective_prompt: str | None = None,
    ) -> AudioUnderstanding:
        timeout_ms = budget_ms if budget_ms is not None else self._timeout_ms
        prompt = effective_prompt if effective_prompt is not None else self._prompt
        if effective_prompt is not None:
            log.debug("Gemini AU using assembled effective prompt")
        log.info(
            "Gemini AU request start model=%s duration_ms=%s timeout_ms=%s bytes=%s",
            self._model,
            clip.duration_ms,
            timeout_ms,
            len(clip.pcm16),
        )
        try:
            result = await asyncio.wait_for(
                self._understand(clip, prompt),
                timeout=timeout_ms / 1000.0,
            )
            log.info("Gemini AU request ok model=%s duration_ms=%s", self._model, clip.duration_ms)
            return result
        except TimeoutError as e:
            log.warning(
                "Gemini AU timeout model=%s duration_ms=%s timeout_ms=%s",
                self._model,
                clip.duration_ms,
                timeout_ms,
            )
            raise BackendTimeout("gemini timeout") from e

    async def _understand(self, clip: AudioClip, prompt: str) -> AudioUnderstanding:
        try:
            from google import genai  # type: ignore
            from google.genai import types as gtypes  # type: ignore
        except Exception as e:  # pragma: no cover - import-time guard
            raise BackendError("MISSING_SDK", str(e)) from e

        wav = pcm16_to_wav(clip.pcm16, clip.sample_rate_hz, clip.channels)
        if self._client is None:
            self._client = genai.Client(api_key=self._api_key)
        client = self._client
        try:
            resp = await asyncio.to_thread(
                client.models.generate_content,
                model=self._model,
                contents=[
                    gtypes.Part.from_bytes(data=wav, mime_type="audio/wav"),
                    prompt,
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
