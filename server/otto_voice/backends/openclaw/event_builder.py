"""Build a `VoiceEvent` from an `AudioUnderstanding` + room context."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from ..audio_understanding import AudioUnderstanding
from .connector import VoiceEvent


@dataclass(frozen=True, slots=True)
class RoomContext:
    id: str
    name: str


def build_voice_event(
    au: AudioUnderstanding,
    room: RoomContext,
    when: datetime,
) -> VoiceEvent:
    spoken = au.heard.strip() or "(no transcript)"
    speaker = au.speaker or "unknown"
    tone = au.tone or "neutral"
    scene = au.scene or "unknown"
    bg_type = au.background.type or "unknown"
    bg_detail = au.background.detail or ""
    actions = ", ".join(au.actions) if au.actions else "none"

    text = (
        f"[{room.name}, {when.strftime('%H:%M')}] "
        f"{speaker} said: \"{spoken}\"\n"
        f"Tone: {tone}. Scene: {scene}. "
        f"Background: {bg_type} ({bg_detail}). "
        f"Actions: {actions}."
    )

    metadata = {
        "speaker": speaker,
        "tone": tone,
        "scene": scene,
        "background": {"type": bg_type, "detail": bg_detail},
        "actions": list(au.actions),
        "transcript": spoken,
        "room_id": room.id,
        "room_name": room.name,
        "captured_at": when.isoformat(),
    }
    return VoiceEvent(text=text, metadata=metadata)
