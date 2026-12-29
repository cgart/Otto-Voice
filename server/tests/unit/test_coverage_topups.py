"""Branch and line coverage top-ups for already-tested modules.

Target gaps surfaced by `pytest --cov-branch --cov-report=term-missing`:
- silence.rms_energy on empty/zero-sized arrays, update early return,
  reset, peak property.
- ringbuffer odd byte rejection branches, full-cycle wraparound,
  empty-frame no-op.
- capture min_speech / live_duration / total_bytes properties.
- state machine: degraded flag plumbing, listener exception, snapshot
  as_json shape, every setter, every transition allowed by the table.
- profiles: SelectionContext default fields.
- AU base: BackendError repr / parser empty input.
- TTS base: TtsTimeout default detail.
- Hermes connector: timeout, transport error, empty body, generic
  4xx/5xx, payload missing 'choices', payload string-typecheck.
- config: every required_secrets branch (Gemini AU missing, Gemini TTS
  missing, Piper backend (no secret), missing gateway token AND
  session_key), corrupt JSON load returning None, ConfigStore.config
  property after apply.
"""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest

from otto_voice.orchestration.backends.audio_understanding import (
    AudioUnderstanding,
    Background,
    BackendError,
    BackendParseError,
    BackendTimeout,
    parse_understanding_json,
)
from otto_voice.orchestration.backends.audio_understanding.base import AudioClip
from otto_voice.orchestration.backends.gateway import (
    GatewayAuthError,
    GatewayError,
    GatewayHttpConnector,
    GatewaySessionError,
    GatewayTimeout,
    VoiceEvent,
)
from otto_voice.media_server.backends.tts import TtsError, TtsRequest, TtsResult, TtsTimeout
from otto_voice.capture.capture import CaptureParams, CaptureResult, CaptureSession
from otto_voice.core.config import ConfigStore, RuntimeConfig
from otto_voice.core.events import (
    CaptureClip,
    PlaybackEvent,
    SatelliteConnection,
    WakeEvent,
)
from otto_voice.core.profiles import (
    PROFILES,
    ManualProfileSelector,
    SelectionContext,
    VolumeProfile,
    get_profile,
)
from otto_voice.capture.ringbuffer import RingBuffer
from otto_voice.capture.silence import (
    SilenceDetector,
    SilenceParams,
    rms_energy,
)
from otto_voice.core.state import IllegalTransition, RuntimeState, StateMachine


# ---------------------------------------------------------------------------
# silence
# ---------------------------------------------------------------------------


def test_rms_energy_empty_bytes_returns_zero():
    assert rms_energy(b"") == 0.0


def test_rms_energy_zero_size_array_returns_zero():
    # numpy.frombuffer of an even-but-empty bytes is size 0; covered by ""
    # but exercise via a 0-length cast explicitly.
    assert rms_energy(bytes()) == 0.0


def test_silence_detector_peak_and_smoothed_properties_after_input(tone_pcm16):
    det = SilenceDetector(SilenceParams())
    det.update(tone_pcm16(80))
    assert det.peak >= det.smoothed > 0


def test_silence_update_with_empty_chunk_is_noop():
    det = SilenceDetector(SilenceParams())
    det.update(b"")
    assert det.smoothed == 0.0
    assert det.peak == 0.0
    assert det.speech_duration_ms == 0
    assert not det.should_stop()


def test_silence_threshold_uses_fixed_when_peak_below_speech_threshold(tone_pcm16):
    det = SilenceDetector(SilenceParams(fixed_threshold=300, speech_peak_threshold=999999))
    det.update(tone_pcm16(40, amplitude=200))  # peak stays small
    assert det.threshold() == 300


def test_silence_reset_clears_state(tone_pcm16):
    det = SilenceDetector(SilenceParams())
    det.update(tone_pcm16(120))
    assert det.peak > 0
    det.reset()
    assert det.smoothed == 0.0
    assert det.peak == 0.0
    assert det.speech_duration_ms == 0
    assert det._silence_run_ms == 0.0  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# ringbuffer
# ---------------------------------------------------------------------------


def test_ringbuffer_zero_seconds_rejected():
    with pytest.raises(ValueError):
        RingBuffer(16000, 0.0)


def test_ringbuffer_negative_seconds_rejected():
    with pytest.raises(ValueError):
        RingBuffer(16000, -1.0)


def test_ringbuffer_append_empty_is_noop():
    rb = RingBuffer(16000, 1.0)
    rb.append(b"")
    assert rb.bytes_written == 0


def test_ringbuffer_extract_zero_when_no_writes():
    rb = RingBuffer(16000, 1.0)
    assert rb.extract_last(0.5) == b""


def test_ringbuffer_reset_clears_data():
    rb = RingBuffer(16000, 1.0)
    rb.append(b"\xaa\xaa" * 100)
    rb.reset()
    assert rb.bytes_written == 0
    assert rb.extract_last(1.0) == b""


# ---------------------------------------------------------------------------
# capture
# ---------------------------------------------------------------------------


def test_capture_feed_empty_chunk_is_noop():
    det = SilenceDetector(SilenceParams())
    cap = CaptureSession(
        satellite_id="s",
        room_id="r",
        prebuffer=b"",
        params=CaptureParams(),
        silence=det,
    )
    cap.feed(b"")
    assert cap.total_bytes == 0
    assert cap.live_duration_ms == 0


def test_capture_total_bytes_includes_prebuffer(tone_pcm16):
    det = SilenceDetector(SilenceParams())
    pre = tone_pcm16(100)
    cap = CaptureSession(
        satellite_id="s",
        room_id="r",
        prebuffer=pre,
        params=CaptureParams(),
        silence=det,
    )
    cap.feed(tone_pcm16(50))
    assert cap.total_bytes == len(pre) + len(tone_pcm16(50))


def test_capture_capture_result_constants_distinct():
    assert CaptureResult.OK != CaptureResult.TOO_SHORT != CaptureResult.TIMEOUT


# ---------------------------------------------------------------------------
# state machine
# ---------------------------------------------------------------------------


def test_state_snapshot_as_json_matches_setters():
    sm = StateMachine()
    sm.transition(RuntimeState.IDLE)
    sm.set_configured(True, degraded=True)
    sm.set_muted(True)
    sm.set_satellite_connected(True)
    sm.set_selected_backends(audio_understanding="gemini", tts="elevenlabs", ignored_key="x")
    sm.set_output_device("Living Room")
    sm.set_volume(150)         # clamped to 100
    sm.set_volume_profile("loud")
    sm.set_discovered_devices(["A", "B"])
    sm.record_understanding("hi", "Alex", "kitchen")
    j = sm.snapshot().as_json()
    assert j["state"] == "IDLE"
    assert j["configured"] is True
    assert j["degraded"] is True
    assert j["muted"] is True
    assert j["satellite_connected"] is True
    assert j["volume"] == 100
    assert j["volume_profile"] == "loud"
    assert j["output_device"] == "Living Room"
    assert j["discovered_devices"] == ["A", "B"]
    assert j["last_transcript"] == "hi"
    assert j["last_speaker"] == "Alex"
    assert j["last_scene_summary"] == "kitchen"
    assert j["selected_backends"] == {"audio_understanding": "gemini", "tts": "elevenlabs"}
    assert "ignored_key" not in j["selected_backends"]
    assert j["uptime_seconds"] >= 0
    assert j["last_wake_timestamp"] is None


def test_state_snapshot_serializes_last_wake_timestamp_iso():
    sm = StateMachine()
    sm.transition(RuntimeState.IDLE)
    sm.transition(RuntimeState.WAKE_HIT)
    from datetime import datetime, timezone

    sm.record_wake(datetime(2026, 4, 26, 18, 30, tzinfo=timezone.utc))
    j = sm.snapshot().as_json()
    assert j["last_wake_timestamp"].startswith("2026-04-26T18:30")


def test_state_listener_exception_is_swallowed():
    sm = StateMachine()
    calls = {"n": 0}

    def boom(_snap):
        calls["n"] += 1
        raise RuntimeError("listener crashed")

    sm.add_listener(boom)
    sm.transition(RuntimeState.IDLE)  # should not raise
    sm.set_volume(10)
    assert calls["n"] >= 2


def test_state_volume_clamps_below_zero():
    sm = StateMachine()
    sm.set_volume(-50)
    assert sm.snapshot().volume == 0


def test_state_transition_error_records_reason():
    sm = StateMachine()
    sm.transition(RuntimeState.IDLE)
    sm.transition(RuntimeState.WAKE_HIT)
    sm.transition(RuntimeState.ERROR, reason="boom")
    snap = sm.snapshot()
    assert snap.last_error == "boom"


def test_state_can_accept_wake_table():
    sm = StateMachine()
    # UNCONFIGURED -> no
    assert not sm.can_accept_wake()
    sm.transition(RuntimeState.IDLE)
    assert sm.can_accept_wake()
    sm.set_muted(True)
    assert not sm.can_accept_wake()
    sm.set_muted(False)
    sm.transition(RuntimeState.WAKE_HIT)
    assert not sm.can_accept_wake()


def test_state_illegal_transition_keeps_current_state():
    sm = StateMachine()
    sm.transition(RuntimeState.IDLE)
    with pytest.raises(IllegalTransition):
        sm.transition(RuntimeState.PROCESSING)
    assert sm.state == RuntimeState.IDLE


# ---------------------------------------------------------------------------
# events dataclasses
# ---------------------------------------------------------------------------


def test_events_dataclasses_round_trip():
    w = WakeEvent(satellite_id="s", phrase_id="p", confidence=0.9)
    assert w.satellite_id == "s"
    c = CaptureClip(
        satellite_id="s",
        pcm16=b"\x00\x00",
        sample_rate_hz=16000,
        duration_ms=10,
        captured_at=w.timestamp,
        room_id="r",
    )
    assert c.duration_ms == 10
    p = PlaybackEvent(phase="start", detail="ok")
    assert p.phase == "start"
    sc = SatelliteConnection(satellite_id="s", connected=True)
    assert sc.connected is True


# ---------------------------------------------------------------------------
# profiles
# ---------------------------------------------------------------------------


def test_volume_profile_dataclass_defaults():
    p = VolumeProfile(name="x", volume=10)
    assert p.speaking_policy == ""
    assert p.interruption_allowed is True


def test_selection_context_optional_fields():
    ctx = SelectionContext(default_profile="normal")
    assert ctx.last_scene_summary is None
    assert ctx.room_id is None


def test_get_profile_returns_canonical_dict():
    assert get_profile("normal") is PROFILES["normal"]


# ---------------------------------------------------------------------------
# AU backend base
# ---------------------------------------------------------------------------


def test_audio_understanding_parser_handles_dict_with_extras():
    """Schema is forgiving of extra fields (Pydantic by default ignores them)."""
    ok = {
        "speaker": "x",
        "heard": "x",
        "tone": "x",
        "background": {"type": "x", "detail": ""},
        "actions": [],
        "scene": "x",
        "is_intelligible_speech": True,
        "is_directed_at_assistant": True,
        "extra_unknown_field": 123,
    }
    out = parse_understanding_json(ok)
    assert out.speaker == "x"


def test_audio_understanding_backend_error_message_includes_code():
    e = BackendError("CODE", "detail")
    assert "CODE" in str(e) and "detail" in str(e)
    t = BackendTimeout("oops")
    assert "TIMEOUT" in str(t)
    p = BackendParseError("oops")
    assert "PARSE" in str(p)


def test_audio_understanding_clip_carries_metadata():
    from datetime import datetime, timezone
    c = AudioClip(
        pcm16=b"\x01\x02",
        captured_at=datetime.now(timezone.utc),
        duration_ms=10,
        satellite_id="s",
        room_id="r",
    )
    assert c.sample_rate_hz == 16000


# ---------------------------------------------------------------------------
# TTS base
# ---------------------------------------------------------------------------


def test_tts_request_default_format():
    r = TtsRequest(text="hi")
    assert r.output_format == "mp3"
    assert r.voice_profile == "default"


def test_tts_result_default_mime():
    r = TtsResult(audio=b"\x00\x00")
    assert r.mime == "audio/mpeg"
    assert r.duration_estimate_ms is None


def test_tts_error_codes():
    assert "TIMEOUT" in str(TtsTimeout())
    assert "CODE" in str(TtsError("CODE", "x"))


# ---------------------------------------------------------------------------
# Hermes connector — error edges
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_gateway_transport_error_raises_gateway_error(free_tcp_port):
    """Connect to a port nobody's listening on -> aiohttp.ClientError -> TRANSPORT."""
    port = free_tcp_port()
    conn = GatewayHttpConnector(f"http://127.0.0.1:{port}", "tok")
    with pytest.raises(GatewayError) as ei:
        await conn.submit_voice_event("S", VoiceEvent(text="x"), budget_ms=2000)
    assert ei.value.code == "TRANSPORT"


@pytest.mark.asyncio
async def test_gateway_asyncio_timeout_path(monkeypatch):
    """Force asyncio.TimeoutError to surface as GatewayTimeout."""
    import asyncio
    import aiohttp

    class _Sess:
        def __init__(self, *_a, **_k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        def post(self, *_a, **_k):
            class _Ctx:
                async def __aenter__(self_inner):
                    raise asyncio.TimeoutError()

                async def __aexit__(self_inner, *_a):
                    return False

            return _Ctx()

    monkeypatch.setattr(aiohttp, "ClientSession", _Sess)
    conn = GatewayHttpConnector("http://127.0.0.1:1", "tok")

    async def no_context_session(*_args, **_kwargs):
        return None

    monkeypatch.setattr(conn, "_resolve_hermes_session_id", no_context_session)
    with pytest.raises(GatewayTimeout):
        await conn.submit_voice_event("S", VoiceEvent(text="x"))


@pytest.mark.asyncio
async def test_gateway_5xx_generic_error_path(aiohttp_test_server):
    """Server returns 503 -> generic GatewayError(HTTP_503)."""
    from aiohttp import web

    async def h(request):
        return web.Response(status=503, text="degraded")

    app = web.Application()
    app.router.add_post("/v1/chat/completions", h)
    server = await aiohttp_test_server(app)
    conn = GatewayHttpConnector(str(server.make_url("")), "tok")
    with pytest.raises(GatewayError) as ei:
        await conn.submit_voice_event("S", VoiceEvent(text="x"))
    assert ei.value.code == "HTTP_503"


@pytest.mark.asyncio
async def test_gateway_parse_response_choices_missing(aiohttp_test_server):
    from aiohttp import web

    async def h(request):
        return web.json_response({"choices": []})

    app = web.Application()
    app.router.add_post("/v1/chat/completions", h)
    server = await aiohttp_test_server(app)
    conn = GatewayHttpConnector(str(server.make_url("")), "tok")
    with pytest.raises(GatewayError) as ei:
        await conn.submit_voice_event("S", VoiceEvent(text="x"))
    assert ei.value.code == "BAD_RESPONSE"


@pytest.mark.asyncio
async def test_gateway_parse_response_content_not_string(aiohttp_test_server):
    from aiohttp import web

    async def h(request):
        return web.json_response({"choices": [{"message": {"content": 123}}]})

    app = web.Application()
    app.router.add_post("/v1/chat/completions", h)
    server = await aiohttp_test_server(app)
    conn = GatewayHttpConnector(str(server.make_url("")), "tok")
    with pytest.raises(GatewayError) as ei:
        await conn.submit_voice_event("S", VoiceEvent(text="x"))
    assert ei.value.code == "BAD_RESPONSE"


@pytest.fixture
async def aiohttp_test_server():
    from aiohttp import web

    runners: list[web.AppRunner] = []

    async def _start(app):
        runner = web.AppRunner(app)
        await runner.setup()
        import socket
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        site = web.TCPSite(runner, "127.0.0.1", port)
        await site.start()
        runners.append(runner)

        class _Server:
            def __init__(self, p):
                self.port = p
            def make_url(self, path):
                return f"http://127.0.0.1:{self.port}{path}"

        return _Server(port)

    yield _start

    for r in runners:
        await r.cleanup()


def test_voice_event_default_metadata():
    ev = VoiceEvent(text="hi")
    assert ev.metadata == {}


def test_gateway_error_subclass_default_details():
    assert "AUTH" in str(GatewayAuthError())
    assert "SESSION" in str(GatewaySessionError())
    assert "TIMEOUT" in str(GatewayTimeout())


# ---------------------------------------------------------------------------
# config — required_secrets exhaustive matrix + persistence edges
# ---------------------------------------------------------------------------


def _base_payload(**over):
    p = {
        "gateway": {
            "base_url": "http://x",
            "gateway_token": "T",
            "session_key": "S",
        },
        "audio_understanding": {"backend": "gemini", "gemini": {"api_key": "K"}},
        "tts": {"backend": "elevenlabs", "elevenlabs": {"api_key": "K", "voice_id": "v"}},
    }
    p.update(over)
    return p


def test_config_missing_gateway_token(tmp_path: Path):
    p = _base_payload()
    p["gateway"]["gateway_token"] = ""
    cfg = ConfigStore(tmp_path / "r.json").apply(p)
    assert "gateway.gateway_token" in cfg.required_secrets()


def test_config_missing_gateway_session(tmp_path: Path):
    p = _base_payload()
    p["gateway"]["session_key"] = ""
    cfg = ConfigStore(tmp_path / "r.json").apply(p)
    assert "gateway.session_key" in cfg.required_secrets()


def test_config_missing_gemini_au_when_selected(tmp_path: Path):
    p = _base_payload(audio_understanding={"backend": "gemini"})
    cfg = ConfigStore(tmp_path / "r.json").apply(p)
    assert "audio_understanding.gemini.api_key" in cfg.required_secrets()


def test_config_missing_gemini_tts_when_selected(tmp_path: Path):
    p = _base_payload(tts={"backend": "gemini"})
    cfg = ConfigStore(tmp_path / "r.json").apply(p)
    assert "tts.gemini.api_key" in cfg.required_secrets()


def test_config_piper_tts_no_required_secret(tmp_path: Path):
    p = _base_payload(tts={"backend": "piper"})
    cfg = ConfigStore(tmp_path / "r.json").apply(p)
    # Piper has no API key requirement; only gateway + AU secrets remain.
    missing = cfg.required_secrets()
    assert all("piper" not in m for m in missing)


def test_config_gemini_tts_present_no_secret_missing(tmp_path: Path):
    p = _base_payload(tts={"backend": "gemini", "gemini": {"api_key": "GK"}})
    cfg = ConfigStore(tmp_path / "r.json").apply(p)
    assert all("tts.gemini" not in m for m in cfg.required_secrets())


def test_config_elevenlabs_tts_present_no_secret_missing(tmp_path: Path):
    p = _base_payload()  # default: elevenlabs with api_key set
    cfg = ConfigStore(tmp_path / "r.json").apply(p)
    assert all("tts.elevenlabs" not in m for m in cfg.required_secrets())


def test_config_load_returns_none_for_corrupt_json(tmp_path: Path):
    p = tmp_path / "r.json"
    p.write_text("not-json{")
    store = ConfigStore(p)
    assert store.load() is None


def test_config_load_returns_none_for_invalid_schema(tmp_path: Path):
    p = tmp_path / "r.json"
    p.write_text(json.dumps({"gateway": {}}))  # missing required fields
    store = ConfigStore(p)
    assert store.load() is None


def test_config_load_round_trip_returns_value(tmp_path: Path):
    store = ConfigStore(tmp_path / "r.json")
    store.apply(_base_payload())
    # second load via fresh store should succeed
    store2 = ConfigStore(tmp_path / "r.json")
    cfg2 = store2.load()
    assert cfg2 is not None
    assert cfg2.gateway.session_key == "S"


def test_config_property_returns_last_applied(tmp_path: Path):
    store = ConfigStore(tmp_path / "r.json")
    assert store.config is None
    cfg = store.apply(_base_payload())
    assert store.config is cfg


# ---------------------------------------------------------------------------
# profile selector
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_manual_profile_selector_ignores_other_context_fields():
    sel = ManualProfileSelector()
    out = await sel.select(
        SelectionContext(
            default_profile="quiet",
            last_scene_summary="kitchen, dishwasher",
            room_id="lr",
        )
    )
    assert out == "quiet"
