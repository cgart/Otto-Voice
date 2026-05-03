"""End-to-end orchestrator test using fakes for all backends."""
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
)
from otto_voice.orchestration.backends.openclaw import VoiceEvent
from otto_voice.media_server.backends.tts import TtsRequest, TtsResult
from otto_voice.core.config import RuntimeConfig
from otto_voice.media_server import MediaConfig, MediaServer
from otto_voice.orchestration.orchestrator import Orchestrator
from otto_voice.media_server.playback import FakePlayer
from otto_voice.core.state import RuntimeState, StateMachine
from otto_voice.capture.wakeword import FakeWakeEngine
from otto_voice.orchestration.esphome_bridge import ESPHomeVoiceBridge


def _make_config() -> RuntimeConfig:
    return RuntimeConfig.model_validate(
        {
            "openclaw": {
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
    )


class FakeAU:
    name = "fake-au"

    def __init__(self, output: AudioUnderstanding) -> None:
        self.output = output
        self.calls: list[AudioClip] = []

    async def understand(self, clip: AudioClip, *, budget_ms: int = 8000) -> AudioUnderstanding:
        self.calls.append(clip)
        return self.output


class FakeOpenClaw:
    def __init__(self, reply: str = "Sure thing.", conversation_continue: bool = False) -> None:
        self.reply = reply
        self.conversation_continue = conversation_continue
        self.events: list[VoiceEvent] = []

    async def submit_voice_event(self, session_key, voice_event, *, budget_ms=12000):
        from otto_voice.orchestration.backends.openclaw import OpenClawReply
        self.events.append(voice_event)
        return OpenClawReply(text=self.reply, conversation_continue=self.conversation_continue)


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


class _StubClient:
    def __init__(self) -> None:
        self.events: list[tuple[object, dict | None]] = []

    def send_voice_assistant_event(self, event_type, data) -> None:
        self.events.append((event_type, data))


def _tone(duration_ms: int, freq: float = 440.0, sample_rate: int = 16000, amp: int = 8000) -> bytes:
    n = int(sample_rate * duration_ms / 1000)
    out = bytearray()
    for i in range(n):
        v = int(amp * math.sin(2 * math.pi * freq * i / sample_rate))
        out += struct.pack("<h", v)
    return bytes(out)


def _silence(ms: int, sr: int = 16000) -> bytes:
    n = int(sr * ms / 1000)
    return b"\x00\x00" * n


@pytest.mark.asyncio
async def test_full_flow_happy_path():
    cfg = _make_config()
    sm = StateMachine()
    sm.transition(RuntimeState.IDLE)
    sm.set_configured(True, degraded=False)
    sm.set_output_device(cfg.playback.default_device)

    au = FakeAU(
        AudioUnderstanding(
            speaker="Alex",
            heard="hi otto",
            tone="casual",
            background=Background(type="quiet", detail=""),
            actions=[],
            scene="kitchen",
            is_intelligible_speech=True,
            is_directed_at_assistant=True,
        )
    )
    oc = FakeOpenClaw(reply="hello there")
    tts = FakeTts()
    signals = FakeSignals()
    media = MediaServer(MediaConfig(port=0))
    await media.start()
    try:
        player = FakePlayer(devices=["Living Room speaker"])
        engines: dict[str, FakeWakeEngine] = {}

        def factory(sat_id):
            engines[sat_id] = FakeWakeEngine(satellite_id=sat_id)
            return engines[sat_id]

        orch = Orchestrator(
            state=sm,
            config=cfg,
            wake_engine_factory=factory,
            au_backend=au,
            openclaw=oc,
            tts=tts,
            media=media,
            player=player,
            signal_sink=signals,
        )
        runner = asyncio.create_task(orch.run())

        await orch.on_satellite_connection("sat1", True)
        # Feed some idle audio
        await orch.on_audio_frame("sat1", _tone(400))
        # Trigger wake
        engines["sat1"].trigger()
        await orch.on_audio_frame("sat1", _tone(200))
        # Wait for orchestrator to consume the wake event (state CAPTURING)
        for _ in range(40):
            if sm.state == RuntimeState.CAPTURING:
                break
            await asyncio.sleep(0.01)
        assert sm.state == RuntimeState.CAPTURING, f"orch did not enter CAPTURING (state={sm.state})"
        # Push speech then silence to end utterance
        for _ in range(5):
            await orch.on_audio_frame("sat1", _tone(100))
        await orch.on_audio_frame("sat1", _silence(400))
        # Wait for the orchestrator to complete the turn
        for _ in range(60):
            if sm.state == RuntimeState.IDLE and sm.snapshot().last_transcript == "hi otto":
                break
            await asyncio.sleep(0.05)
        snap = sm.snapshot()
        assert snap.last_transcript == "hi otto"
        assert snap.last_speaker == "Alex"
        assert oc.events, "OpenClaw should have been called"
        assert tts.calls, "TTS should have been invoked"
        assert player.calls, "Player should have been called"
        assert signals.processing_started == 1
        assert signals.tts_texts == ["hello there"]
        assert signals.finished == 1
        assert signals.idle_resets == 1
        runner.cancel()
    finally:
        await media.stop()


@pytest.mark.asyncio
async def test_drops_when_not_directed():
    cfg = _make_config()
    sm = StateMachine()
    sm.transition(RuntimeState.IDLE)
    sm.set_configured(True, degraded=False)
    sm.set_output_device(cfg.playback.default_device)

    au = FakeAU(
        AudioUnderstanding(
            speaker="Alex",
            heard="not for you",
            tone="casual",
            background=Background(type="quiet"),
            actions=[],
            scene="kitchen",
            is_intelligible_speech=True,
            is_directed_at_assistant=False,
        )
    )
    oc = FakeOpenClaw()
    tts = FakeTts()
    signals = FakeSignals()
    media = MediaServer(MediaConfig(port=0))
    await media.start()
    try:
        player = FakePlayer(devices=["Living Room speaker"])

        def factory(sat_id):
            return FakeWakeEngine(satellite_id=sat_id)

        orch = Orchestrator(
            state=sm,
            config=cfg,
            wake_engine_factory=factory,
            au_backend=au,
            openclaw=oc,
            tts=tts,
            media=media,
            player=player,
            signal_sink=signals,
        )
        runner = asyncio.create_task(orch.run())

        await orch.on_satellite_connection("sat1", True)
        engine = next(iter(orch._wake.values()))
        engine.trigger()
        await orch.on_audio_frame("sat1", _tone(200))
        for _ in range(40):
            if sm.state == RuntimeState.CAPTURING:
                break
            await asyncio.sleep(0.01)
        assert sm.state == RuntimeState.CAPTURING
        for _ in range(8):
            await orch.on_audio_frame("sat1", _tone(100))
        await orch.on_audio_frame("sat1", _silence(400))

        for _ in range(40):
            if sm.state == RuntimeState.IDLE and sm.snapshot().last_transcript:
                break
            await asyncio.sleep(0.05)
        # OpenClaw should NOT have been called
        assert not oc.events
        # TTS not called either
        assert not tts.calls
        assert signals.processing_started == 1
        assert signals.finished == 1
        assert signals.idle_resets == 1
        runner.cancel()
    finally:
        await media.stop()


@pytest.mark.asyncio
async def test_mute_blocks_wake():
    cfg = _make_config()
    sm = StateMachine()
    sm.transition(RuntimeState.IDLE)
    sm.set_configured(True, degraded=False)
    sm.set_muted(True)
    sm.set_output_device(cfg.playback.default_device)

    au = FakeAU(
        AudioUnderstanding(
            speaker="x",
            heard="x",
            tone="x",
            background=Background(type="x"),
            actions=[],
            scene="x",
            is_intelligible_speech=True,
            is_directed_at_assistant=True,
        )
    )
    media = MediaServer(MediaConfig(port=0))
    await media.start()
    try:
        signals = FakeSignals()
        orch = Orchestrator(
            state=sm,
            config=cfg,
            wake_engine_factory=lambda s: FakeWakeEngine(satellite_id=s),
            au_backend=au,
            openclaw=FakeOpenClaw(),
            tts=FakeTts(),
            media=media,
            player=FakePlayer(devices=["Living Room speaker"]),
            signal_sink=signals,
        )
        runner = asyncio.create_task(orch.run())
        await orch.on_satellite_connection("sat1", True)
        engine = next(iter(orch._wake.values()))
        engine.trigger()
        await orch.on_audio_frame("sat1", _tone(100))
        await asyncio.sleep(0.2)
        # State must remain IDLE
        assert sm.state == RuntimeState.IDLE
        # No AU calls
        assert not au.calls
        assert not signals.processing_started
        runner.cancel()
    finally:
        await media.stop()


@pytest.mark.asyncio
async def test_esphome_ambient_start_does_not_start_capture():
    started_calls: list[str] = []
    connections: list[tuple[str, bool]] = []
    frames: list[tuple[str, bytes]] = []

    async def on_connection(sat_id: str, connected: bool) -> None:
        connections.append((sat_id, connected))

    async def on_frame(sat_id: str, pcm: bytes) -> None:
        frames.append((sat_id, pcm))

    async def on_start_capture(sat_id: str) -> bool:
        started_calls.append(sat_id)
        return True

    bridge = ESPHomeVoiceBridge(
        host="127.0.0.1",
        port=6053,
        password="",
        noise_psk="",
        satellite_id="sat1",
        on_connection=on_connection,
        on_frame=on_frame,
        on_start_capture=on_start_capture,
    )
    bridge._client = _StubClient()  # type: ignore[attr-defined]

    try:
        port = await bridge._handle_start("conv1", 0, None, None)  # type: ignore[arg-type]
        assert isinstance(port, int)
        assert started_calls == []
    finally:
        await bridge.stop()


@pytest.mark.asyncio
async def test_esphome_wake_start_is_ignored_for_server_side_wake_detection():
    started_calls: list[str] = []

    async def on_connection(sat_id: str, connected: bool) -> None:
        return None

    async def on_frame(sat_id: str, pcm: bytes) -> None:
        return None

    async def on_start_capture(sat_id: str) -> bool:
        started_calls.append(sat_id)
        return True

    bridge = ESPHomeVoiceBridge(
        host="127.0.0.1",
        port=6053,
        password="",
        noise_psk="",
        satellite_id="sat1",
        on_connection=on_connection,
        on_frame=on_frame,
        on_start_capture=on_start_capture,
    )
    bridge._client = _StubClient()  # type: ignore[attr-defined]

    try:
        port = await bridge._handle_start("conv1", 0, None, "ok nabu")  # type: ignore[arg-type]
        assert isinstance(port, int)
        assert started_calls == []
    finally:
        await bridge.stop()


@pytest.mark.asyncio
async def test_manual_start_capture_works_without_wake_engine():
    cfg = _make_config()
    sm = StateMachine()
    sm.transition(RuntimeState.IDLE)
    sm.set_configured(True, degraded=False)
    sm.set_output_device(cfg.playback.default_device)

    au = FakeAU(
        AudioUnderstanding(
            speaker="Alex",
            heard="start now",
            tone="casual",
            background=Background(type="quiet", detail=""),
            actions=[],
            scene="office",
            is_intelligible_speech=True,
            is_directed_at_assistant=True,
        )
    )
    oc = FakeOpenClaw(reply="done")
    tts = FakeTts()
    signals = FakeSignals()
    media = MediaServer(MediaConfig(port=0))
    await media.start()
    try:
        orch = Orchestrator(
            state=sm,
            config=cfg,
            wake_engine_factory=lambda _sat_id: (_ for _ in ()).throw(RuntimeError("no model")),
            au_backend=au,
            openclaw=oc,
            tts=tts,
            media=media,
            player=FakePlayer(devices=["Living Room speaker"]),
            signal_sink=signals,
        )
        runner = asyncio.create_task(orch.run())
        await orch.on_satellite_connection("sat1", True)
        started = await orch.start_capture("sat1")
        assert started is True
        for _ in range(5):
            await orch.on_audio_frame("sat1", _tone(100))
        await orch.on_audio_frame("sat1", _silence(400))
        for _ in range(60):
            if sm.state == RuntimeState.IDLE and sm.snapshot().last_transcript == "start now":
                break
            await asyncio.sleep(0.05)
        assert sm.snapshot().last_transcript == "start now"
        assert oc.events
        assert signals.processing_started == 1
        assert signals.tts_texts == ["done"]
        assert signals.finished == 1
        assert signals.idle_resets == 1
        runner.cancel()
    finally:
        await media.stop()


# ------------------------------------------------------------------------
# Reply-handling edge cases. These exercise the orchestrator's contract
# with the OpenClaw connector: empty/NO_REPLY replies must NOT trigger
# TTS/playback but must still finish the turn cleanly so the bridge
# returns to ambient mode.
# ------------------------------------------------------------------------


def _au_directed(text: str = "what's up") -> AudioUnderstanding:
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


async def _drive_turn_to_idle(orch, sm, *, satellite_id: str = "sat1") -> None:
    """Trigger a wake, push speech + silence, wait for IDLE."""
    engine = next(iter(orch._wake.values()))
    engine.trigger()
    await orch.on_audio_frame(satellite_id, _tone(200))
    for _ in range(40):
        if sm.state == RuntimeState.CAPTURING:
            break
        await asyncio.sleep(0.01)
    for _ in range(5):
        await orch.on_audio_frame(satellite_id, _tone(100))
    await orch.on_audio_frame(satellite_id, _silence(400))
    for _ in range(40):
        if sm.state == RuntimeState.IDLE and sm.snapshot().last_transcript:
            break
        await asyncio.sleep(0.05)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply",
    [
        pytest.param("", id="empty_reply"),
        pytest.param("NO_REPLY", id="no_reply_sentinel"),
        pytest.param("ok then NO_REPLY trailing", id="no_reply_substring"),
    ],
)
async def test_empty_or_no_reply_skips_tts_and_finishes_turn(reply: str):
    cfg = _make_config()
    sm = StateMachine()
    sm.transition(RuntimeState.IDLE)
    sm.set_configured(True, degraded=False)
    sm.set_output_device(cfg.playback.default_device)

    au = FakeAU(_au_directed("hi"))
    oc = FakeOpenClaw(reply=reply)
    tts = FakeTts()
    signals = FakeSignals()
    media = MediaServer(MediaConfig(port=0))
    await media.start()
    try:
        player = FakePlayer(devices=["Living Room speaker"])
        orch = Orchestrator(
            state=sm,
            config=cfg,
            wake_engine_factory=lambda s: FakeWakeEngine(satellite_id=s),
            au_backend=au,
            openclaw=oc,
            tts=tts,
            media=media,
            player=player,
            signal_sink=signals,
        )
        runner = asyncio.create_task(orch.run())
        await orch.on_satellite_connection("sat1", True)
        await _drive_turn_to_idle(orch, sm)

        assert sm.state == RuntimeState.IDLE
        assert oc.events, "OpenClaw should have been called"
        # No TTS / no playback for empty / NO_REPLY responses.
        assert tts.calls == []
        assert player.calls == []
        # Turn still ends cleanly so the bridge returns to ambient.
        assert signals.finished == 1
        assert signals.idle_resets >= 1
        assert signals.errors == []
        runner.cancel()
    finally:
        await media.stop()


@pytest.mark.asyncio
async def test_tts_error_emits_turn_error_and_idle_reset():
    """Spec §7 error table: TTS failure -> ERROR -> IDLE; bridge must
    receive notify_turn_error AND force_idle_reset so the device exits
    its TTS animation cleanly."""
    cfg = _make_config()
    sm = StateMachine()
    sm.transition(RuntimeState.IDLE)
    sm.set_configured(True, degraded=False)
    sm.set_output_device(cfg.playback.default_device)

    class FailingTts:
        name = "failing-tts"

        async def synthesize(self, req, *, budget_ms: int = 8000):
            from otto_voice.media_server.backends.tts import TtsError
            raise TtsError("BOOM", "synthesizer crashed")

    au = FakeAU(_au_directed("hi"))
    oc = FakeOpenClaw(reply="hello")
    signals = FakeSignals()
    media = MediaServer(MediaConfig(port=0))
    await media.start()
    try:
        player = FakePlayer(devices=["Living Room speaker"])
        orch = Orchestrator(
            state=sm,
            config=cfg,
            wake_engine_factory=lambda s: FakeWakeEngine(satellite_id=s),
            au_backend=au,
            openclaw=oc,
            tts=FailingTts(),
            media=media,
            player=player,
            signal_sink=signals,
        )
        runner = asyncio.create_task(orch.run())
        await orch.on_satellite_connection("sat1", True)
        await _drive_turn_to_idle(orch, sm)

        assert sm.state == RuntimeState.IDLE
        assert player.calls == []
        assert any(e.startswith("tts_error") for e in signals.errors)
        assert signals.idle_resets >= 1
        runner.cancel()
    finally:
        await media.stop()


@pytest.mark.asyncio
async def test_capture_started_signal_includes_wake_triggered_flag():
    """notify_capture_started must distinguish wake-triggered turns from
    bridge/manual starts so the device LED shows the listening
    animation only on real wake hits."""
    cfg = _make_config()
    sm = StateMachine()
    sm.transition(RuntimeState.IDLE)
    sm.set_configured(True, degraded=False)
    sm.set_output_device(cfg.playback.default_device)

    au = FakeAU(_au_directed("hello"))
    oc = FakeOpenClaw(reply="ok")
    tts = FakeTts()
    signals = FakeSignals()
    media = MediaServer(MediaConfig(port=0))
    await media.start()
    try:
        # No wake engine — start_capture must still work for the bridge.
        orch = Orchestrator(
            state=sm,
            config=cfg,
            wake_engine_factory=lambda _: (_ for _ in ()).throw(RuntimeError("no model")),
            au_backend=au,
            openclaw=oc,
            tts=tts,
            media=media,
            player=FakePlayer(devices=["Living Room speaker"]),
            signal_sink=signals,
        )
        runner = asyncio.create_task(orch.run())
        await orch.on_satellite_connection("sat1", True)
        assert await orch.start_capture("sat1") is True
        for _ in range(5):
            await orch.on_audio_frame("sat1", _tone(100))
        await orch.on_audio_frame("sat1", _silence(400))
        for _ in range(40):
            if sm.state == RuntimeState.IDLE and sm.snapshot().last_transcript:
                break
            await asyncio.sleep(0.05)
        # Exactly one capture-started, with wake_triggered=False.
        assert signals.capture_started_calls == [False]
        runner.cancel()
    finally:
        await media.stop()
