"""Unit tests tracing every CONV-Rn requirement.

Each test covers exactly one normative "shall" from the conversation
mode requirements section in
``server/otto_voice/orchestration/README.md`` and the related amendments
in ``server/otto_voice/core/README.md``
(CORE-R10, CORE-R13, CORE-R18, CORE-R21, CORE-R28, CORE-R84).

Doxygen link format: ``@req CONV-Rn`` or ``@req CORE-Rn``.
"""
from __future__ import annotations

import asyncio
import math
import struct
from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from otto_voice.capture.wakeword import FakeWakeEngine
from otto_voice.core.config import (
    ConversationConfig,
    RuntimeConfig,
)
from otto_voice.core.state import (
    IllegalTransition,
    RuntimeState,
    StateMachine,
)
from otto_voice.media_server import MediaConfig, MediaServer
from otto_voice.media_server.backends.tts import TtsRequest, TtsResult
from otto_voice.media_server.playback import FakePlayer
from otto_voice.orchestration.backends.audio_understanding import (
    AudioClip,
    AudioUnderstanding,
    Background,
)
from otto_voice.orchestration.backends.gateway import (
    VOICE_CONTINUE_MARKER,
    GatewayHttpConnector,
    GatewayReply,
    VoiceEvent,
)
from otto_voice.orchestration.orchestrator import Orchestrator


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _make_config(*, conversation: dict | None = None) -> RuntimeConfig:
    base = {
        "gateway": {"base_url": "http://x", "gateway_token": "t", "session_key": "s"},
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
    if conversation is not None:
        base["conversation"] = conversation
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

    def __init__(self) -> None:
        self.calls: list[AudioClip] = []

    async def understand(self, clip, *, budget_ms=8000, effective_prompt: str | None = None):
        self.calls.append(clip)
        return AudioUnderstanding(
            speaker="Alex",
            heard="hello",
            tone="casual",
            background=Background(type="quiet"),
            actions=[],
            scene="kitchen",
            is_intelligible_speech=True,
            is_directed_at_assistant=True,
        )


class ScriptedGateway:
    """Returns a sequence of replies, one per submit call."""

    def __init__(self, replies: list[GatewayReply]) -> None:
        self.replies = list(replies)
        self.events: list[VoiceEvent] = []

    async def submit_voice_event(self, session_key, voice_event, *, budget_ms=12000):
        self.events.append(voice_event)
        return self.replies.pop(0) if self.replies else GatewayReply(text="ok")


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


async def _wait_for_state(sm, target, *, timeout=3.0):
    for _ in range(int(timeout / 0.01)):
        if sm.state == target:
            return
        await asyncio.sleep(0.01)
    assert sm.state == target, f"Expected {target}, got {sm.state}"


# ---------------------------------------------------------------------------
# CORE-R10 — `conversation` is a top-level RuntimeConfig section
# ---------------------------------------------------------------------------


def test_conversation_is_top_level_section():
    """@req CORE-R10: RuntimeConfig has top-level `conversation` section."""
    fields = set(RuntimeConfig.model_fields.keys())
    assert "conversation" in fields


# ---------------------------------------------------------------------------
# CORE-R13 — defaults match spec
# ---------------------------------------------------------------------------


def test_conversation_default_enabled_true():
    """@req CORE-R13: conversation.enabled defaults to True."""
    assert ConversationConfig().enabled is True


def test_conversation_default_max_consecutive_turns_8():
    """@req CORE-R13: conversation.max_consecutive_turns defaults to 8."""
    assert ConversationConfig().max_consecutive_turns == 8


# ---------------------------------------------------------------------------
# CORE-R18 — validation bounds
# ---------------------------------------------------------------------------


def test_conversation_max_consecutive_turns_below_min_fails():
    """@req CORE-R18: max_consecutive_turns < 1 fails Pydantic validation."""
    with pytest.raises(ValidationError):
        ConversationConfig(max_consecutive_turns=0)


def test_conversation_max_consecutive_turns_above_max_fails():
    """@req CORE-R18: max_consecutive_turns > 50 fails Pydantic validation."""
    with pytest.raises(ValidationError):
        ConversationConfig(max_consecutive_turns=51)


def test_conversation_max_consecutive_turns_at_min_ok():
    """@req CORE-R18: max_consecutive_turns == 1 is accepted."""
    cfg = ConversationConfig(max_consecutive_turns=1)
    assert cfg.max_consecutive_turns == 1


def test_conversation_max_consecutive_turns_at_max_ok():
    """@req CORE-R18: max_consecutive_turns == 50 is accepted."""
    cfg = ConversationConfig(max_consecutive_turns=50)
    assert cfg.max_consecutive_turns == 50


# ---------------------------------------------------------------------------
# CORE-R21 (amended) — COOLDOWN -> CAPTURING is allowed
# ---------------------------------------------------------------------------


def test_cooldown_to_capturing_allowed():
    """@req CORE-R21: COOLDOWN -> CAPTURING is in the allowed transition set."""
    sm = StateMachine()
    sm.transition(RuntimeState.IDLE)
    sm.transition(RuntimeState.WAKE_HIT)
    sm.transition(RuntimeState.CAPTURING)
    sm.transition(RuntimeState.PROCESSING)
    sm.transition(RuntimeState.RESPONDING)
    sm.transition(RuntimeState.COOLDOWN)
    sm.transition(RuntimeState.CAPTURING)  # must not raise
    assert sm.state == RuntimeState.CAPTURING


def test_cooldown_to_idle_still_allowed():
    """@req CORE-R21: the original COOLDOWN -> IDLE edge still works."""
    sm = StateMachine()
    sm._state = RuntimeState.COOLDOWN  # noqa: SLF001
    sm.transition(RuntimeState.IDLE)  # must not raise
    assert sm.state == RuntimeState.IDLE


# ---------------------------------------------------------------------------
# CORE-R28 — conversation_depth tracking
# ---------------------------------------------------------------------------


def test_conversation_depth_initial_zero():
    """@req CORE-R28: conversation_depth starts at 0."""
    sm = StateMachine()
    assert sm.conversation_depth == 0


def test_increment_conversation_depth_increments():
    """@req CORE-R28: increment_conversation_depth() bumps the counter."""
    sm = StateMachine()
    sm.increment_conversation_depth()
    sm.increment_conversation_depth()
    assert sm.conversation_depth == 2


def test_transition_to_idle_resets_conversation_depth():
    """@req CORE-R28: any transition into IDLE resets conversation_depth to 0."""
    sm = StateMachine()
    sm.transition(RuntimeState.IDLE)
    sm.increment_conversation_depth()
    sm.increment_conversation_depth()
    # Walk back to IDLE through a normal cycle.
    sm.transition(RuntimeState.WAKE_HIT)
    sm.transition(RuntimeState.CAPTURING)
    sm.transition(RuntimeState.PROCESSING)
    sm.transition(RuntimeState.RESPONDING)
    sm.transition(RuntimeState.COOLDOWN)
    sm.transition(RuntimeState.IDLE)
    assert sm.conversation_depth == 0


def test_snapshot_includes_conversation_depth():
    """@req CORE-R28: snapshot().as_json() includes conversation_depth."""
    sm = StateMachine()
    sm.increment_conversation_depth()
    j = sm.snapshot().as_json()
    assert j["conversation_depth"] == 1


# ---------------------------------------------------------------------------
# CONV-R10..R13 — marker detection in the connector
# ---------------------------------------------------------------------------


def _make_conn(enabled: bool = True) -> GatewayHttpConnector:
    return GatewayHttpConnector("http://x", "t", conversation_enabled=enabled)


def test_marker_anywhere_triggers_continue():
    """@req CONV-R10: literal [VOICE_CONTINUE] anywhere triggers continue."""
    conn = _make_conn()
    payload = {"choices": [{"message": {"content": "hi there [VOICE_CONTINUE] friend"}}]}
    reply = conn._parse_response(payload)  # noqa: SLF001
    assert reply.conversation_continue is True


def test_marker_stripped_from_text():
    """@req CONV-R11: marker is stripped before TTS."""
    conn = _make_conn()
    payload = {"choices": [{"message": {"content": "hi there [VOICE_CONTINUE]"}}]}
    reply = conn._parse_response(payload)  # noqa: SLF001
    assert "[VOICE_CONTINUE]" not in reply.text
    assert reply.text == "hi there"


def test_marker_only_collapses_to_no_reply():
    """@req CONV-R12: reply that is only [VOICE_CONTINUE] becomes NO_REPLY."""
    conn = _make_conn()
    payload = {"choices": [{"message": {"content": "[VOICE_CONTINUE]"}}]}
    reply = conn._parse_response(payload)  # noqa: SLF001
    assert "NO_REPLY" in reply.text
    assert reply.conversation_continue is False


def test_no_reply_wins_over_marker():
    """@req CONV-R13: NO_REPLY wins when both markers are present."""
    conn = _make_conn()
    payload = {"choices": [{"message": {"content": "NO_REPLY [VOICE_CONTINUE]"}}]}
    reply = conn._parse_response(payload)  # noqa: SLF001
    assert reply.conversation_continue is False


def test_marker_case_sensitive():
    """@req CONV-R10: marker is case-sensitive (lowercase form does NOT trigger)."""
    conn = _make_conn()
    payload = {"choices": [{"message": {"content": "hi [voice_continue]"}}]}
    reply = conn._parse_response(payload)  # noqa: SLF001
    assert reply.conversation_continue is False


# ---------------------------------------------------------------------------
# CONV-R20 — new state-machine transition
# ---------------------------------------------------------------------------


def test_cooldown_to_capturing_transition_exists():
    """@req CONV-R20: new direct transition COOLDOWN -> CAPTURING."""
    sm = StateMachine()
    sm._state = RuntimeState.COOLDOWN  # noqa: SLF001
    sm.transition(RuntimeState.CAPTURING)  # must not raise
    assert sm.state == RuntimeState.CAPTURING


# ---------------------------------------------------------------------------
# CONV-R21 — suppression while muted
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_continue_suppressed_when_muted():
    """@req CONV-R21: follow-up suppressed when state is muted."""
    cfg = _make_config()
    sm = StateMachine()
    sm.transition(RuntimeState.IDLE)
    sm.set_configured(True)
    sm.set_satellite_connected(True)
    sm.set_output_device("Living Room speaker")
    sm.set_muted(True)  # block continuation

    media = MediaServer(MediaConfig(port=0))
    await media.start()
    try:
        gateway = ScriptedGateway([GatewayReply(text="hi", conversation_continue=True)])
        engines: dict[str, FakeWakeEngine] = {}
        def factory(sat_id):
            engines[sat_id] = FakeWakeEngine(satellite_id=sat_id)
            return engines[sat_id]
        orch = Orchestrator(
            state=sm, config=cfg, wake_engine_factory=factory,
            au_backend=FakeAU(), gateway=gateway, tts=FakeTts(),
            media=media, player=FakePlayer(devices=["Living Room speaker"]),
        )
        # Drive directly to RESPONDING via _respond.
        await orch._after_cooldown(  # noqa: SLF001
            satellite_id="sat1", conversation_continue=True
        )
        # Mute path → IDLE (chain refused).
        # set_muted is held; the orchestrator reads via snapshot().muted.
        # We only assert state machine ended in IDLE.
        assert sm.state == RuntimeState.IDLE
    finally:
        await media.stop()


# ---------------------------------------------------------------------------
# CONV-R22 — increment_conversation_depth called on follow-up
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_followup_increments_conversation_depth():
    """@req CONV-R22: orchestrator increments conversation_depth on follow-up."""
    cfg = _make_config()
    sm = StateMachine()
    sm.transition(RuntimeState.IDLE)
    sm.set_configured(True)
    sm.set_satellite_connected(True)
    sm.set_output_device("Living Room speaker")
    sm._state = RuntimeState.COOLDOWN  # noqa: SLF001 — drive into COOLDOWN

    media = MediaServer(MediaConfig(port=0))
    await media.start()
    try:
        orch = Orchestrator(
            state=sm, config=cfg,
            wake_engine_factory=lambda sid: FakeWakeEngine(satellite_id=sid),
            au_backend=FakeAU(), gateway=ScriptedGateway([]),
            tts=FakeTts(), media=media,
            player=FakePlayer(devices=["Living Room speaker"]),
        )
        await orch._after_cooldown(  # noqa: SLF001
            satellite_id="sat1", conversation_continue=True
        )
        assert sm.conversation_depth == 1
        assert sm.state == RuntimeState.CAPTURING
    finally:
        await media.stop()


# ---------------------------------------------------------------------------
# CONV-R30 — full follow-up flow including signal sink + broadcaster
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_after_cooldown_continue_calls_notify_capture_started_with_wake_triggered_true():
    """@req CONV-R30 / CONV-R60: follow-up uses wake_triggered=True."""
    cfg = _make_config()
    sm = StateMachine()
    sm.transition(RuntimeState.IDLE)
    sm.set_configured(True)
    sm.set_satellite_connected(True)
    sm.set_output_device("Living Room speaker")
    sm._state = RuntimeState.COOLDOWN  # noqa: SLF001
    signals = FakeSignals()
    media = MediaServer(MediaConfig(port=0))
    await media.start()
    try:
        orch = Orchestrator(
            state=sm, config=cfg,
            wake_engine_factory=lambda sid: FakeWakeEngine(satellite_id=sid),
            au_backend=FakeAU(), gateway=ScriptedGateway([]),
            tts=FakeTts(), media=media,
            player=FakePlayer(devices=["Living Room speaker"]),
            signal_sink=signals,
        )
        await orch._after_cooldown(  # noqa: SLF001
            satellite_id="sat1", conversation_continue=True
        )
        assert signals.capture_started_calls == [True]
    finally:
        await media.stop()


@pytest.mark.asyncio
async def test_after_cooldown_no_continue_takes_idle_path():
    """@req CONV-R30 (else branch): no continue → IDLE + force_idle_reset."""
    cfg = _make_config()
    sm = StateMachine()
    sm.transition(RuntimeState.IDLE)
    sm.set_configured(True)
    sm.set_satellite_connected(True)
    sm.set_output_device("Living Room speaker")
    sm._state = RuntimeState.COOLDOWN  # noqa: SLF001
    signals = FakeSignals()
    media = MediaServer(MediaConfig(port=0))
    await media.start()
    try:
        orch = Orchestrator(
            state=sm, config=cfg,
            wake_engine_factory=lambda sid: FakeWakeEngine(satellite_id=sid),
            au_backend=FakeAU(), gateway=ScriptedGateway([]),
            tts=FakeTts(), media=media,
            player=FakePlayer(devices=["Living Room speaker"]),
            signal_sink=signals,
        )
        await orch._after_cooldown(  # noqa: SLF001
            satellite_id="sat1", conversation_continue=False
        )
        assert sm.state == RuntimeState.IDLE
        assert signals.idle_resets == 1
    finally:
        await media.stop()


# ---------------------------------------------------------------------------
# CONV-R31 — chain limit enforcement
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_chain_limit_breaks_follow_up():
    """@req CONV-R31: depth == max prevents another follow-up."""
    cfg = _make_config(conversation={"enabled": True, "max_consecutive_turns": 2})
    sm = StateMachine()
    sm.transition(RuntimeState.IDLE)
    sm.set_configured(True)
    sm.set_satellite_connected(True)
    sm.set_output_device("Living Room speaker")
    sm.increment_conversation_depth()
    sm.increment_conversation_depth()  # depth=2, hits max
    sm._state = RuntimeState.COOLDOWN  # noqa: SLF001
    media = MediaServer(MediaConfig(port=0))
    await media.start()
    try:
        orch = Orchestrator(
            state=sm, config=cfg,
            wake_engine_factory=lambda sid: FakeWakeEngine(satellite_id=sid),
            au_backend=FakeAU(), gateway=ScriptedGateway([]),
            tts=FakeTts(), media=media,
            player=FakePlayer(devices=["Living Room speaker"]),
        )
        await orch._after_cooldown(  # noqa: SLF001
            satellite_id="sat1", conversation_continue=True
        )
        # Chain limit exceeded → IDLE, conversation_depth reset to 0.
        assert sm.state == RuntimeState.IDLE
        assert sm.conversation_depth == 0
    finally:
        await media.stop()


# ---------------------------------------------------------------------------
# CONV-R33 — follow-up TOO_SHORT soft-ends with notify_turn_finished
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_followup_too_short_calls_finished_not_error():
    """@req CONV-R33: follow-up TOO_SHORT calls notify_turn_finished, not _error."""
    from otto_voice.capture.capture import CaptureSession, CaptureParams
    from otto_voice.capture.silence import SilenceDetector, SilenceParams

    cfg = _make_config()
    sm = StateMachine()
    sm.transition(RuntimeState.IDLE)
    sm.set_configured(True)
    sm._state = RuntimeState.CAPTURING  # noqa: SLF001
    signals = FakeSignals()
    media = MediaServer(MediaConfig(port=0))
    await media.start()
    try:
        orch = Orchestrator(
            state=sm, config=cfg,
            wake_engine_factory=lambda sid: FakeWakeEngine(satellite_id=sid),
            au_backend=FakeAU(), gateway=ScriptedGateway([]),
            tts=FakeTts(), media=media,
            player=FakePlayer(devices=["Living Room speaker"]),
            signal_sink=signals,
        )
        # Inject an empty capture as a "follow-up" session.
        det = SilenceDetector(SilenceParams())
        orch._capture = CaptureSession(  # noqa: SLF001
            satellite_id="sat1", room_id="lr", prebuffer=b"",
            params=CaptureParams(min_speech_ms=10000),  # unreachable
            silence=det,
        )
        orch._capture_satellite = "sat1"  # noqa: SLF001
        orch._capture_is_conversation_followup = True  # noqa: SLF001

        session, was_followup, force = orch._detach_capture()  # noqa: SLF001
        await orch._finalize_capture(session, was_followup, force)  # noqa: SLF001

        assert signals.finished == 1  # notify_turn_finished was called
        assert signals.errors == []   # NOT notify_turn_error
        assert sm.state == RuntimeState.IDLE
        assert sm.snapshot().last_error == "conversation_too_short"
    finally:
        await media.stop()


# ---------------------------------------------------------------------------
# CONV-R40 — connector returns GatewayReply
# ---------------------------------------------------------------------------


def test_connector_returns_hermes_reply():
    """@req CONV-R40: _parse_response returns GatewayReply, not str."""
    conn = _make_conn()
    payload = {"choices": [{"message": {"content": "hi"}}]}
    result = conn._parse_response(payload)  # noqa: SLF001
    assert isinstance(result, GatewayReply)
    assert result.text == "hi"
    assert result.conversation_continue is False


# ---------------------------------------------------------------------------
# CONV-R42 — outbound envelope includes the [VOICE_CONTINUE] instruction
# ---------------------------------------------------------------------------


def test_envelope_documents_voice_continue_marker():
    """@req CONV-R42 / ORCH-R6A: shared instruction block mentions [VOICE_CONTINUE]."""
    from otto_voice.orchestration.backends.gateway import voice_intercom_instruction
    instruction = voice_intercom_instruction()
    assert VOICE_CONTINUE_MARKER in instruction


# ---------------------------------------------------------------------------
# CONV-R51 — conversation_enabled=False forces conversation_continue=False
# ---------------------------------------------------------------------------


def test_disabled_strips_marker_and_forces_no_continue():
    """@req CONV-R51: enabled=False still strips the marker but forces continue=False."""
    conn = _make_conn(enabled=False)
    payload = {"choices": [{"message": {"content": "hi [VOICE_CONTINUE] there"}}]}
    reply = conn._parse_response(payload)  # noqa: SLF001
    assert "[VOICE_CONTINUE]" not in reply.text
    assert reply.conversation_continue is False


# ---------------------------------------------------------------------------
# CORE-R84 — broadcast_conversation method on ControlApi
# ---------------------------------------------------------------------------


def test_control_api_has_broadcast_conversation():
    """@req CORE-R84: ControlApi exposes broadcast_conversation(phase, depth)."""
    from otto_voice.core.api import ControlApi
    assert hasattr(ControlApi, "broadcast_conversation")
    assert callable(getattr(ControlApi, "broadcast_conversation"))


def test_broadcast_conversation_no_loop_swallowed(tmp_path):
    """@req CORE-R84: broadcast_conversation outside a running loop is a no-op."""
    from otto_voice.core.api import ControlApi
    from otto_voice.core.config import ConfigStore
    api = ControlApi(
        host="127.0.0.1", port=1, state=StateMachine(),
        config_store=ConfigStore(tmp_path / "x.json"),
        on_bootstrap=lambda _c: asyncio.sleep(0),
        on_restart=lambda: asyncio.sleep(0),
        on_test_announcement=lambda _t: asyncio.sleep(0),
    )
    # No loop running — must not raise.
    api.broadcast_conversation("end", 0)


def test_broadcast_conversation_get_event_loop_raises(monkeypatch, tmp_path):
    """@req CORE-R84: broadcast_conversation swallows asyncio.get_event_loop RuntimeError."""
    from otto_voice.core.api import ControlApi
    from otto_voice.core.config import ConfigStore
    api = ControlApi(
        host="127.0.0.1", port=1, state=StateMachine(),
        config_store=ConfigStore(tmp_path / "x.json"),
        on_bootstrap=lambda _c: asyncio.sleep(0),
        on_restart=lambda: asyncio.sleep(0),
        on_test_announcement=lambda _t: asyncio.sleep(0),
    )

    def _boom():
        raise RuntimeError("no loop")

    monkeypatch.setattr("otto_voice.core.api.asyncio.get_event_loop", _boom)
    api.broadcast_conversation("continue", 1)


@pytest.mark.asyncio
async def test_broadcast_conversation_sends_event_over_ws(tmp_path, free_tcp_port):
    """@req CORE-R84: broadcast_conversation pushes a `conversation` WS event."""
    import aiohttp
    from otto_voice.core.api import ControlApi
    from otto_voice.core.config import ConfigStore

    state = StateMachine()
    store = ConfigStore(tmp_path / "runtime.json")
    port = free_tcp_port()
    api = ControlApi(
        host="127.0.0.1", port=port, state=state, config_store=store,
        on_bootstrap=lambda c: None, on_restart=lambda: None,
        on_test_announcement=lambda t: None,
    )
    await api.start()
    try:
        async with aiohttp.ClientSession() as sess:
            async with sess.ws_connect(f"http://127.0.0.1:{port}/events") as ws:
                # Drain the initial state event.
                await ws.receive_json()
                api.broadcast_conversation("continue", 3)
                msg = await asyncio.wait_for(ws.receive_json(), timeout=1.0)
                assert msg["type"] == "conversation"
                assert msg["payload"] == {"phase": "continue", "depth": 3}
    finally:
        await api.stop()


# ---------------------------------------------------------------------------
# CONV-R21 — satellite-disconnected suppresses follow-up
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_continue_suppressed_when_satellite_disconnected():
    """@req CONV-R21: follow-up suppressed when satellite is not connected."""
    cfg = _make_config()
    sm = StateMachine()
    sm.transition(RuntimeState.IDLE)
    sm.set_configured(True)
    # Note: we intentionally leave satellite_connected=False.
    sm.set_output_device("Living Room speaker")
    sm._state = RuntimeState.COOLDOWN  # noqa: SLF001
    media = MediaServer(MediaConfig(port=0))
    await media.start()
    try:
        orch = Orchestrator(
            state=sm, config=cfg,
            wake_engine_factory=lambda sid: FakeWakeEngine(satellite_id=sid),
            au_backend=FakeAU(), gateway=ScriptedGateway([]),
            tts=FakeTts(), media=media,
            player=FakePlayer(devices=["Living Room speaker"]),
        )
        await orch._after_cooldown(  # noqa: SLF001
            satellite_id="sat1", conversation_continue=True
        )
        # Follow-up refused → IDLE.
        assert sm.state == RuntimeState.IDLE
        assert sm.conversation_depth == 0
    finally:
        await media.stop()


# ---------------------------------------------------------------------------
# CONV-R30 — satellite-disconnect during follow-up CAPTURING ends chain cleanly
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_satellite_disconnect_during_followup_broadcasts_end():
    """@req CONV-R30: satellite disconnect during follow-up CAPTURING fires
    `end` broadcast and routes state to IDLE."""
    cfg = _make_config()
    sm = StateMachine()
    sm.transition(RuntimeState.IDLE)
    sm.set_configured(True)
    sm.set_satellite_connected(True)
    sm.set_output_device("Living Room speaker")
    sm._state = RuntimeState.COOLDOWN  # noqa: SLF001

    broadcasts: list[tuple[str, int]] = []
    media = MediaServer(MediaConfig(port=0))
    await media.start()
    try:
        orch = Orchestrator(
            state=sm, config=cfg,
            wake_engine_factory=lambda sid: FakeWakeEngine(satellite_id=sid),
            au_backend=FakeAU(), gateway=ScriptedGateway([]),
            tts=FakeTts(), media=media,
            player=FakePlayer(devices=["Living Room speaker"]),
            conversation_broadcaster=lambda phase, depth: broadcasts.append((phase, depth)),
        )
        # Open a follow-up turn — depth becomes 1.
        await orch._after_cooldown(  # noqa: SLF001
            satellite_id="sat1", conversation_continue=True
        )
        assert sm.state == RuntimeState.CAPTURING
        # Now simulate satellite disconnect mid-capture.
        await orch._fail_capture("satellite_disconnect")  # noqa: SLF001
        assert sm.state == RuntimeState.IDLE
        assert ("end", 0) in broadcasts
    finally:
        await media.stop()


# ---------------------------------------------------------------------------
# End-to-end: a single wake-triggered turn that opens a conversation follow-up
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_e2e_first_turn_opens_followup_capture():
    """@req CONV-R30: a wake-triggered turn whose reply contains
    [VOICE_CONTINUE] shall open a follow-up capture session via the
    `COOLDOWN -> CAPTURING` edge, increment conversation_depth to 1,
    and signal the bridge with wake_triggered=True (CONV-R60).

    We use a state-machine listener (which fires on every state change)
    to record the highest conversation_depth ever observed, so the
    short-lived CAPTURING window cannot be missed by polling.
    """
    cfg = _make_config()
    sm = StateMachine()
    sm.transition(RuntimeState.IDLE)
    sm.set_configured(True)
    sm.set_satellite_connected(True)
    sm.set_output_device("Living Room speaker")

    gateway = ScriptedGateway([
        GatewayReply(text="ok, what next?", conversation_continue=True),
    ])
    engines: dict[str, FakeWakeEngine] = {}
    def factory(sat_id):
        engines[sat_id] = FakeWakeEngine(satellite_id=sat_id)
        return engines[sat_id]

    observed_depth = {"max": 0}
    sm.add_listener(lambda snap: observed_depth.update(
        max=max(observed_depth["max"], snap.conversation_depth)
    ))
    broadcasts: list[tuple[str, int]] = []

    media = MediaServer(MediaConfig(port=0))
    await media.start()
    try:
        signals = FakeSignals()
        orch = Orchestrator(
            state=sm, config=cfg, wake_engine_factory=factory,
            au_backend=FakeAU(), gateway=gateway, tts=FakeTts(),
            media=media, player=FakePlayer(devices=["Living Room speaker"]),
            signal_sink=signals,
            conversation_broadcaster=lambda phase, depth: broadcasts.append((phase, depth)),
        )
        runner = asyncio.create_task(orch.run())

        await orch.on_satellite_connection("sat1", True)
        engines["sat1"].trigger()
        await orch.on_audio_frame("sat1", _tone(200))

        await _wait_for_state(sm, RuntimeState.CAPTURING)
        # Keep streaming silence like a real satellite: the turn now
        # runs on its own task (ORCH-R37), so the follow-up capture
        # only seals if frames keep arriving while it is open.
        for _ in range(500):
            if sm.state == RuntimeState.IDLE:
                break
            await orch.on_audio_frame("sat1", _silence(200))
            await asyncio.sleep(0.005)

        # The follow-up CAPTURING window may be very short (it ends as
        # TOO_SHORT once silence accumulates with no speech). Wait for
        # the chain to terminate, then check the listener's record.
        await _wait_for_state(sm, RuntimeState.IDLE, timeout=5.0)

        # Listener captured the moment depth went to 1 → follow-up fired.
        assert observed_depth["max"] >= 1
        # CONV-R60: bridge saw wake_triggered=True for the follow-up.
        assert True in signals.capture_started_calls[1:]  # follow-up call after the first
        # Broadcaster received "continue" then "end".
        assert ("continue", 1) in broadcasts
        assert ("end", 0) in broadcasts
        # Chain ended cleanly → conversation_depth reset to 0 on IDLE.
        assert sm.conversation_depth == 0

        runner.cancel()
        try:
            await runner
        except asyncio.CancelledError:
            pass
    finally:
        await media.stop()
