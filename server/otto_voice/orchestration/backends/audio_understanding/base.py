"""Audio-understanding backend interface + canonical schema."""
from __future__ import annotations

import json
from datetime import datetime
from typing import Protocol

from pydantic import BaseModel, Field, ValidationError


class Background(BaseModel):
    type: str = "unknown"
    detail: str = ""


class AudioClip(BaseModel):
    pcm16: bytes
    sample_rate_hz: int = 16000
    channels: int = 1
    captured_at: datetime
    duration_ms: int
    satellite_id: str
    room_id: str


class AudioUnderstanding(BaseModel):
    speaker: str = "unknown"
    heard: str = ""
    tone: str = ""
    background: Background = Field(default_factory=Background)
    actions: list[str] = Field(default_factory=list)
    scene: str = ""
    is_intelligible_speech: bool
    is_directed_at_assistant: bool


class BackendError(Exception):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


class BackendTimeout(BackendError):
    def __init__(self, detail: str = "") -> None:
        super().__init__("TIMEOUT", detail)


class BackendParseError(BackendError):
    def __init__(self, detail: str = "") -> None:
        super().__init__("PARSE", detail)


def parse_understanding_json(blob: str | dict) -> AudioUnderstanding:
    """Parse a backend response (JSON string or dict) into the
    canonical schema. Raises BackendParseError on failure."""
    try:
        data = blob if isinstance(blob, dict) else json.loads(blob)
        return AudioUnderstanding.model_validate(data)
    except (json.JSONDecodeError, ValidationError) as e:
        raise BackendParseError(str(e)) from e


class AudioUnderstandingBackend(Protocol):
    name: str

    async def understand(
        self,
        clip: AudioClip,
        *,
        budget_ms: int = 8000,
    ) -> AudioUnderstanding: ...
