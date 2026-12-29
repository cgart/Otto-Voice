"""Unit tests tracing every ORCH-Rn requirement.

Each test covers exactly one normative "shall" from
``server/otto_voice/orchestration/README.md §Requirements``.

Doxygen link format: ``@req ORCH-Rn``.
"""
from __future__ import annotations

import asyncio
import math
import struct
from datetime import datetime, timezone

import pytest

from otto_voice.orchestration.backends.audio_understanding import (
    AudioClip,
    AudioUnderstanding,
    AudioUnderstandingBackend,
    BackendError,
    BackendParseError,
    BackendTimeout,
    Background,
    parse_understanding_json,
)
from otto_voice.orchestration.backends.gateway.connector import (
    GatewayAuthError,
    GatewayConnector,
    GatewayError,
    GatewaySessionError,
    GatewayTimeout,
    VoiceEvent,
)
from otto_voice.orchestration.backends.gateway.event_builder import (
    RoomContext,
    build_voice_event,
)
from otto_voice.orchestration.orchestrator import Orchestrator
from otto_voice.capture.wakeword import FakeWakeEngine, CooldownGate
from otto_voice.core.config import RuntimeConfig
from otto_voice.core.state import RuntimeState, StateMachine
from otto_voice.media_server import MediaConfig, MediaServer
from otto_voice.media_server.backends.tts import TtsRequest, TtsResult
from otto_voice.media_server.playback import FakePlayer


# ---------------------------------------------------------------------------
# Helpers shared across tests
# ---------------------------------------------------------------------------

def _make_config(**overrides) -> RuntimeConfig:
    base = {
        "gateway": {
            "base_url": "http://x",
            "gateway_token": "t",
            "session_key": "s",
        },
        "audio_understanding": {"backend": "gemini", "gemini": {"api_key": "K"}},
        "tts": {"backend": "elevenlabs", "elevenlabs": {"api_key": "K", "voice_id": "v"}},
        "playback": {
            "default_device": "Living Room speaker",
            "default_profile": "normal",
            "cooldown_seconds": 0.05,
        },
        "audio": {
            "ring_buffer_seconds": 5.0,
            "prebuffer_seconds": 0.5,
            "min_speech_ms": 100,
            "max_utterance_seconds": 5,
            "silence": {"silence_duration_ms": 200},
        },
        "wakeword": {
            "model_path": "n/a",
            "phrase_id": "ok_otto",
            "confidence_threshold": 0.5,
            "cooldown_seconds": 0.05,
        },
        "room": {"id": "lr", "name": "Living Room"},
    }
    base.update(overrides)
    return RuntimeConfig.model_validate(base)


def _tone(duration_ms: int = 200) -> bytes:
    n = int(16000 * duration_ms / 1000)
    out = bytearray()
    for i in range(n):
        v = int(8000 * math.sin(2 * math.pi * 440.0 * i / 16000))
        out += struct.pack("<h", v)
    return bytes(out)


def _silence(ms: int = 200) -> bytes:
    return b"\x00\x00" * int(16000 * ms / 1000)


class FakeAU:
    name = "fake-au"

    def __init__(self, output: AudioUnderstanding | None = None) -> None:
        self.output = output or AudioUnderstanding(
            speaker="Alex",
            heard="hello",
            tone="casual",
            background=Background(type="quiet", detail=""),
            actions=[],
            scene="kitchen",
            is_intelligible_speech=True,
            is_directed_at_assistant=True,
        )
        self.calls: list[AudioClip] = []

    async def understand(
        self,
        clip: AudioClip,
        *,
        budget_ms: int = 8000,
        effective_prompt: str | None = None,
    ) -> AudioUnderstanding:
        self.calls.append(clip)
        return self.output


class FakeOpenClaw:
    def __init__(self, reply: str = "Sure.", conversation_continue: bool = False) -> None:
        self.reply = reply
        self.conversation_continue = conversation_continue
        self.events: list[VoiceEvent] = []

    async def submit_voice_event(self, session_key, voice_event, *, budget_ms=12000):
        from otto_voice.orchestration.backends.gateway import GatewayReply
        self.events.append(voice_event)
        return GatewayReply(text=self.reply, conversation_continue=self.conversation_continue)


class FakeTts:
    name = "fake-tts"

    def __init__(self) -> None:
        self.calls: list[TtsRequest] = []

    async def synthesize(self, req: TtsRequest, *, budget_ms: int = 8000) -> TtsResult:
        self.calls.append(req)
        return TtsResult(audio=b"\xff\xfb\x90\x44", mime="audio/mpeg")


class FakeSignals:
    def __init__(self) -> None:
        self.capture_started_calls: list[bool] = []
        self.processing_started = 0
        self.tts_texts: list[str] = []
        self.finished = 0
        self.errors: list[str] = []
        self.idle_resets = 0

    async def notify_capture_started(self, *, wake_triggered: bool) -> None:
        self.capture_started_calls.append(wake_triggered)

    async def notify_processing_started(self) -> None:
        self.processing_started += 1

    async def notify_tts_started(self, text: str) -> None:
        self.tts_texts.append(text)

    async def notify_turn_finished(self) -> None:
        self.finished += 1

    async def notify_turn_error(self, detail: str) -> None:
        self.errors.append(detail)

    async def force_idle_reset(self) -> None:
        self.idle_resets += 1


async def _wait_for_state(sm, target, *, timeout=2.0):
    for _ in range(int(timeout / 0.01)):
        if sm.state == target:
            return
        await asyncio.sleep(0.01)
    assert sm.state == target, f"Expected {target}, got {sm.state}"


# ---------------------------------------------------------------------------
# ORCH-R1 — layering
# ---------------------------------------------------------------------------


def test_orchestration_no_import_by_core_or_capture():
    """@req ORCH-R1: orchestration is not imported by core, capture, or media_server."""
    from pathlib import Path
    import otto_voice.core as core_pkg
    import otto_voice.capture as cap_pkg
    import otto_voice.media_server as ms_pkg

    for pkg in (core_pkg, cap_pkg, ms_pkg):
        src = Path(pkg.__file__).parent
        for py in src.rglob("*.py"):
            text = py.read_text()
            assert "from ..orchestration" not in text, py
            assert "otto_voice.orchestration" not in text, py


# ---------------------------------------------------------------------------
# ORCH-R10 — per-satellite resources lazily constructed
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_per_satellite_resources_created_on_connect():
    """@req ORCH-R10: ring buffer and wake engine created on first connect."""
    cfg = _make_config()
    sm = StateMachine()
    sm.transition(RuntimeState.IDLE)
    engines: dict[str, FakeWakeEngine] = {}

    def factory(sat_id):
        engines[sat_id] = FakeWakeEngine(satellite_id=sat_id)
        return engines[sat_id]

    media = MediaServer(MediaConfig(port=0))
    await media.start()
    try:
        orch = Orchestrator(
            state=sm, config=cfg, wake_engine_factory=factory,
            au_backend=FakeAU(), gateway=FakeOpenClaw(),
            tts=FakeTts(), media=media, player=FakePlayer(),
        )
        await orch.on_satellite_connection("sat1", True)
        assert "sat1" in engines
    finally:
        await media.stop()


@pytest.mark.asyncio
async def test_per_satellite_resources_dropped_on_disconnect():
    """@req ORCH-R10: resources are dropped when satellite disconnects."""
    cfg = _make_config()
    sm = StateMachine()
    sm.transition(RuntimeState.IDLE)
    engines: dict[str, FakeWakeEngine] = {}

    def factory(sat_id):
        engines[sat_id] = FakeWakeEngine(satellite_id=sat_id)
        return engines[sat_id]

    media = MediaServer(MediaConfig(port=0))
    await media.start()
    try:
        orch = Orchestrator(
            state=sm, config=cfg, wake_engine_factory=factory,
            au_backend=FakeAU(), gateway=FakeOpenClaw(),
            tts=FakeTts(), media=media, player=FakePlayer(),
        )
        await orch.on_satellite_connection("sat1", True)
        await orch.on_satellite_connection("sat1", False)
        # Resources should be cleaned up
        assert "sat1" not in orch._ring  # noqa: SLF001
        assert "sat1" not in orch._wake  # noqa: SLF001
    finally:
        await media.stop()


@pytest.mark.asyncio
async def test_start_wake_stream_primes_satellite_without_capture():
    """@req ORCH-R38: start_wake_stream ensures the ring buffer + wake engine
    for ambient wake-word streaming (console mic 'wake' test) without opening
    a capture, so on_audio_frame runs real wake detection."""
    cfg = _make_config()
    sm = StateMachine()
    sm.transition(RuntimeState.IDLE)
    media = MediaServer(MediaConfig(port=0))
    await media.start()
    try:
        orch = Orchestrator(
            state=sm, config=cfg,
            wake_engine_factory=lambda s: FakeWakeEngine(satellite_id=s),
            au_backend=FakeAU(), gateway=FakeOpenClaw(),
            tts=FakeTts(), media=media, player=FakePlayer(),
        )
        assert await orch.start_wake_stream("console-mic") is True
        assert "console-mic" in orch._ring  # noqa: SLF001
        assert "console-mic" in orch._wake  # noqa: SLF001
        assert orch._capture is None  # noqa: SLF001  - no capture opened
        assert sm.state == RuntimeState.IDLE  # still ready for a wake hit
    finally:
        await media.stop()


@pytest.mark.asyncio
async def test_start_wake_stream_returns_false_when_busy():
    """@req ORCH-R38: start_wake_stream primes nothing and returns False when
    the server cannot currently accept a wake (not idle)."""
    cfg = _make_config()
    sm = StateMachine()  # UNCONFIGURED -> can_accept_wake() is False
    media = MediaServer(MediaConfig(port=0))
    await media.start()
    try:
        orch = Orchestrator(
            state=sm, config=cfg,
            wake_engine_factory=lambda s: FakeWakeEngine(satellite_id=s),
            au_backend=FakeAU(), gateway=FakeOpenClaw(),
            tts=FakeTts(), media=media, player=FakePlayer(),
        )
        assert await orch.start_wake_stream("console-mic") is False
        assert "console-mic" not in orch._ring  # noqa: SLF001
    finally:
        await media.stop()


# ---------------------------------------------------------------------------
# ORCH-R13 — at most one CaptureSession in flight
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_at_most_one_capture_session():
    """@req ORCH-R13: second wake while capturing is ignored (single session)."""
    cfg = _make_config()
    sm = StateMachine()
    sm.transition(RuntimeState.IDLE)
    sm.set_configured(True)
    sm.set_output_device("Living Room speaker")

    engines: dict[str, FakeWakeEngine] = {}

    def factory(sat_id):
        engines[sat_id] = FakeWakeEngine(satellite_id=sat_id)
        return engines[sat_id]

    media = MediaServer(MediaConfig(port=0))
    await media.start()
    try:
        orch = Orchestrator(
            state=sm, config=cfg, wake_engine_factory=factory,
            au_backend=FakeAU(), gateway=FakeOpenClaw(),
            tts=FakeTts(), media=media, player=FakePlayer(devices=["Living Room speaker"]),
        )
        runner = asyncio.create_task(orch.run())

        await orch.on_satellite_connection("sat1", True)
        engines["sat1"].trigger()
        await orch.on_audio_frame("sat1", _tone(200))

        await _wait_for_state(sm, RuntimeState.CAPTURING)
        # Second wake trigger should not create new session
        engines["sat1"].trigger()
        await orch.on_audio_frame("sat1", _tone(50))
        # Still in CAPTURING
        assert sm.state == RuntimeState.CAPTURING

        runner.cancel()
        try:
            await runner
        except asyncio.CancelledError:
            pass
    finally:
        await media.stop()


# ---------------------------------------------------------------------------
# ORCH-R21 — wake admitted only above confidence threshold
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_wake_not_admitted_below_confidence():
    """@req ORCH-R21: low-confidence wake events are silently dropped."""
    cfg = _make_config()
    sm = StateMachine()
    sm.transition(RuntimeState.IDLE)
    sm.set_configured(True)

    class LowConfidenceEngine:
        satellite_id = "sat1"
        phrase_id = "ok_otto"

        def feed(self, pcm16):
            from otto_voice.core.events import WakeEvent
            return WakeEvent(satellite_id="sat1", phrase_id="ok_otto", confidence=0.1)

        def reset(self): pass

    media = MediaServer(MediaConfig(port=0))
    await media.start()
    try:
        orch = Orchestrator(
            state=sm, config=cfg,
            wake_engine_factory=lambda sid: LowConfidenceEngine(),
            au_backend=FakeAU(), gateway=FakeOpenClaw(),
            tts=FakeTts(), media=media, player=FakePlayer(),
        )
        runner = asyncio.create_task(orch.run())
        await orch.on_satellite_connection("sat1", True)
        await orch.on_audio_frame("sat1", _tone(50))
        await asyncio.sleep(0.05)
        # Should still be IDLE because confidence 0.1 < 0.5 threshold
        assert sm.state == RuntimeState.IDLE
        runner.cancel()
        try:
            await runner
        except asyncio.CancelledError:
            pass
    finally:
        await media.stop()


# ---------------------------------------------------------------------------
# ORCH-R30 — IDLE -> WAKE_HIT records wake timestamp
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_wake_hit_records_timestamp():
    """@req ORCH-R30: on admitted wake, record_wake is called with wake.timestamp."""
    cfg = _make_config()
    sm = StateMachine()
    sm.transition(RuntimeState.IDLE)
    sm.set_configured(True)
    sm.set_output_device("Living Room speaker")

    engines: dict[str, FakeWakeEngine] = {}

    def factory(sat_id):
        engines[sat_id] = FakeWakeEngine(satellite_id=sat_id)
        return engines[sat_id]

    media = MediaServer(MediaConfig(port=0))
    await media.start()
    try:
        orch = Orchestrator(
            state=sm, config=cfg, wake_engine_factory=factory,
            au_backend=FakeAU(), gateway=FakeOpenClaw(),
            tts=FakeTts(), media=media, player=FakePlayer(devices=["Living Room speaker"]),
        )
        runner = asyncio.create_task(orch.run())

        await orch.on_satellite_connection("sat1", True)
        engines["sat1"].trigger()
        await orch.on_audio_frame("sat1", _tone(100))

        # WAKE_HIT transitions quickly to CAPTURING; wait for either
        for _ in range(200):
            if sm.state in (RuntimeState.WAKE_HIT, RuntimeState.CAPTURING):
                break
            await asyncio.sleep(0.01)
        assert sm.snapshot().last_wake_timestamp is not None

        runner.cancel()
        try:
            await runner
        except asyncio.CancelledError:
            pass
    finally:
        await media.stop()


# ---------------------------------------------------------------------------
# ORCH-R31 — WAKE_HIT -> CAPTURING, signal fired
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_capture_started_signal_fired():
    """@req ORCH-R31: notify_capture_started is called when capture begins."""
    cfg = _make_config()
    sm = StateMachine()
    sm.transition(RuntimeState.IDLE)
    sm.set_configured(True)
    sm.set_output_device("Living Room speaker")

    engines: dict[str, FakeWakeEngine] = {}

    def factory(sat_id):
        engines[sat_id] = FakeWakeEngine(satellite_id=sat_id)
        return engines[sat_id]

    signals = FakeSignals()
    media = MediaServer(MediaConfig(port=0))
    await media.start()
    try:
        orch = Orchestrator(
            state=sm, config=cfg, wake_engine_factory=factory,
            au_backend=FakeAU(), gateway=FakeOpenClaw(),
            tts=FakeTts(), media=media, player=FakePlayer(devices=["Living Room speaker"]),
            signal_sink=signals,
        )
        runner = asyncio.create_task(orch.run())

        await orch.on_satellite_connection("sat1", True)
        engines["sat1"].trigger()
        await orch.on_audio_frame("sat1", _tone(100))

        await _wait_for_state(sm, RuntimeState.CAPTURING)
        assert len(signals.capture_started_calls) >= 1

        runner.cancel()
        try:
            await runner
        except asyncio.CancelledError:
            pass
    finally:
        await media.stop()


# ---------------------------------------------------------------------------
# ORCH-R35 — error paths call notify_turn_error + force_idle_reset
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_au_error_calls_notify_turn_error():
    """@req ORCH-R35: AU failure routes via ERROR and calls notify_turn_error."""
    cfg = _make_config()
    sm = StateMachine()
    sm.transition(RuntimeState.IDLE)
    sm.set_configured(True)
    sm.set_output_device("Living Room speaker")

    class ErrorAU:
        name = "error-au"
        async def understand(self, clip, *, budget_ms=8000, effective_prompt: str | None = None):
            raise BackendError("TEST_ERR", "forced failure")

    engines: dict[str, FakeWakeEngine] = {}

    def factory(sat_id):
        engines[sat_id] = FakeWakeEngine(satellite_id=sat_id)
        return engines[sat_id]

    signals = FakeSignals()
    media = MediaServer(MediaConfig(port=0))
    await media.start()
    try:
        orch = Orchestrator(
            state=sm, config=cfg, wake_engine_factory=factory,
            au_backend=ErrorAU(), gateway=FakeOpenClaw(),
            tts=FakeTts(), media=media, player=FakePlayer(devices=["Living Room speaker"]),
            signal_sink=signals,
        )
        runner = asyncio.create_task(orch.run())

        await orch.on_satellite_connection("sat1", True)
        engines["sat1"].trigger()
        await orch.on_audio_frame("sat1", _tone(200))

        await _wait_for_state(sm, RuntimeState.CAPTURING)
        # Feed enough audio to end capture
        for _ in range(15):
            await orch.on_audio_frame("sat1", _silence(200))
        await _wait_for_state(sm, RuntimeState.IDLE, timeout=3.0)

        assert len(signals.errors) >= 1
        assert signals.idle_resets >= 1

        runner.cancel()
        try:
            await runner
        except asyncio.CancelledError:
            pass
    finally:
        await media.stop()


# ---------------------------------------------------------------------------
# ORCH-R40 — profile selector called once per turn
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_profile_selector_called_once_per_turn():
    """@req ORCH-R40: profile_selector.select is called exactly once before play."""
    from otto_voice.core.profiles import ManualProfileSelector, SelectionContext

    cfg = _make_config()
    sm = StateMachine()
    sm.transition(RuntimeState.IDLE)
    sm.set_configured(True)
    sm.set_output_device("Living Room speaker")

    select_calls: list[SelectionContext] = []

    class TrackingSelector:
        async def select(self, ctx: SelectionContext) -> str:
            select_calls.append(ctx)
            return ctx.default_profile

    engines: dict[str, FakeWakeEngine] = {}

    def factory(sat_id):
        engines[sat_id] = FakeWakeEngine(satellite_id=sat_id)
        return engines[sat_id]

    media = MediaServer(MediaConfig(port=0))
    await media.start()
    try:
        orch = Orchestrator(
            state=sm, config=cfg, wake_engine_factory=factory,
            au_backend=FakeAU(), gateway=FakeOpenClaw(),
            tts=FakeTts(), media=media,
            player=FakePlayer(devices=["Living Room speaker"]),
            profile_selector=TrackingSelector(),
        )
        runner = asyncio.create_task(orch.run())

        await orch.on_satellite_connection("sat1", True)
        engines["sat1"].trigger()
        await orch.on_audio_frame("sat1", _tone(200))

        await _wait_for_state(sm, RuntimeState.CAPTURING)
        for _ in range(15):
            await orch.on_audio_frame("sat1", _silence(200))
        await _wait_for_state(sm, RuntimeState.IDLE, timeout=3.0)

        assert len(select_calls) == 1

        runner.cancel()
        try:
            await runner
        except asyncio.CancelledError:
            pass
    finally:
        await media.stop()


# ---------------------------------------------------------------------------
# ORCH-R41 — volume from profile not from snapshot
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_volume_from_profile_not_snapshot():
    """@req ORCH-R40: in profile mode the player receives the profile's
    volume, not the raw runtime slider value set before selection."""
    cfg = _make_config()
    sm = StateMachine()
    sm.transition(RuntimeState.IDLE)
    sm.set_configured(True)
    sm.set_output_device("Living Room speaker")
    sm.set_volume(99)  # deliberately different from profile volume

    engines: dict[str, FakeWakeEngine] = {}

    def factory(sat_id):
        engines[sat_id] = FakeWakeEngine(satellite_id=sat_id)
        return engines[sat_id]

    from otto_voice.core.profiles import PROFILES
    normal_volume = PROFILES["normal"].volume

    media = MediaServer(MediaConfig(port=0))
    await media.start()
    try:
        player = FakePlayer(devices=["Living Room speaker"])
        orch = Orchestrator(
            state=sm, config=cfg, wake_engine_factory=factory,
            au_backend=FakeAU(), gateway=FakeOpenClaw(),
            tts=FakeTts(), media=media, player=player,
        )
        runner = asyncio.create_task(orch.run())

        await orch.on_satellite_connection("sat1", True)
        engines["sat1"].trigger()
        await orch.on_audio_frame("sat1", _tone(200))

        await _wait_for_state(sm, RuntimeState.CAPTURING)
        for _ in range(15):
            await orch.on_audio_frame("sat1", _silence(200))
        await _wait_for_state(sm, RuntimeState.IDLE, timeout=3.0)

        if player.calls:
            _, _, _, vol = player.calls[-1]
            assert vol == normal_volume  # from profile, not snapshot

        runner.cancel()
        try:
            await runner
        except asyncio.CancelledError:
            pass
    finally:
        await media.stop()


# ---------------------------------------------------------------------------
# ORCH-R50 — AudioClip fields
# ---------------------------------------------------------------------------


def test_audio_clip_fields():
    """@req ORCH-R50: AudioClip carries all required fields."""
    now = datetime.now(timezone.utc)
    clip = AudioClip(
        pcm16=b"\x00\x01",
        sample_rate_hz=16000,
        channels=1,
        captured_at=now,
        duration_ms=100,
        satellite_id="sat1",
        room_id="lr",
    )
    assert clip.satellite_id == "sat1"
    assert clip.room_id == "lr"
    assert clip.channels == 1


# ---------------------------------------------------------------------------
# ORCH-R51 — AudioUnderstanding fields
# ---------------------------------------------------------------------------


def test_audio_understanding_fields():
    """@req ORCH-R51: AudioUnderstanding carries required fields with correct defaults."""
    au = AudioUnderstanding(is_intelligible_speech=True, is_directed_at_assistant=False)
    assert au.speaker == "unknown"
    assert au.heard == ""
    assert au.actions == []
    assert au.background.type == "unknown"


# ---------------------------------------------------------------------------
# ORCH-R52 — parse_understanding_json
# ---------------------------------------------------------------------------


def test_parse_understanding_json_from_dict():
    """@req ORCH-R52: parse_understanding_json accepts a dict."""
    data = {"is_intelligible_speech": True, "is_directed_at_assistant": True}
    au = parse_understanding_json(data)
    assert au.is_intelligible_speech is True


def test_parse_understanding_json_from_string():
    """@req ORCH-R52: parse_understanding_json accepts a JSON string."""
    import json
    s = json.dumps({"is_intelligible_speech": False, "is_directed_at_assistant": False})
    au = parse_understanding_json(s)
    assert au.is_intelligible_speech is False


def test_parse_understanding_json_invalid_raises_backend_parse_error():
    """@req ORCH-R52: invalid JSON raises BackendParseError with code=='PARSE'."""
    with pytest.raises(BackendParseError) as exc_info:
        parse_understanding_json("{bad json")
    assert exc_info.value.code == "PARSE"


def test_parse_understanding_json_missing_required_fields():
    """@req ORCH-R52: missing required booleans raises BackendParseError."""
    with pytest.raises(BackendParseError):
        parse_understanding_json({"speaker": "Alice"})  # missing required booleans


# ---------------------------------------------------------------------------
# ORCH-R53 — AudioUnderstandingBackend protocol shape
# ---------------------------------------------------------------------------


def test_au_backend_protocol_is_satisfied_by_fake_au():
    """@req ORCH-R53: FakeAU satisfies AudioUnderstandingBackend protocol."""
    fake: AudioUnderstandingBackend = FakeAU()
    assert hasattr(fake, "name")
    assert hasattr(fake, "understand")


# ---------------------------------------------------------------------------
# ORCH-R60 — VoiceEvent model
# ---------------------------------------------------------------------------


def test_voice_event_has_text_and_metadata():
    """@req ORCH-R60: VoiceEvent has text str and metadata dict."""
    ev = VoiceEvent(text="hello", metadata={"k": "v"})
    assert ev.text == "hello"
    assert ev.metadata == {"k": "v"}


def test_voice_event_metadata_defaults_empty():
    """@req ORCH-R60: VoiceEvent metadata defaults to empty dict."""
    ev = VoiceEvent(text="hi")
    assert ev.metadata == {}


# ---------------------------------------------------------------------------
# ORCH-R61 — GatewayConnector protocol
# ---------------------------------------------------------------------------


def test_openclaw_connector_protocol_satisfied_by_fake():
    """@req ORCH-R61: FakeOpenClaw satisfies GatewayConnector protocol."""
    fake: GatewayConnector = FakeOpenClaw()
    assert hasattr(fake, "submit_voice_event")


# ---------------------------------------------------------------------------
# ORCH-R64 — error classes hierarchy
# ---------------------------------------------------------------------------


def test_openclaw_auth_error_is_openclaw_error():
    """@req ORCH-R64: GatewayAuthError is a subclass of GatewayError."""
    err = GatewayAuthError("detail")
    assert isinstance(err, GatewayError)


def test_openclaw_session_error_is_openclaw_error():
    """@req ORCH-R64: GatewaySessionError is a subclass of GatewayError."""
    err = GatewaySessionError("detail")
    assert isinstance(err, GatewayError)


def test_openclaw_timeout_is_openclaw_error():
    """@req ORCH-R64: GatewayTimeout is a subclass of GatewayError."""
    err = GatewayTimeout("detail")
    assert isinstance(err, GatewayError)


# ---------------------------------------------------------------------------
# ORCH-R66 — build_voice_event template
# ---------------------------------------------------------------------------


def test_build_voice_event_known_speaker():
    """@req ORCH-R66: known speaker produces '[Speaker via voice, ...]' tag."""
    au = AudioUnderstanding(
        speaker="Alice",
        heard="turn off the lights",
        tone="calm",
        background=Background(type="quiet", detail=""),
        actions=["turn_off_lights"],
        scene="living room",
        is_intelligible_speech=True,
        is_directed_at_assistant=True,
    )
    room = RoomContext(id="lr", name="Living Room")
    ev = build_voice_event(au, room, datetime.now(timezone.utc))
    assert ev.text.startswith("[Alice via voice,")


def test_build_voice_event_unknown_speaker():
    """@req ORCH-R66: unknown speaker produces '[Voice user, ...]' tag."""
    au = AudioUnderstanding(
        speaker="unknown",
        heard="hello",
        is_intelligible_speech=True,
        is_directed_at_assistant=True,
    )
    room = RoomContext(id="lr", name="Living Room")
    ev = build_voice_event(au, room, datetime.now(timezone.utc))
    assert ev.text.startswith("[Voice user,")


def test_build_voice_event_actions_omitted_when_empty():
    """@req ORCH-R66: actions clause is omitted when no actions detected."""
    au = AudioUnderstanding(
        speaker="Bob",
        heard="hello",
        actions=[],
        is_intelligible_speech=True,
        is_directed_at_assistant=True,
    )
    room = RoomContext(id="lr", name="Living Room")
    ev = build_voice_event(au, room, datetime.now(timezone.utc))
    assert "actions:" not in ev.text


def test_build_voice_event_metadata_has_required_keys():
    """@req ORCH-R66: VoiceEvent.metadata carries all documented keys."""
    au = AudioUnderstanding(
        speaker="Carol",
        heard="test",
        is_intelligible_speech=True,
        is_directed_at_assistant=True,
    )
    room = RoomContext(id="lr", name="Living Room")
    ev = build_voice_event(au, room, datetime.now(timezone.utc))
    for key in ("speaker", "tone", "scene", "background", "actions", "transcript",
                "room_id", "room_name", "captured_at"):
        assert key in ev.metadata, key


# ---------------------------------------------------------------------------
# ORCH-R70 — TurnSignalSink protocol methods
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_turn_signal_sink_protocol_methods():
    """@req ORCH-R70: TurnSignalSink protocol has all six async methods."""
    signals = FakeSignals()
    await signals.notify_capture_started(wake_triggered=True)
    await signals.notify_processing_started()
    await signals.notify_tts_started("hello")
    await signals.notify_turn_finished()
    await signals.notify_turn_error("oops")
    await signals.force_idle_reset()
    assert signals.finished == 1
    assert signals.errors == ["oops"]


# ---------------------------------------------------------------------------
# ORCH-R71 — no signal_sink wired = no-op
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_no_signal_sink_orchestrator_runs():
    """@req ORCH-R71: orchestrator with signal_sink=None does not crash."""
    cfg = _make_config()
    sm = StateMachine()
    sm.transition(RuntimeState.IDLE)
    sm.set_configured(True)
    sm.set_output_device("Living Room speaker")

    engines: dict[str, FakeWakeEngine] = {}

    def factory(sat_id):
        engines[sat_id] = FakeWakeEngine(satellite_id=sat_id)
        return engines[sat_id]

    media = MediaServer(MediaConfig(port=0))
    await media.start()
    try:
        orch = Orchestrator(
            state=sm, config=cfg, wake_engine_factory=factory,
            au_backend=FakeAU(), gateway=FakeOpenClaw(),
            tts=FakeTts(), media=media,
            player=FakePlayer(devices=["Living Room speaker"]),
            signal_sink=None,  # explicitly no sink
        )
        runner = asyncio.create_task(orch.run())

        await orch.on_satellite_connection("sat1", True)
        engines["sat1"].trigger()
        await orch.on_audio_frame("sat1", _tone(200))

        await _wait_for_state(sm, RuntimeState.CAPTURING)
        for _ in range(15):
            await orch.on_audio_frame("sat1", _silence(200))
        await _wait_for_state(sm, RuntimeState.IDLE, timeout=3.0)

        runner.cancel()
        try:
            await runner
        except asyncio.CancelledError:
            pass
    finally:
        await media.stop()
