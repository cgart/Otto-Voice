"""Unit tests tracing every CORE-Rn requirement.

Each test covers exactly one normative "shall" from
``server/otto_voice/core/README.md §Requirements``.

Doxygen link format: ``@req CORE-Rn``.
"""
from __future__ import annotations

import importlib
import struct
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest
from pydantic import ValidationError

from otto_voice.core.config import (
    AudioConfig,
    ConfigStore,
    RuntimeConfig,
    SilenceConfig,
    TtsConfig,
)
from otto_voice.core.events import (
    CaptureClip,
    PlaybackEvent,
    SatelliteConnection,
    WakeEvent,
)
from otto_voice.core.profiles import (
    PROFILES,
    AutoProfileSelector,
    ManualProfileSelector,
    ProfileSelector,
    SelectionContext,
    VolumeProfile,
    get_profile,
    profile_for_loudness,
)
from otto_voice.core.state import (
    IllegalTransition,
    RuntimeState,
    StateMachine,
    StateSnapshot,
)
from otto_voice.core.wav import pcm16_to_wav


# ---------------------------------------------------------------------------
# CORE-R1 / CORE-R2 — layering + public API surface
# ---------------------------------------------------------------------------


def test_core_no_capture_import():
    """@req CORE-R1: core must not import from capture/orchestration/media_server."""
    import otto_voice.core as pkg

    src = Path(pkg.__file__).parent
    for py in src.rglob("*.py"):
        text = py.read_text()
        assert "from ..capture" not in text, py
        assert "from ..orchestration" not in text, py
        assert "from ..media_server" not in text, py
        assert "otto_voice.capture" not in text, py
        assert "otto_voice.orchestration" not in text, py
        assert "otto_voice.media_server" not in text, py


def test_core_public_api_exports():
    """@req CORE-R2: every public type is importable from otto_voice.core."""
    from otto_voice.core import (  # noqa: F401
        AudioConfig,
        AudioUnderstandingConfig,
        CaptureClip,
        ConfigStore,
        ControlApi,
        ElevenLabsTtsConfig,
        GeminiAuConfig,
        GeminiTtsConfig,
        IngestConfig,
        IngestServer,
        ManualProfileSelector,
        GatewayConfig,
        PiperTtsConfig,
        PlaybackConfig,
        PlaybackEvent,
        PROFILES,
        ProfileSelector,
        RoomConfig,
        RuntimeConfig,
        RuntimeState,
        SatelliteConnection,
        SelectionContext,
        SilenceConfig,
        StateMachine,
        TtsConfig,
        VolumeProfile,
        WakeEvent,
        WakeWordConfig,
        get_profile,
        pcm16_to_wav,
    )


# ---------------------------------------------------------------------------
# CORE-R10 — RuntimeConfig top-level sections
# ---------------------------------------------------------------------------


def test_runtime_config_top_level_sections():
    """@req CORE-R10: RuntimeConfig carries exactly the required sections."""
    fields = set(RuntimeConfig.model_fields.keys())
    for section in ("gateway", "esphome", "audio_understanding", "tts", "playback", "audio", "wakeword", "room", "conversation"):
        assert section in fields, section


def test_esphome_bridge_config_defaults_and_bounds():
    """@req CORE-R87: the esphome bridge section defaults to disabled
    (empty host) with a 6053 port bound to [1, 65535]."""
    from pydantic import ValidationError

    from otto_voice.core.config import EsphomeBridgeConfig

    ec = RuntimeConfig.model_validate(_min_config_payload()).esphome
    assert ec.host == "" and ec.port == 6053
    assert ec.satellite_id == "otto_ai_assistant"
    assert ec.password == "" and ec.noise_psk == ""
    assert ec.mdns_timeout_s == 3.0
    with pytest.raises(ValidationError):
        EsphomeBridgeConfig(mdns_timeout_s=0)
    with pytest.raises(ValidationError):
        EsphomeBridgeConfig(port=0)
    with pytest.raises(ValidationError):
        EsphomeBridgeConfig(port=70000)


# ---------------------------------------------------------------------------
# CORE-R11 — unknown fields accepted; bad backend enum fails
# ---------------------------------------------------------------------------


def _min_config_payload(**extra):
    """Minimum valid RuntimeConfig payload with optional extra fields."""
    base = {
        "gateway": {"base_url": "http://x", "gateway_token": "t", "session_key": "s"},
        "audio_understanding": {"backend": "gemini", "gemini": {"api_key": "k"}},
        "tts": {"backend": "elevenlabs", "elevenlabs": {"api_key": "k", "voice_id": "v"}},
    }
    base.update(extra)
    return base


def test_runtime_config_unknown_field_accepted():
    """@req CORE-R11: unknown fields are silently accepted (forward compat)."""
    payload = _min_config_payload(future_field="x", another_new="y")
    cfg = RuntimeConfig.model_validate(payload)
    assert cfg is not None


def test_runtime_config_bad_au_backend_fails():
    """@req CORE-R11: bad audio_understanding.backend value fails validation."""
    with pytest.raises(ValidationError):
        RuntimeConfig.model_validate({"audio_understanding": {"backend": "unknown_backend"}})


def test_runtime_config_bad_tts_backend_fails():
    """@req CORE-R11: bad tts.backend value fails validation."""
    with pytest.raises(ValidationError):
        RuntimeConfig.model_validate({"tts": {"backend": "bogus"}})


# ---------------------------------------------------------------------------
# CORE-R12 — audio field range constraints
# ---------------------------------------------------------------------------


def test_ring_buffer_seconds_below_min_fails():
    """@req CORE-R12: ring_buffer_seconds < 5 fails validation."""
    with pytest.raises(ValidationError):
        AudioConfig(ring_buffer_seconds=4.9)


def test_ring_buffer_seconds_above_max_fails():
    """@req CORE-R12: ring_buffer_seconds > 15 fails validation."""
    with pytest.raises(ValidationError):
        AudioConfig(ring_buffer_seconds=15.1)


def test_prebuffer_seconds_negative_fails():
    """@req CORE-R12: prebuffer_seconds < 0 fails validation."""
    with pytest.raises(ValidationError):
        AudioConfig(prebuffer_seconds=-0.1)


def test_max_utterance_seconds_below_min_fails():
    """@req CORE-R12: max_utterance_seconds < 5 fails validation."""
    with pytest.raises(ValidationError):
        AudioConfig(max_utterance_seconds=4)


def test_max_utterance_seconds_above_max_fails():
    """@req CORE-R12: max_utterance_seconds > 60 fails validation."""
    with pytest.raises(ValidationError):
        AudioConfig(max_utterance_seconds=61)


# ---------------------------------------------------------------------------
# CORE-R13 — default values
# ---------------------------------------------------------------------------


def test_default_max_utterance_seconds():
    """@req CORE-R13: default max_utterance_seconds is 10."""
    assert AudioConfig().max_utterance_seconds == 10


def test_default_prebuffer_seconds():
    """@req CORE-R13: default prebuffer_seconds is 2.5."""
    assert AudioConfig().prebuffer_seconds == 2.5


def test_default_silence_params():
    """@req CORE-R13: SilenceConfig defaults match architecture §6."""
    s = SilenceConfig()
    assert s.fixed_threshold == 520.0
    assert s.silence_duration_ms == 1500
    assert s.smoothing_alpha == 0.2


def test_default_confidence_threshold():
    """@req CORE-R13: wakeword confidence_threshold default is 0.5."""
    from otto_voice.core.config import WakeWordConfig
    assert WakeWordConfig(model_path="/x", phrase_id="y").confidence_threshold == 0.5


def test_default_volume_profile():
    """@req CORE-R13: playback.default_profile default is 'normal'."""
    from otto_voice.core.config import PlaybackConfig
    assert PlaybackConfig().default_profile == "normal"


def test_default_volume_mode_settings():
    """@req CORE-R13: playback profiles default on, auto volume default off
    with 30 s sampling and ascending RMS thresholds."""
    from otto_voice.core.config import PlaybackConfig
    pb = PlaybackConfig()
    assert pb.profile_enabled is True
    assert pb.auto_volume.enabled is False
    assert pb.auto_volume.measure_interval_seconds == 30.0
    assert pb.auto_volume.report_interval_seconds == 30.0
    assert pb.auto_volume.thresholds.quiet_max == 500.0
    assert pb.auto_volume.thresholds.normal_max == 2000.0


def test_profile_volumes_default_to_registry_and_are_configurable():
    """@req CORE-R13: per-profile playback volumes default to the built-in
    registry levels and can be overridden + looked up by name."""
    from otto_voice.core.config import PlaybackConfig, ProfileVolumesConfig
    pv = PlaybackConfig().profile_volumes
    assert (pv.silent, pv.quiet, pv.normal, pv.loud) == (0, 20, 50, 85)
    assert pv.volume_for("loud") == 85
    custom = ProfileVolumesConfig(loud=70)
    assert custom.volume_for("loud") == 70


def test_default_cooldown_seconds():
    """@req CORE-R13: playback.cooldown_seconds default is 2.0."""
    from otto_voice.core.config import PlaybackConfig
    assert PlaybackConfig().cooldown_seconds == 2.0


# ---------------------------------------------------------------------------
# CORE-R14 — required_secrets()
# ---------------------------------------------------------------------------


def test_required_secrets_gemini_missing_key():
    """@req CORE-R14: gemini AU without api_key appears in required_secrets."""
    cfg = RuntimeConfig.model_validate(
        _min_config_payload(audio_understanding={"backend": "gemini", "gemini": None})
    )
    secrets = cfg.required_secrets()
    assert any("gemini" in s for s in secrets)


def test_required_secrets_piper_no_secrets():
    """@req CORE-R14: Piper TTS contributes no secret slots."""
    cfg = RuntimeConfig.model_validate(
        _min_config_payload(tts={"backend": "piper", "piper": {"voice_path": "/x"}})
    )
    secrets = cfg.required_secrets()
    tts_secrets = [s for s in secrets if s.startswith("tts.piper")]
    assert tts_secrets == []


# ---------------------------------------------------------------------------
# CORE-R15 — ConfigStore.save() permissions and atomic write
# ---------------------------------------------------------------------------


def test_config_store_save_creates_file_mode_0600(tmp_path):
    """@req CORE-R15: save() creates the file with mode 0600."""
    store = ConfigStore(tmp_path / "runtime.json")
    cfg = RuntimeConfig.model_validate(_min_config_payload())
    store.save(cfg)
    mode = (tmp_path / "runtime.json").stat().st_mode & 0o777
    assert mode == 0o600


def test_config_store_save_roundtrips(tmp_path):
    """@req CORE-R15: persisted JSON can be loaded back unchanged."""
    store = ConfigStore(tmp_path / "runtime.json")
    cfg = RuntimeConfig.model_validate(_min_config_payload())
    store.save(cfg)
    loaded = store.load()
    assert loaded is not None
    assert loaded.model_dump() == cfg.model_dump()


# ---------------------------------------------------------------------------
# CORE-R16 — ConfigStore.load() returns None on missing/corrupt file
# ---------------------------------------------------------------------------


def test_config_store_load_missing_file(tmp_path):
    """@req CORE-R16: load() returns None when file does not exist."""
    store = ConfigStore(tmp_path / "runtime.json")
    assert store.load() is None


def test_config_store_load_corrupt_json(tmp_path):
    """@req CORE-R16: load() returns None on malformed JSON."""
    p = tmp_path / "runtime.json"
    p.write_text("{bad json")
    store = ConfigStore(p)
    assert store.load() is None


def test_config_store_load_invalid_schema(tmp_path):
    """@req CORE-R16: load() returns None when JSON fails Pydantic validation."""
    p = tmp_path / "runtime.json"
    p.write_text('{"tts": {"backend": "not_valid_enum"}}')
    store = ConfigStore(p)
    assert store.load() is None


# ---------------------------------------------------------------------------
# CORE-R17 — ConfigStore.apply()
# ---------------------------------------------------------------------------


def test_config_store_apply_validates_and_persists(tmp_path):
    """@req CORE-R17: apply() validates payload and persists it."""
    store = ConfigStore(tmp_path / "runtime.json")
    cfg = store.apply(_min_config_payload())
    assert isinstance(cfg, RuntimeConfig)
    assert (tmp_path / "runtime.json").exists()


def test_config_store_apply_raises_on_bad_payload(tmp_path):
    """@req CORE-R17: apply() raises on invalid payload."""
    store = ConfigStore(tmp_path / "runtime.json")
    with pytest.raises(Exception):
        store.apply({"tts": {"backend": "bad"}})


# ---------------------------------------------------------------------------
# CORE-R20 — RuntimeState enum values
# ---------------------------------------------------------------------------


def test_runtime_state_eight_values():
    """@req CORE-R20: RuntimeState has exactly 8 states."""
    names = {s.name for s in RuntimeState}
    assert names == {
        "UNCONFIGURED", "IDLE", "WAKE_HIT", "CAPTURING",
        "PROCESSING", "RESPONDING", "COOLDOWN", "ERROR",
    }


def test_runtime_state_string_values_match_names():
    """@req CORE-R20: string value of each state matches its name."""
    for state in RuntimeState:
        assert state.value == state.name


# ---------------------------------------------------------------------------
# CORE-R21 — transition table
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("start,ok,bad", [
    (RuntimeState.UNCONFIGURED, RuntimeState.IDLE, RuntimeState.WAKE_HIT),
    (RuntimeState.IDLE, RuntimeState.WAKE_HIT, RuntimeState.CAPTURING),
    (RuntimeState.WAKE_HIT, RuntimeState.CAPTURING, RuntimeState.IDLE),
    (RuntimeState.CAPTURING, RuntimeState.PROCESSING, RuntimeState.IDLE),
    (RuntimeState.PROCESSING, RuntimeState.RESPONDING, RuntimeState.IDLE),
    (RuntimeState.RESPONDING, RuntimeState.COOLDOWN, RuntimeState.IDLE),
    (RuntimeState.COOLDOWN, RuntimeState.IDLE, RuntimeState.WAKE_HIT),
    (RuntimeState.ERROR, RuntimeState.IDLE, RuntimeState.CAPTURING),
])
def test_transition_table(start, ok, bad):
    """@req CORE-R21: allowed transitions succeed; illegal ones raise."""
    sm = StateMachine()
    # Force internal state to start
    sm._state = start  # noqa: SLF001
    sm.transition(ok)  # must not raise

    sm2 = StateMachine()
    sm2._state = start  # noqa: SLF001
    with pytest.raises(IllegalTransition):
        sm2.transition(bad)


# ---------------------------------------------------------------------------
# CORE-R22 — ERROR reason stored as last_error
# ---------------------------------------------------------------------------


def test_transition_to_error_records_reason():
    """@req CORE-R22: transitioning to ERROR with a reason stores last_error."""
    sm = StateMachine()
    sm._state = RuntimeState.IDLE  # noqa: SLF001
    sm.transition(RuntimeState.WAKE_HIT)
    sm.transition(RuntimeState.ERROR, reason="test failure")
    assert sm.snapshot().last_error == "test failure"


def test_transition_to_error_no_reason_no_overwrite():
    """@req CORE-R22: transitioning to ERROR without reason leaves last_error unchanged."""
    sm = StateMachine()
    sm._state = RuntimeState.IDLE  # noqa: SLF001
    sm.transition(RuntimeState.WAKE_HIT)
    sm.transition(RuntimeState.ERROR, reason="first")
    sm.transition(RuntimeState.IDLE)
    sm._state = RuntimeState.WAKE_HIT  # noqa: SLF001
    sm.transition(RuntimeState.ERROR)  # no reason
    assert sm.snapshot().last_error == "first"


# ---------------------------------------------------------------------------
# CORE-R23 — can_accept_wake
# ---------------------------------------------------------------------------


def test_can_accept_wake_true_when_idle_unmuted():
    """@req CORE-R23: can_accept_wake returns True in IDLE and unmuted."""
    sm = StateMachine()
    sm.transition(RuntimeState.IDLE)
    assert sm.can_accept_wake() is True


def test_can_accept_wake_false_when_muted():
    """@req CORE-R23: can_accept_wake returns False when muted."""
    sm = StateMachine()
    sm.transition(RuntimeState.IDLE)
    sm.set_muted(True)
    assert sm.can_accept_wake() is False


def test_can_accept_wake_false_when_not_idle():
    """@req CORE-R23: can_accept_wake returns False when not IDLE."""
    sm = StateMachine()
    sm.transition(RuntimeState.IDLE)
    sm.transition(RuntimeState.WAKE_HIT)
    assert sm.can_accept_wake() is False


# ---------------------------------------------------------------------------
# CORE-R24 — set_muted does not change state
# ---------------------------------------------------------------------------


def test_set_muted_does_not_change_state():
    """@req CORE-R24: set_muted only toggles flag; state stays the same."""
    sm = StateMachine()
    sm.transition(RuntimeState.IDLE)
    sm.set_muted(True)
    assert sm.state == RuntimeState.IDLE
    sm.set_muted(False)
    assert sm.state == RuntimeState.IDLE


# ---------------------------------------------------------------------------
# CORE-R25 — snapshot shape and uptime
# ---------------------------------------------------------------------------


def test_snapshot_as_json_keys():
    """@req CORE-R25: snapshot().as_json() contains required keys."""
    sm = StateMachine()
    j = sm.snapshot().as_json()
    for key in ("state", "configured", "muted", "uptime_seconds", "volume", "volume_profile"):
        assert key in j, key


def test_snapshot_uptime_non_negative():
    """@req CORE-R25: uptime_seconds is a non-negative integer."""
    sm = StateMachine()
    uptime = sm.snapshot().uptime_seconds
    assert isinstance(uptime, int)
    assert uptime >= 0


# ---------------------------------------------------------------------------
# CORE-R26 — add_listener; exception in listener does not break machine
# ---------------------------------------------------------------------------


def test_listener_called_on_transition():
    """@req CORE-R26: registered listener is called after every transition."""
    sm = StateMachine()
    calls: list[RuntimeState] = []
    sm.add_listener(lambda snap: calls.append(snap.state))
    sm.transition(RuntimeState.IDLE)
    assert RuntimeState.IDLE in calls


def test_listener_exception_does_not_break_machine():
    """@req CORE-R26: a failing listener must not abort the state machine."""
    sm = StateMachine()
    sm.add_listener(lambda _: (_ for _ in ()).throw(RuntimeError("boom")))
    sm.transition(RuntimeState.IDLE)  # must not raise
    assert sm.state == RuntimeState.IDLE


# ---------------------------------------------------------------------------
# CORE-R27 — set_volume clamps
# ---------------------------------------------------------------------------


def test_set_volume_clamps_below_zero():
    """@req CORE-R27: set_volume(-1) clamps to 0."""
    sm = StateMachine()
    sm.set_volume(-1)
    assert sm.snapshot().volume == 0


def test_set_volume_clamps_above_100():
    """@req CORE-R27: set_volume(200) clamps to 100."""
    sm = StateMachine()
    sm.set_volume(200)
    assert sm.snapshot().volume == 100


# ---------------------------------------------------------------------------
# CORE-R30 — PROFILES contents
# ---------------------------------------------------------------------------


def test_profiles_four_names():
    """@req CORE-R30: PROFILES contains exactly silent/quiet/normal/loud."""
    assert set(PROFILES) == {"silent", "quiet", "normal", "loud"}


def test_profiles_volumes():
    """@req CORE-R30: numeric volumes are 0, 20, 50, 85."""
    assert PROFILES["silent"].volume == 0
    assert PROFILES["quiet"].volume == 20
    assert PROFILES["normal"].volume == 50
    assert PROFILES["loud"].volume == 85


def test_profiles_silent_no_interruption():
    """@req CORE-R30: silent.interruption_allowed is False."""
    assert PROFILES["silent"].interruption_allowed is False


def test_profiles_non_silent_interruption_allowed():
    """@req CORE-R30: non-silent profiles have interruption_allowed True."""
    for name in ("quiet", "normal", "loud"):
        assert PROFILES[name].interruption_allowed is True, name


def test_profiles_frozen():
    """@req CORE-R30: VolumeProfile is frozen (immutable)."""
    with pytest.raises(Exception):
        PROFILES["normal"].volume = 99  # type: ignore[misc]


# ---------------------------------------------------------------------------
# CORE-R31 — get_profile
# ---------------------------------------------------------------------------


def test_get_profile_returns_correct_profile():
    """@req CORE-R31: get_profile returns the correct VolumeProfile."""
    p = get_profile("loud")
    assert p.volume == 85


def test_get_profile_raises_for_unknown():
    """@req CORE-R31: get_profile raises KeyError for unknown names."""
    with pytest.raises(KeyError):
        get_profile("ultra_loud")


# ---------------------------------------------------------------------------
# CORE-R32 — ProfileSelector protocol + SelectionContext fields
# ---------------------------------------------------------------------------


def test_selection_context_has_required_fields():
    """@req CORE-R32: SelectionContext carries the profile-selection fields,
    including the v3 loudness inputs."""
    ctx = SelectionContext(
        default_profile="normal",
        user_selected_profile="loud",
        measured_loudness=1234.0,
        quiet_max=500.0,
        normal_max=2000.0,
        last_scene_summary="quiet evening",
        room_id="lr",
    )
    assert ctx.default_profile == "normal"
    assert ctx.user_selected_profile == "loud"
    assert ctx.measured_loudness == 1234.0
    assert ctx.quiet_max == 500.0 and ctx.normal_max == 2000.0
    assert ctx.last_scene_summary == "quiet evening"
    assert ctx.room_id == "lr"


# ---------------------------------------------------------------------------
# CORE-R33 — ManualProfileSelector
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_manual_selector_returns_runtime_choice_then_default():
    """@req CORE-R33: ManualProfileSelector returns the operator's runtime
    choice, falling back to ctx.default_profile when none is selected."""
    sel = ManualProfileSelector()
    picked = await sel.select(
        SelectionContext(default_profile="quiet", user_selected_profile="loud")
    )
    assert picked == "loud"
    fallback = await sel.select(SelectionContext(default_profile="quiet"))
    assert fallback == "quiet"


# ---------------------------------------------------------------------------
# CORE-R34 / CORE-R35 — loudness mapping + AutoProfileSelector
# ---------------------------------------------------------------------------


def test_profile_for_loudness_ascending_thresholds():
    """@req CORE-R34: ascending thresholds map RMS to quiet/normal/loud and
    never to silent."""
    assert profile_for_loudness(100.0, quiet_max=500.0, normal_max=2000.0) == "quiet"
    assert profile_for_loudness(1000.0, quiet_max=500.0, normal_max=2000.0) == "normal"
    assert profile_for_loudness(5000.0, quiet_max=500.0, normal_max=2000.0) == "loud"


@pytest.mark.asyncio
async def test_auto_selector_uses_loudness_else_falls_back():
    """@req CORE-R35: AutoProfileSelector maps measured loudness, falling back
    to the runtime/default profile when no sample exists yet."""
    sel = AutoProfileSelector()
    chosen = await sel.select(
        SelectionContext(default_profile="normal", measured_loudness=100.0,
                         quiet_max=500.0, normal_max=2000.0)
    )
    assert chosen == "quiet"
    fallback = await sel.select(
        SelectionContext(default_profile="normal", user_selected_profile="loud")
    )
    assert fallback == "loud"


# ---------------------------------------------------------------------------
# CORE-R40 — events dataclasses
# ---------------------------------------------------------------------------


def test_wake_event_fields():
    """@req CORE-R40: WakeEvent has satellite_id, phrase_id, confidence, timestamp."""
    ev = WakeEvent(satellite_id="s1", phrase_id="ok_nabu", confidence=0.9)
    assert ev.satellite_id == "s1"
    assert ev.phrase_id == "ok_nabu"
    assert ev.confidence == 0.9


def test_capture_clip_fields():
    """@req CORE-R40: CaptureClip has expected fields."""
    now = datetime.now(timezone.utc)
    clip = CaptureClip(
        satellite_id="s1", pcm16=b"\x00\x01", sample_rate_hz=16000,
        duration_ms=100, captured_at=now, room_id="living_room"
    )
    assert clip.sample_rate_hz == 16000
    assert clip.room_id == "living_room"


def test_playback_event_fields():
    """@req CORE-R40: PlaybackEvent has phase and detail fields."""
    ev = PlaybackEvent(phase="start", detail="ok")
    assert ev.phase == "start"
    assert ev.detail == "ok"


def test_satellite_connection_fields():
    """@req CORE-R40: SatelliteConnection has satellite_id and connected fields."""
    ev = SatelliteConnection(satellite_id="s1", connected=True)
    assert ev.satellite_id == "s1"
    assert ev.connected is True


# ---------------------------------------------------------------------------
# CORE-R41 — UTC timestamp defaults
# ---------------------------------------------------------------------------


def test_wake_event_timestamp_defaults_utc():
    """@req CORE-R41: WakeEvent.timestamp defaults to UTC now."""
    before = datetime.now(timezone.utc)
    ev = WakeEvent(satellite_id="s", phrase_id="p", confidence=0.5)
    after = datetime.now(timezone.utc)
    assert before <= ev.timestamp <= after
    assert ev.timestamp.tzinfo is not None


def test_playback_event_timestamp_defaults_utc():
    """@req CORE-R41: PlaybackEvent.timestamp defaults to UTC now."""
    before = datetime.now(timezone.utc)
    ev = PlaybackEvent(phase="end")
    after = datetime.now(timezone.utc)
    assert before <= ev.timestamp <= after


def test_satellite_connection_timestamp_defaults_utc():
    """@req CORE-R41: SatelliteConnection.timestamp defaults to UTC now."""
    before = datetime.now(timezone.utc)
    ev = SatelliteConnection(satellite_id="s", connected=False)
    after = datetime.now(timezone.utc)
    assert before <= ev.timestamp <= after


# ---------------------------------------------------------------------------
# CORE-R90 / CORE-R91 — pcm16_to_wav
# ---------------------------------------------------------------------------


def test_pcm16_to_wav_riff_header():
    """@req CORE-R90: output starts with RIFF/WAVE markers."""
    wav = pcm16_to_wav(b"\x00" * 100)
    assert wav[:4] == b"RIFF"
    assert wav[8:12] == b"WAVE"


def test_pcm16_to_wav_header_fields():
    """@req CORE-R90: byte_rate and block_align are correct for defaults."""
    pcm = b"\x00" * 3200  # 100 ms of 16 kHz mono PCM16
    wav = pcm16_to_wav(pcm, sample_rate_hz=16000, channels=1)
    # fmt chunk starts at offset 12; subchunk size at 16, format at 20...
    # byte_rate = 16000*1*2 = 32000 at offset 28
    byte_rate = struct.unpack_from("<I", wav, 28)[0]
    assert byte_rate == 32000
    # block_align = 1*2 = 2 at offset 32
    block_align = struct.unpack_from("<H", wav, 32)[0]
    assert block_align == 2


def test_pcm16_to_wav_data_size_matches_input():
    """@req CORE-R90: WAV data chunk size equals len(input pcm)."""
    pcm = b"\x01\x02" * 50
    wav = pcm16_to_wav(pcm)
    # data chunk size is at offset 40 (4-byte little-endian)
    data_size = struct.unpack_from("<I", wav, 40)[0]
    assert data_size == len(pcm)


def test_pcm16_to_wav_is_pure_no_io(tmp_path):
    """@req CORE-R91: pcm16_to_wav performs no file I/O."""
    before = list(tmp_path.iterdir())
    pcm16_to_wav(b"\x00\x00")
    after = list(tmp_path.iterdir())
    assert before == after


def test_pcm16_to_wav_stereo_params():
    """@req CORE-R90: channels=2 doubles byte_rate and block_align."""
    wav = pcm16_to_wav(b"\x00" * 40, sample_rate_hz=44100, channels=2)
    byte_rate = struct.unpack_from("<I", wav, 28)[0]
    assert byte_rate == 44100 * 2 * 2
    block_align = struct.unpack_from("<H", wav, 32)[0]
    assert block_align == 4
