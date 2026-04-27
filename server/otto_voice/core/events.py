"""Internal event types passed between components.

These dataclasses are the only payloads on the in-process event bus.
Keeping them small and explicit makes the orchestrator easy to test.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(slots=True)
class WakeEvent:
    satellite_id: str
    phrase_id: str
    confidence: float
    timestamp: datetime = field(default_factory=_utcnow)


@dataclass(slots=True)
class CaptureClip:
    satellite_id: str
    pcm16: bytes
    sample_rate_hz: int
    duration_ms: int
    captured_at: datetime
    room_id: str


@dataclass(slots=True)
class PlaybackEvent:
    phase: str          # "start" | "end" | "fail"
    detail: str | None = None
    timestamp: datetime = field(default_factory=_utcnow)


@dataclass(slots=True)
class SatelliteConnection:
    satellite_id: str
    connected: bool
    timestamp: datetime = field(default_factory=_utcnow)
