from datetime import datetime, timezone

from otto_voice.orchestration.backends.audio_understanding import AudioUnderstanding, Background
from otto_voice.orchestration.backends.openclaw import RoomContext, build_voice_event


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
    # New format: voice-style turn header + transcript. Room/timestamp
    # live in metadata, not in the prose.
    assert "Alex via voice" in ev.text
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


def test_no_actions_omits_actions_clause():
    when = datetime(2026, 4, 26, 18, 30, tzinfo=timezone.utc)
    ev = build_voice_event(_au(actions=[]), RoomContext(id="lr", name="Living Room"), when)
    # When there are no actions, the clause is dropped from the text
    # (rather than rendered as "actions: none").
    assert "actions:" not in ev.text
    assert ev.metadata["actions"] == []


def test_unknown_speaker_uses_voice_user_label():
    when = datetime(2026, 4, 26, 18, 30, tzinfo=timezone.utc)
    ev = build_voice_event(_au(speaker="unknown"), RoomContext(id="lr", name="Living Room"), when)
    assert ev.text.startswith("[Voice user")
    assert "via voice" not in ev.text


def test_empty_transcript_renders_placeholder():
    when = datetime(2026, 4, 26, 18, 30, tzinfo=timezone.utc)
    ev = build_voice_event(_au(heard=""), RoomContext(id="lr", name="Living Room"), when)
    assert "(no transcript)" in ev.text
