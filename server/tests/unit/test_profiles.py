import pytest

from otto_voice.core.profiles import (
    PROFILES,
    ManualProfileSelector,
    SelectionContext,
    get_profile,
)


def test_required_profiles_present():
    for name in ["silent", "quiet", "normal", "loud"]:
        assert name in PROFILES


def test_silent_volume_is_zero_and_no_speaking():
    p = get_profile("silent")
    assert p.volume == 0
    assert p.interruption_allowed is False


def test_unknown_profile_raises():
    with pytest.raises(KeyError):
        get_profile("super_loud")


@pytest.mark.asyncio
async def test_manual_selector_returns_default():
    sel = ManualProfileSelector()
    chosen = await sel.select(SelectionContext(default_profile="quiet"))
    assert chosen == "quiet"
