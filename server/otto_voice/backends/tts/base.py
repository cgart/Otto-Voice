"""TTS backend interface."""
from __future__ import annotations

from typing import Literal, Protocol

from pydantic import BaseModel


class TtsRequest(BaseModel):
    text: str
    voice_profile: str = "default"
    output_format: Literal["mp3"] = "mp3"


class TtsResult(BaseModel):
    audio: bytes
    mime: str = "audio/mpeg"
    duration_estimate_ms: int | None = None


class TtsError(Exception):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


class TtsTimeout(TtsError):
    def __init__(self, detail: str = "") -> None:
        super().__init__("TIMEOUT", detail)


class TtsBackend(Protocol):
    name: str

    async def synthesize(self, req: TtsRequest, *, budget_ms: int = 8000) -> TtsResult: ...
