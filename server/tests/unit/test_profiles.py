import pytest

from otto_voice.core.profiles import (
    PROFILES,
    AutoProfileSelector,
    ManualProfileSelector,
    SelectionContext,
    get_profile,
    profile_for_loudness,
    scene_for_profile,
)


def test_auto_levels_map_to_night_day_party():
    """The three auto-selectable levels carry their scenario labels."""
    assert scene_for_profile("quiet") == "night"
    assert scene_for_profile("normal") == "day"
    assert scene_for_profile("loud") == "party"
    assert scene_for_profile("silent") == ""  # never auto-selected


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
async def test_manual_selector_returns_default_when_no_runtime_choice():
    """@req CORE-R33: falls back to the config default when the operator
    has not picked a runtime profile."""
    sel = ManualProfileSelector()
    chosen = await sel.select(SelectionContext(default_profile="quiet"))
    assert chosen == "quiet"


@pytest.mark.asyncio
async def test_manual_selector_prefers_runtime_choice():
    """@req CORE-R33: the operator's runtime profile choice wins."""
    sel = ManualProfileSelector()
    chosen = await sel.select(
        SelectionContext(default_profile="normal", user_selected_profile="loud")
    )
    assert chosen == "loud"


@pytest.mark.parametrize(
    "rms,expected",
    [(0.0, "quiet"), (499.0, "quiet"), (500.0, "normal"), (1999.0, "normal"),
     (2000.0, "loud"), (9000.0, "loud")],
)
def test_profile_for_loudness_thresholds(rms, expected):
    """@req CORE-R34: ascending thresholds map loudness to a profile."""
    assert profile_for_loudness(rms, quiet_max=500.0, normal_max=2000.0) == expected


@pytest.mark.asyncio
async def test_auto_selector_maps_measured_loudness():
    """@req CORE-R35: the auto selector picks a profile from the measured
    loudness using the context thresholds."""
    sel = AutoProfileSelector()
    ctx = SelectionContext(
        default_profile="normal", measured_loudness=3000.0,
        quiet_max=500.0, normal_max=2000.0,
    )
    assert await sel.select(ctx) == "loud"


@pytest.mark.asyncio
async def test_auto_selector_falls_back_without_a_sample():
    """@req CORE-R35: with no loudness sample yet, the auto selector falls
    back to the operator's runtime choice (then the config default)."""
    sel = AutoProfileSelector()
    assert await sel.select(
        SelectionContext(default_profile="normal", user_selected_profile="quiet")
    ) == "quiet"
    assert await sel.select(SelectionContext(default_profile="normal")) == "normal"
