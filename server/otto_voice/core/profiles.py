"""Volume profiles + selector interface.

Spec §13. v1 shipped `ManualProfileSelector`; v3 adds the automatic,
room-loudness-driven `AutoProfileSelector` behind the same Protocol so
the playback layer is unchanged (see `docs/extensibility.md`).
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


# Human-facing scenario for each of the three auto-selectable levels, so
# logs / the console read as "quiet (night)" etc. `silent` is excluded —
# it is never auto-selected.
PROFILE_SCENES: dict[str, str] = {
    "quiet": "night",
    "normal": "day",
    "loud": "party",
}


def scene_for_profile(name: str) -> str:
    """Return the human scenario label for a profile (``""`` if none)."""
    return PROFILE_SCENES.get(name, "")


def profile_for_loudness(rms: float, *, quiet_max: float, normal_max: float) -> str:
    """Map a measured ambient loudness (int16 RMS) to a profile name.

    Below `quiet_max` → ``quiet``; below `normal_max` → ``normal``;
    louder → ``loud``. Thresholds are ascending so a noisier room plays
    back louder. ``silent`` is never auto-selected (it suppresses speech
    entirely and is an explicit manual choice only).
    """
    if rms < quiet_max:
        return "quiet"
    if rms < normal_max:
        return "normal"
    return "loud"


@dataclass(slots=True)
class SelectionContext:
    """Fields a profile selector may consult.

    `default_profile` is the persisted config default (fallback);
    `user_selected_profile` is the operator's runtime choice
    (`state.volume_profile`); `measured_loudness` is the latest ambient
    RMS from the `LoudnessMonitor` (``None`` until the first sample).
    """
    default_profile: str
    user_selected_profile: str | None = None
    measured_loudness: float | None = None
    quiet_max: float = 500.0
    normal_max: float = 2000.0
    last_scene_summary: str | None = None
    room_id: str | None = None


class ProfileSelector(Protocol):
    async def select(self, ctx: SelectionContext) -> str: ...


class ManualProfileSelector:
    """Returns the operator's runtime profile choice.

    Falls back to the configured `default_profile` when no runtime
    profile has been selected yet.
    """

    async def select(self, ctx: SelectionContext) -> str:
        return ctx.user_selected_profile or ctx.default_profile


class AutoProfileSelector:
    """Picks a profile from the measured ambient room loudness (spec §13
    v3). Falls back to the operator's runtime choice (then the config
    default) until the first loudness sample is available."""

    async def select(self, ctx: SelectionContext) -> str:
        if ctx.measured_loudness is None:
            return ctx.user_selected_profile or ctx.default_profile
        return profile_for_loudness(
            ctx.measured_loudness,
            quiet_max=ctx.quiet_max,
            normal_max=ctx.normal_max,
        )
