import pytest

from otto_voice.orchestration.backends.audio_understanding import (
    AudioUnderstanding,
    BackendParseError,
    parse_understanding_json,
)


VALID = {
    "speaker": "Alex",
    "heard": "what's the weather",
    "tone": "casual",
    "background": {"type": "kitchen", "detail": "dishwasher"},
    "actions": [],
    "scene": "kitchen, evening",
    "is_intelligible_speech": True,
    "is_directed_at_assistant": True,
}


def test_parse_dict_valid():
    au = parse_understanding_json(VALID)
    assert isinstance(au, AudioUnderstanding)
    assert au.speaker == "Alex"
    assert au.is_intelligible_speech is True


def test_parse_string_valid():
    import json

    au = parse_understanding_json(json.dumps(VALID))
    assert au.heard == "what's the weather"


def test_parse_invalid_json_raises():
    with pytest.raises(BackendParseError):
        parse_understanding_json("not-json")


def test_parse_missing_required_raises():
    bad = dict(VALID)
    del bad["is_intelligible_speech"]
    with pytest.raises(BackendParseError):
        parse_understanding_json(bad)


def test_defaults_for_optional_fields():
    minimal = {
        "is_intelligible_speech": False,
        "is_directed_at_assistant": False,
    }
    au = parse_understanding_json(minimal)
    assert au.speaker == "unknown"
    assert au.heard == ""
    assert au.background.type == "unknown"
    assert au.actions == []
    assert au.route == "main"


def test_route_home_preserved():
    d = dict(VALID)
    d["route"] = "home"
    au = parse_understanding_json(d)
    assert au.route == "home"


def test_route_main_preserved():
    d = dict(VALID)
    d["route"] = "main"
    au = parse_understanding_json(d)
    assert au.route == "main"


def test_missing_route_defaults_to_main():
    au = parse_understanding_json(dict(VALID))
    assert au.route == "main"


@pytest.mark.parametrize("bad", [123, " unknown ", ["home"], {"route": "home"}])
def test_invalid_route_defaults_to_main(bad):
    d = dict(VALID)
    d["route"] = bad
    au = parse_understanding_json(d)
    assert au.route == "main"
