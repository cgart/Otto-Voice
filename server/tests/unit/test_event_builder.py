from datetime import datetime, timezone

from otto_voice.backends.audio_understanding import AudioUnderstanding, Background
from otto_voice.backends.openclaw import RoomContext, build_voice_event


def _au(**overrides) -> AudioUnderstanding:
    base = dict(
        speaker="Alex",
        heard="hello otto",
        tone="casual",
        background=Background(type="kitchen", detail="dishwasher"),
        actions=["snapping fingers"],
        scene="kitchen evening",
        is_intelligible_speech=True,
        is_directed_at_assistant=True,
    )
    base.update(overrides)
    return AudioUnderstanding(**base)


def test_text_contains_required_fields():
    when = datetime(2026, 4, 26, 18, 30, tzinfo=timezone.utc)
    ev = build_voice_event(_au(), RoomContext(id="lr", name="Living Room"), when)
    assert "Living Room" in ev.text
    assert "Alex" in ev.text
    assert "hello otto" in ev.text
    assert "kitchen" in ev.text
    assert "snapping fingers" in ev.text


def test_metadata_carries_structured_fields():
    when = datetime(2026, 4, 26, 18, 30, tzinfo=timezone.utc)
    ev = build_voice_event(_au(), RoomContext(id="lr", name="Living Room"), when)
    md = ev.metadata
    assert md["speaker"] == "Alex"
    assert md["scene"] == "kitchen evening"
    assert md["background"] == {"type": "kitchen", "detail": "dishwasher"}
    assert md["actions"] == ["snapping fingers"]
    assert md["room_id"] == "lr"
    assert md["captured_at"] == when.isoformat()


def test_no_actions_renders_none():
    when = datetime(2026, 4, 26, 18, 30, tzinfo=timezone.utc)
    ev = build_voice_event(_au(actions=[]), RoomContext(id="lr", name="Living Room"), when)
    assert "Actions: none" in ev.text


def test_empty_transcript_renders_placeholder():
    when = datetime(2026, 4, 26, 18, 30, tzinfo=timezone.utc)
    ev = build_voice_event(_au(heard=""), RoomContext(id="lr", name="Living Room"), when)
    assert "(no transcript)" in ev.text
