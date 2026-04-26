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

    meta_parts = [f"tone: {tone}"]
    if bg_detail:
        meta_parts.append(f"background: {bg_type} ({bg_detail})")
    else:
        meta_parts.append(f"background: {bg_type}")
    if actions != "none":
        meta_parts.append(f"actions: {actions}")
    meta_parts.append(f"scene: {scene}")
    meta_tag = ", ".join(meta_parts)

    if speaker.lower() == "unknown":
        text = f"[Voice user, {meta_tag}]: {spoken}"
    else:
        text = f"[{speaker} via voice, {meta_tag}]: {spoken}"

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
