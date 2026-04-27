"""Volume profiles + selector interface.

Spec §13. v1 ships ManualProfileSelector. v3 swaps in an automatic one
without changing the playback layer.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True, slots=True)
class VolumeProfile:
    name: str
    volume: int                 # 0–100
    speaking_policy: str = ""   # advisory text, e.g. "whisper" or "normal"
    interruption_allowed: bool = True


PROFILES: dict[str, VolumeProfile] = {
    "silent": VolumeProfile("silent", volume=0, speaking_policy="do not speak", interruption_allowed=False),
    "quiet": VolumeProfile("quiet", volume=20, speaking_policy="whisper"),
    "normal": VolumeProfile("normal", volume=50, speaking_policy="normal"),
    "loud": VolumeProfile("loud", volume=85, speaking_policy="loud"),
}


def get_profile(name: str) -> VolumeProfile:
    if name not in PROFILES:
        raise KeyError(f"unknown volume profile: {name}")
    return PROFILES[name]


@dataclass(slots=True)
class SelectionContext:
    """Fields that a future automatic selector might consult.

    v1 selector ignores them; the dataclass exists to lock in the
    forward-compat seam from `docs/extensibility.md`.
    """
    default_profile: str
    last_scene_summary: str | None = None
    room_id: str | None = None


class ProfileSelector(Protocol):
    async def select(self, ctx: SelectionContext) -> str: ...


class ManualProfileSelector:
    """v1 selector: always returns the configured default profile."""

    async def select(self, ctx: SelectionContext) -> str:
        return ctx.default_profile
