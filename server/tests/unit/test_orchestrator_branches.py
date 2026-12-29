"""Coverage top-up for the orchestrator's remaining branches.

These tests focus on branches not exercised by the headline happy-path
tests in test_orchestrator.py:
- satellite disconnects mid-CAPTURE → _fail_capture path
- on_audio_frame for an unknown satellite → no-op
- on_audio_frame after wake event but engine missing → no-op
- wake event with confidence below threshold dropped
- wake event blocked by cooldown
- start_capture when state isn't IDLE → returns False
- run() catches an exception in _handle_wake and resets to IDLE
- _handle_wake fast-exits when state was un-armed before run() saw it
- _finalize_capture short-circuits when called with no capture
- AU BackendError path
- Hermes gateway error path
- playback failure path
- no output device available path
- signal_sink=None branches across the lifecycle
- _ensure_satellite without any wake_engine_factory failure (skipped engine)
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
    Background,
    BackendError,
)
from otto_voice.orchestration.backends.gateway import GatewayError, VoiceEvent
from otto_voice.media_server.backends.tts import TtsError, TtsRequest, TtsResult
from otto_voice.core.config import RuntimeConfig
from otto_voice.core.events import WakeEvent
from otto_voice.media_server import MediaConfig, MediaServer
from otto_voice.orchestration.orchestrator import Orchestrator
from otto_voice.media_server.playback import FakePlayer, PlaybackResult
from otto_voice.core.state import RuntimeState, StateMachine
from otto_voice.capture.wakeword import FakeWakeEngine


def _cfg() -> RuntimeConfig:
    return RuntimeConfig.model_validate(
        {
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
    )


def _tone(ms: int, freq: float = 440.0, amp: int = 8000, sr: int = 16000) -> bytes:
    n = int(sr * ms / 1000)
    out = bytearray()
    for i in range(n):
        v = int(amp * math.sin(2 * math.pi * freq * i / sr))
        out += struct.pack("<h", v)
    return bytes(out)


def _silence(ms: int, sr: int = 16000) -> bytes:
    return b"\x00\x00" * int(sr * ms / 1000)


class _AU:
    def __init__(self, output: AudioUnderstanding | Exception) -> None:
        self.output = output
        self.calls: list[AudioClip] = []

    async def understand(self, clip, *, budget_ms=8000, effective_prompt: str | None = None):
        self.calls.append(clip)
        if isinstance(self.output, Exception):
            raise self.output
        return self.output


class _Gateway:
    def __init__(self, reply: str | Exception = "ok") -> None:
        self.reply = reply
        self.events: list[VoiceEvent] = []

    async def submit_voice_event(self, session_key, voice_event, *, budget_ms=12000):
        from otto_voice.orchestration.backends.gateway import GatewayReply
        self.events.append(voice_event)
        if isinstance(self.reply, Exception):
            raise self.reply
        return GatewayReply(text=self.reply, conversation_continue=False)


class _TTS:
    def __init__(self, raise_=None) -> None:
        self.raise_ = raise_
        self.calls = []

    async def synthesize(self, req, *, budget_ms=8000):
        self.calls.append(req)
        if self.raise_ is not None:
            raise self.raise_
        return TtsResult(audio=b"\xff", mime="audio/mpeg")


def _au_directed(text="hi") -> AudioUnderstanding:
    return AudioUnderstanding(
        speaker="Alex",
        heard=text,
        tone="casual",
        background=Background(type="quiet"),
        actions=[],
        scene="kitchen",
        is_intelligible_speech=True,
        is_directed_at_assistant=True,
    )


# ---------------------------------------------------------------------------
# Helpers to build a configured orchestrator quickly
# ---------------------------------------------------------------------------


async def _orch_factory(
    *,
    au=None,
    gateway=None,
    tts=None,
    player=None,
    state=None,
    signal_sink=None,
    wake_factory=None,
):
    cfg = _cfg()
    state = state or StateMachine()
    if state.state == RuntimeState.UNCONFIGURED:
        state.transition(RuntimeState.IDLE)
        state.set_configured(True, degraded=False)
        state.set_output_device(cfg.playback.default_device)
    media = MediaServer(MediaConfig(port=0))
    await media.start()
    return (
        Orchestrator(
            state=state,
            config=cfg,
            wake_engine_factory=wake_factory or (lambda s: FakeWakeEngine(satellite_id=s)),
            au_backend=au or _AU(_au_directed()),
            gateway=gateway or _Gateway(),
            tts=tts or _TTS(),
            media=media,
            player=player or FakePlayer(devices=["Living Room speaker"]),
            signal_sink=signal_sink,
        ),
        media,
        state,
    )


async def _drive_to_idle(orch, state, sat_id="sat1", *, post_speech_ms=400, silence_ms=400):
    engine = next(iter(orch._wake.values()))
    engine.trigger()
    await orch.on_audio_frame(sat_id, _tone(200))
    for _ in range(40):
        if state.state == RuntimeState.CAPTURING:
            break
        await asyncio.sleep(0.01)
    for _ in range(post_speech_ms // 100):
        await orch.on_audio_frame(sat_id, _tone(100))
    await orch.on_audio_frame(sat_id, _silence(silence_ms))
    for _ in range(60):
        if state.state == RuntimeState.IDLE:
            break
        await asyncio.sleep(0.05)


# ---------------------------------------------------------------------------
# on_satellite_connection / on_audio_frame edges
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_on_audio_frame_for_unknown_satellite_returns_silently():
    orch, media, _ = await _orch_factory()
    try:
        # No connection ever happened, so ring buffer for "ghost" is missing
        await orch.on_audio_frame("ghost", _tone(50))  # must not raise
    finally:
        await media.stop()


@pytest.mark.asyncio
async def test_satellite_disconnect_mid_capture_calls_fail_capture():
    orch, media, state = await _orch_factory()
    try:
        await orch.on_satellite_connection("sat1", True)
        runner = asyncio.create_task(orch.run())
        engine = next(iter(orch._wake.values()))
        engine.trigger()
        await orch.on_audio_frame("sat1", _tone(80))
        for _ in range(40):
            if state.state == RuntimeState.CAPTURING:
                break
            await asyncio.sleep(0.01)
        assert state.state == RuntimeState.CAPTURING

        # Now drop the satellite mid-capture
        await orch.on_satellite_connection("sat1", False)
        # _fail_capture transitions ERROR -> IDLE
        assert state.state == RuntimeState.IDLE
        # Ring buffer for that satellite was popped
        assert "sat1" not in orch._ring  # type: ignore[attr-defined]
        runner.cancel()
        try:
            await runner
        except asyncio.CancelledError:
            pass
    finally:
        await media.stop()


@pytest.mark.asyncio
async def test_satellite_disconnect_outside_capture_no_fail():
    orch, media, state = await _orch_factory()
    try:
        await orch.on_satellite_connection("sat1", True)
        # No active capture; just disconnect
        await orch.on_satellite_connection("sat1", False)
        assert state.state == RuntimeState.IDLE
    finally:
        await media.stop()


@pytest.mark.asyncio
async def test_wake_event_below_threshold_dropped(monkeypatch):
    """Use a fake engine that emits a wake event with very low confidence."""
    orch, media, state = await _orch_factory()
    try:
        await orch.on_satellite_connection("sat1", True)
        engine = next(iter(orch._wake.values()))

        # Patch engine.feed to return a low-confidence event
        def _emit(_pcm):
            return WakeEvent(satellite_id="sat1", phrase_id="ok_otto", confidence=0.1)

        engine.feed = _emit  # type: ignore[assignment]
        await orch.on_audio_frame("sat1", _tone(40))
        # state should remain IDLE (event filtered before queue)
        await asyncio.sleep(0.1)
        assert state.state == RuntimeState.IDLE
    finally:
        await media.stop()


@pytest.mark.asyncio
async def test_wake_event_blocked_by_cooldown_gate():
    orch, media, state = await _orch_factory()
    try:
        await orch.on_satellite_connection("sat1", True)
        # Block the cooldown gate so admit() returns False
        orch._cooldown.force_block()  # type: ignore[attr-defined]
        engine = next(iter(orch._wake.values()))
        engine.trigger()
        await orch.on_audio_frame("sat1", _tone(40))
        await asyncio.sleep(0.1)
        # Wake event was filtered; state stays IDLE
        assert state.state == RuntimeState.IDLE
    finally:
        await media.stop()


@pytest.mark.asyncio
async def test_on_audio_frame_engine_missing_returns():
    """When ensure_satellite couldn't construct an engine, frames flow but
    don't trigger wake."""
    def _factory_fail(_sat_id):
        raise RuntimeError("no model")

    orch, media, state = await _orch_factory(wake_factory=_factory_fail)
    try:
        await orch.on_satellite_connection("sat1", True)
        # No engine was registered
        assert "sat1" not in orch._wake  # type: ignore[attr-defined]
        await orch.on_audio_frame("sat1", _tone(40))  # must not raise
        assert state.state == RuntimeState.IDLE
    finally:
        await media.stop()


# ---------------------------------------------------------------------------
# start_capture edges
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_start_capture_returns_false_when_not_idle():
    orch, media, state = await _orch_factory()
    try:
        await orch.on_satellite_connection("sat1", True)
        state.set_muted(True)
        assert await orch.start_capture("sat1") is False
    finally:
        await media.stop()


# ---------------------------------------------------------------------------
# run() exception handling
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_loop_recovers_from_exception_in_handle_wake_midturn(monkeypatch):
    """If _handle_wake raises AFTER state has moved off IDLE, the run()
    exception handler routes through ERROR back to IDLE."""
    orch, media, state = await _orch_factory()
    try:
        async def _move_then_boom(_evt):
            # Mimic having gotten partway through the turn before a crash.
            state.transition(RuntimeState.WAKE_HIT)
            raise RuntimeError("synthetic")

        monkeypatch.setattr(orch, "_handle_wake", _move_then_boom)
        runner = asyncio.create_task(orch.run())

        await orch._wake_q.put(  # type: ignore[attr-defined]
            WakeEvent(satellite_id="sat1", phrase_id="x", confidence=0.99)
        )
        for _ in range(40):
            err = state.snapshot().last_error
            if err and "synthetic" in err:
                break
            await asyncio.sleep(0.05)
        assert state.state == RuntimeState.IDLE
        runner.cancel()
        try:
            await runner
        except asyncio.CancelledError:
            pass
    finally:
        await media.stop()


@pytest.mark.asyncio
async def test_run_loop_skips_error_transition_when_handle_wake_raises_at_idle(monkeypatch):
    """When the handler raises before any state change, the exception
    handler must NOT attempt the IDLE→ERROR transition (which is illegal)."""
    orch, media, state = await _orch_factory()
    try:
        async def _boom(_evt):
            raise RuntimeError("synthetic")

        monkeypatch.setattr(orch, "_handle_wake", _boom)
        runner = asyncio.create_task(orch.run())

        await orch._wake_q.put(  # type: ignore[attr-defined]
            WakeEvent(satellite_id="sat1", phrase_id="x", confidence=0.99)
        )
        await asyncio.sleep(0.2)
        # State remains IDLE; runner survived without an IllegalTransition.
        assert state.state == RuntimeState.IDLE
        assert not runner.done() or runner.cancelled()
        runner.cancel()
        try:
            await runner
        except asyncio.CancelledError:
            pass
    finally:
        await media.stop()


# ---------------------------------------------------------------------------
# _handle_wake guard
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_handle_wake_short_circuits_when_state_changes_after_queue():
    """If the orchestrator goes non-IDLE between enqueue and handler dispatch,
    the wake event is dropped on the floor."""
    orch, media, state = await _orch_factory()
    try:
        await orch.on_satellite_connection("sat1", True)
        # Move state out of IDLE (manually) before the handler runs
        state.transition(RuntimeState.WAKE_HIT)
        await orch._handle_wake(  # type: ignore[attr-defined]
            WakeEvent(satellite_id="sat1", phrase_id="x", confidence=0.9)
        )
        # State stays at WAKE_HIT, never escalated to CAPTURING
        assert state.state == RuntimeState.WAKE_HIT
    finally:
        await media.stop()


# ---------------------------------------------------------------------------
# _finalize_capture short-circuit
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_wait_turn_short_circuits_with_no_turn_task():
    """@req ORCH-R37: wait_turn is a no-op when no turn is in flight."""
    orch, media, _ = await _orch_factory()
    try:
        await orch.wait_turn()
    finally:
        await media.stop()


# ---------------------------------------------------------------------------
# capture too short -> error path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_capture_too_short_emits_error_and_returns_to_idle():
    orch, media, state = await _orch_factory()
    # Force a much higher minimum than what the test will provide.
    orch._config.audio.min_speech_ms = 9999  # type: ignore[attr-defined]
    try:
        await orch.on_satellite_connection("sat1", True)
        runner = asyncio.create_task(orch.run())
        engine = next(iter(orch._wake.values()))
        engine.trigger()
        await orch.on_audio_frame("sat1", _tone(50))  # fires wake
        for _ in range(40):
            if state.state == RuntimeState.CAPTURING:
                break
            await asyncio.sleep(0.01)
        # Push only silence right away → speech_duration << min_speech_ms (9999)
        await orch.on_audio_frame("sat1", _silence(500))
        for _ in range(40):
            if state.snapshot().last_error == "capture_too_short":
                break
            await asyncio.sleep(0.05)
        assert state.snapshot().last_error == "capture_too_short"
        runner.cancel()
        try:
            await runner
        except asyncio.CancelledError:
            pass
    finally:
        await media.stop()


# ---------------------------------------------------------------------------
# AU BackendError path (signal_sink=None)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_au_backend_error_with_no_signal_sink():
    au = _AU(BackendError("BOOM", "x"))
    orch, media, state = await _orch_factory(au=au)
    try:
        await orch.on_satellite_connection("sat1", True)
        # Run the orchestrator main loop in background
        runner = asyncio.create_task(orch.run())
        await _drive_to_idle(orch, state)
        assert state.snapshot().last_error.startswith("au_error")
        runner.cancel()
        try:
            await runner
        except asyncio.CancelledError:
            pass
    finally:
        await media.stop()


# ---------------------------------------------------------------------------
# Hermes gateway error path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_gateway_error_with_no_signal_sink():
    gateway = _Gateway(GatewayError("X", "boom"))
    orch, media, state = await _orch_factory(gateway=gateway)
    try:
        await orch.on_satellite_connection("sat1", True)
        runner = asyncio.create_task(orch.run())
        await _drive_to_idle(orch, state)
        assert state.snapshot().last_error.startswith("gateway_error")
        runner.cancel()
        try:
            await runner
        except asyncio.CancelledError:
            pass
    finally:
        await media.stop()


# ---------------------------------------------------------------------------
# Playback failure path
# ---------------------------------------------------------------------------


class _FailPlayer:
    devices = ["Living Room speaker"]

    async def list_devices(self):
        return list(self.devices)

    async def play(self, friendly_name, url, *, content_type, volume, expected_ms=None):
        return PlaybackResult(False, "no chrome")


@pytest.mark.asyncio
async def test_playback_failure_routes_to_error():
    orch, media, state = await _orch_factory(player=_FailPlayer())
    try:
        await orch.on_satellite_connection("sat1", True)
        runner = asyncio.create_task(orch.run())
        await _drive_to_idle(orch, state)
        last = state.snapshot().last_error or ""
        assert last.startswith("playback_failed")
        runner.cancel()
        try:
            await runner
        except asyncio.CancelledError:
            pass
    finally:
        await media.stop()


# ---------------------------------------------------------------------------
# No output device path (state.output_device cleared and config has none)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_no_output_device_emits_error():
    orch, media, state = await _orch_factory()
    try:
        # Strip both state.output_device and config default
        state.set_output_device(None)
        orch._config.playback.default_device = None  # type: ignore[attr-defined]
        await orch.on_satellite_connection("sat1", True)
        runner = asyncio.create_task(orch.run())
        await _drive_to_idle(orch, state)
        last = state.snapshot().last_error or ""
        assert last == "no_output_device"
        runner.cancel()
        try:
            await runner
        except asyncio.CancelledError:
            pass
    finally:
        await media.stop()


# ---------------------------------------------------------------------------
# All notify_* helpers when signal_sink is None (no-op branches)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_signal_sink_none_branches_for_every_notify_helper():
    orch, media, _ = await _orch_factory(signal_sink=None)
    try:
        # Each helper should be a safe no-op
        await orch._notify_processing_started()  # type: ignore[attr-defined]
        await orch._notify_tts_started("hi")  # type: ignore[attr-defined]
        await orch._notify_turn_finished()  # type: ignore[attr-defined]
        await orch._notify_error("x")  # type: ignore[attr-defined]
        await orch._force_idle_reset()  # type: ignore[attr-defined]
    finally:
        await media.stop()
