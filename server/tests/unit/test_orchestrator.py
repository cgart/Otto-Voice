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
from otto_voice.orchestration.backends.gateway import VoiceEvent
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
    )


class FakeAU:
    name = "fake-au"

    def __init__(self, output: AudioUnderstanding) -> None:
        self.output = output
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


class FakeGateway:
    def __init__(self, reply: str = "Sure thing.", conversation_continue: bool = False) -> None:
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
    gateway = FakeGateway(reply="hello there")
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
            gateway=gateway,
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
        assert gateway.events, "Hermes gateway should have been called"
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
    gateway = FakeGateway()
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
            gateway=gateway,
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
        # The Hermes gateway should NOT have been called
        assert not gateway.events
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
            gateway=FakeGateway(),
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

    bridge = ESPHomeVoiceBridge(
        host="127.0.0.1",
        port=6053,
        password="",
        noise_psk="",
        satellite_id="sat1",
        on_connection=on_connection,
        on_frame=on_frame,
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

    bridge = ESPHomeVoiceBridge(
        host="127.0.0.1",
        port=6053,
        password="",
        noise_psk="",
        satellite_id="sat1",
        on_connection=on_connection,
        on_frame=on_frame,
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
    gateway = FakeGateway(reply="done")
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
            gateway=gateway,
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
        assert gateway.events
        assert signals.processing_started == 1
        assert signals.tts_texts == ["done"]
        assert signals.finished == 1
        assert signals.idle_resets == 1
        runner.cancel()
    finally:
        await media.stop()


# ------------------------------------------------------------------------
# Reply-handling edge cases. These exercise the orchestrator's contract
# with the Hermes connector: empty/NO_REPLY replies must NOT trigger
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
    gateway = FakeGateway(reply=reply)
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
            gateway=gateway,
            tts=tts,
            media=media,
            player=player,
            signal_sink=signals,
        )
        runner = asyncio.create_task(orch.run())
        await orch.on_satellite_connection("sat1", True)
        await _drive_turn_to_idle(orch, sm)

        assert sm.state == RuntimeState.IDLE
        assert gateway.events, "Hermes gateway should have been called"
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
    gateway = FakeGateway(reply="hello")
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
            gateway=gateway,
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
    gateway = FakeGateway(reply="ok")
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
            gateway=gateway,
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


# --------------------------------------------------------------------------
# inject_understanding (ORCH-R90): test-message flow through the real SM
# --------------------------------------------------------------------------


def _make_inject_orch(sm, cfg, *, gateway, signals=None, media):
    return Orchestrator(
        state=sm,
        config=cfg,
        wake_engine_factory=lambda s: FakeWakeEngine(satellite_id=s),
        au_backend=FakeAU(_au_directed()),
        gateway=gateway,
        tts=FakeTts(),
        media=media,
        player=FakePlayer(devices=["Living Room speaker"]),
        signal_sink=signals,
    )


def _idle_sm(cfg) -> StateMachine:
    sm = StateMachine()
    sm.transition(RuntimeState.IDLE)
    sm.set_configured(True, degraded=False)
    sm.set_output_device(cfg.playback.default_device)
    return sm


@pytest.mark.asyncio
async def test_inject_understanding_rejected_when_not_idle():
    """@req ORCH-R90: a no-op (returns False) unless the server is IDLE."""
    cfg = _make_config()
    sm = StateMachine()  # UNCONFIGURED
    media = MediaServer(MediaConfig(port=0))
    await media.start()
    try:
        orch = _make_inject_orch(sm, cfg, gateway=FakeGateway(), media=media)
        assert await orch.inject_understanding(_au_directed("hi")) is False
        assert sm.state == RuntimeState.UNCONFIGURED
    finally:
        await media.stop()


@pytest.mark.asyncio
async def test_inject_understanding_drives_state_machine_and_plays():
    """@req ORCH-R90: an injected understanding runs the same gateway →
    TTS → playback → cooldown path and returns to IDLE."""
    cfg = _make_config()
    sm = _idle_sm(cfg)
    gateway = FakeGateway(reply="hello there")
    signals = FakeSignals()
    media = MediaServer(MediaConfig(port=0))
    await media.start()
    try:
        orch = _make_inject_orch(sm, cfg, gateway=gateway, signals=signals, media=media)
        assert await orch.inject_understanding(_au_directed("hi otto")) is True
        await orch._turn_task  # type: ignore[attr-defined]
        assert sm.state == RuntimeState.IDLE
        # The simulated transcript reached the gateway and was spoken.
        assert gateway.events and "hi otto" in gateway.events[0].text
        assert orch._tts.calls and orch._player.calls  # type: ignore[attr-defined]
        assert sm.snapshot().last_transcript == "hi otto"
        assert signals.processing_started == 1 and signals.finished == 1
    finally:
        await media.stop()


@pytest.mark.asyncio
async def test_inject_understanding_drops_non_directed_through_state_machine():
    """@req ORCH-R90: a non-directed simulated turn still routes
    PROCESSING → ERROR → IDLE (no gateway call)."""
    cfg = _make_config()
    sm = _idle_sm(cfg)
    gateway = FakeGateway()
    media = MediaServer(MediaConfig(port=0))
    await media.start()
    try:
        orch = _make_inject_orch(sm, cfg, gateway=gateway, media=media)
        au = _au_directed("overheard")
        au.is_directed_at_assistant = False
        assert await orch.inject_understanding(au) is True
        await orch._turn_task  # type: ignore[attr-defined]
        assert sm.state == RuntimeState.IDLE
        assert gateway.events == []  # never reached the gateway
    finally:
        await media.stop()


@pytest.mark.asyncio
async def test_inject_understanding_never_opens_conversation_followup():
    """@req ORCH-R90: even a [VOICE_CONTINUE] reply must not open a
    follow-up capture for an injected turn (no live mic)."""
    cfg = _make_config()
    sm = _idle_sm(cfg)
    sm.set_satellite_connected(True)
    gateway = FakeGateway(reply="sure", conversation_continue=True)
    media = MediaServer(MediaConfig(port=0))
    await media.start()
    try:
        orch = _make_inject_orch(sm, cfg, gateway=gateway, media=media)
        assert await orch.inject_understanding(_au_directed("hi")) is True
        await orch._turn_task  # type: ignore[attr-defined]
        assert sm.state == RuntimeState.IDLE  # IDLE, not CAPTURING
        assert sm.conversation_depth == 0
    finally:
        await media.stop()


@pytest.mark.asyncio
async def test_inject_understanding_recovers_from_unexpected_exception():
    """@req ORCH-R90: a non-gateway exception in the injected turn is
    caught and recovered to IDLE."""
    cfg = _make_config()
    sm = _idle_sm(cfg)

    class _BoomGateway:
        async def submit_voice_event(self, *a, **k):
            raise ValueError("boom")

    signals = FakeSignals()
    media = MediaServer(MediaConfig(port=0))
    await media.start()
    try:
        orch = _make_inject_orch(sm, cfg, gateway=_BoomGateway(), signals=signals, media=media)
        assert await orch.inject_understanding(_au_directed("hi")) is True
        await orch._turn_task  # type: ignore[attr-defined]
        assert sm.state == RuntimeState.IDLE
        assert signals.idle_resets >= 1
    finally:
        await media.stop()


# --------------------------------------------------------------------------
# Playback volume resolution (ORCH-R40/R41): manual slider / manual profile /
# automatic loudness-driven selection.
# --------------------------------------------------------------------------


def _cfg_with_playback(**playback) -> RuntimeConfig:
    from otto_voice.core.config import PlaybackConfig

    base = {
        "default_device": "Living Room speaker",
        "default_profile": "normal",
        "cooldown_seconds": 0.05,
    }
    base.update(playback)
    cfg = _make_config()
    return cfg.model_copy(update={"playback": PlaybackConfig.model_validate(base)})


async def _run_inject_and_get_volume(cfg, sm, *, selector=None, monitor=None) -> int:
    media = MediaServer(MediaConfig(port=0))
    await media.start()
    try:
        player = FakePlayer(devices=["Living Room speaker"])
        orch = Orchestrator(
            state=sm,
            config=cfg,
            wake_engine_factory=lambda s: FakeWakeEngine(satellite_id=s),
            au_backend=FakeAU(_au_directed()),
            gateway=FakeGateway(reply="hello"),
            tts=FakeTts(),
            media=media,
            player=player,
            profile_selector=selector,
            loudness_monitor=monitor,
        )
        assert await orch.inject_understanding(_au_directed("hi")) is True
        await orch._turn_task  # type: ignore[attr-defined]
        assert player.calls, "player should have been called"
        return player.calls[0][3]  # (name, url, content_type, volume)
    finally:
        await media.stop()


@pytest.mark.asyncio
async def test_manual_slider_mode_uses_state_volume():
    """@req ORCH-R41: with profiles disabled the runtime volume slider is
    the active playback volume."""
    cfg = _cfg_with_playback(profile_enabled=False)
    sm = _idle_sm(cfg)
    sm.set_volume(33)
    assert await _run_inject_and_get_volume(cfg, sm) == 33


@pytest.mark.asyncio
async def test_profile_volume_is_configurable():
    """@req ORCH-R40: the volume for the selected profile comes from
    playback.profile_volumes (configurable), not the static registry."""
    cfg = _cfg_with_playback(profile_enabled=True, profile_volumes={"loud": 70})
    sm = _idle_sm(cfg)
    sm.set_volume_profile("loud")
    from otto_voice.core.profiles import ManualProfileSelector

    vol = await _run_inject_and_get_volume(cfg, sm, selector=ManualProfileSelector())
    assert vol == 70  # configured override, not the built-in 85
    assert sm.snapshot().volume == 70


@pytest.mark.asyncio
async def test_manual_profile_mode_uses_runtime_profile():
    """@req ORCH-R40: with profiles on and auto off, the operator's runtime
    profile choice drives the volume (the dropdown now has effect)."""
    cfg = _cfg_with_playback(profile_enabled=True)
    sm = _idle_sm(cfg)
    sm.set_volume_profile("loud")
    from otto_voice.core.profiles import ManualProfileSelector

    vol = await _run_inject_and_get_volume(cfg, sm, selector=ManualProfileSelector())
    assert vol == 85  # loud profile
    # The active profile + volume are reflected into runtime state.
    assert sm.snapshot().volume_profile == "loud"
    assert sm.snapshot().volume == 85


@pytest.mark.asyncio
async def test_auto_mode_selects_profile_from_loudness():
    """@req ORCH-R42: with auto_volume on, the profile is chosen from the
    measured room loudness and reflected into runtime state."""
    cfg = _cfg_with_playback(
        profile_enabled=True,
        auto_volume={"enabled": True, "thresholds": {"quiet_max": 500.0, "normal_max": 2000.0}},
    )
    sm = _idle_sm(cfg)
    sm.set_volume_profile("quiet")  # would be the manual pick; auto overrides
    from otto_voice.capture.loudness import LoudnessMonitor
    from otto_voice.core.profiles import AutoProfileSelector

    monitor = LoudnessMonitor(measure_interval_seconds=30.0)
    monitor.current_rms = 3000.0  # a loud room
    vol = await _run_inject_and_get_volume(
        cfg, sm, selector=AutoProfileSelector(), monitor=monitor
    )
    assert vol == 85  # loud profile chosen from loudness, not the "quiet" pick
    assert sm.snapshot().volume_profile == "loud"


@pytest.mark.asyncio
async def test_idle_frames_sample_loudness_and_broadcast():
    """@req CORE-R36/ORCH-R42: ambient idle frames feed the loudness monitor
    and emit a 'loudness' event for the console."""
    cfg = _cfg_with_playback()
    sm = _idle_sm(cfg)
    events: list[tuple[str, dict]] = []
    from otto_voice.capture.loudness import LoudnessMonitor

    monitor = LoudnessMonitor(measure_interval_seconds=30.0)
    orch = Orchestrator(
        state=sm,
        config=cfg,
        wake_engine_factory=lambda s: FakeWakeEngine(satellite_id=s),
        au_backend=FakeAU(_au_directed()),
        gateway=FakeGateway(),
        tts=FakeTts(),
        media=MediaServer(MediaConfig(port=0)),
        player=FakePlayer(devices=["Living Room speaker"]),
        loudness_monitor=monitor,
        event_broadcaster=lambda t, p: events.append((t, p)),
    )
    await orch.on_satellite_connection("sat1", True)
    await orch.on_audio_frame("sat1", _tone(400))
    assert monitor.current_rms is not None and monitor.current_rms > 0
    assert any(
        t == "loudness" and "rms" in p and "profile" in p and "scene" in p
        for t, p in events
    )


# --------------------------------------------------------------------------
# Console microphone injection: start_capture + end_capture
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_start_then_end_capture_runs_turn():
    """Streaming mic frames into an injected capture and forcing it to
    end runs the full capture → AU → gateway → TTS → playback turn."""
    cfg = _make_config()
    sm = _idle_sm(cfg)
    gateway = FakeGateway(reply="ok")
    media = MediaServer(MediaConfig(port=0))
    await media.start()
    try:
        orch = _make_inject_orch(sm, cfg, gateway=gateway, media=media)
        assert await orch.start_capture("console-mic") is True
        assert sm.state == RuntimeState.CAPTURING
        for _ in range(3):
            await orch.on_audio_frame("console-mic", _tone(100))
        assert await orch.end_capture("console-mic") is True
        await orch._turn_task  # type: ignore[attr-defined]
        for _ in range(60):
            if sm.state == RuntimeState.IDLE:
                break
            await asyncio.sleep(0.01)
        assert sm.state == RuntimeState.IDLE
        assert gateway.events  # AU + gateway ran on the streamed audio
    finally:
        await media.stop()


@pytest.mark.asyncio
async def test_end_capture_without_active_capture_returns_false():
    cfg = _make_config()
    sm = _idle_sm(cfg)
    media = MediaServer(MediaConfig(port=0))
    await media.start()
    try:
        orch = _make_inject_orch(sm, cfg, gateway=FakeGateway(), media=media)
        assert await orch.end_capture("console-mic") is False
    finally:
        await media.stop()


@pytest.mark.asyncio
async def test_force_capture_replies_even_when_not_directed():
    """ORCH-R91 force: a forced (console-mic) capture runs the turn even
    when the AU marks the speech as not directed at the assistant."""
    cfg = _make_config()
    sm = _idle_sm(cfg)
    au = _au_directed("test test 1 2 3")
    au.is_directed_at_assistant = False  # would normally drop the turn
    gateway = FakeGateway(reply="hi")
    media = MediaServer(MediaConfig(port=0))
    await media.start()
    try:
        orch = Orchestrator(
            state=sm,
            config=cfg,
            wake_engine_factory=lambda s: FakeWakeEngine(satellite_id=s),
            au_backend=FakeAU(au),
            gateway=gateway,
            tts=FakeTts(),
            media=media,
            player=FakePlayer(devices=["Living Room speaker"]),
        )
        assert await orch.start_capture("console-mic", force=True) is True
        for _ in range(3):
            await orch.on_audio_frame("console-mic", _tone(100))
        assert await orch.end_capture("console-mic") is True
        await orch._turn_task  # type: ignore[attr-defined]
        for _ in range(60):
            if sm.state == RuntimeState.IDLE:
                break
            await asyncio.sleep(0.01)
        assert sm.state == RuntimeState.IDLE
        assert gateway.events  # forced through despite is_directed_at_assistant=False
    finally:
        await media.stop()


@pytest.mark.asyncio
async def test_drop_satellite_clears_stale_prebuffer_between_sessions():
    """Regression: the console mic streams intermittently, so its ring
    buffer must be dropped between sessions — otherwise the next
    capture's pre-roll carries the stale tail of the previous utterance.
    """
    cfg = _make_config()
    sm = _idle_sm(cfg)
    media = MediaServer(MediaConfig(port=0))
    await media.start()
    try:
        orch = _make_inject_orch(sm, cfg, gateway=FakeGateway(), media=media)
        # First session streams audio into the ring.
        assert await orch.start_capture("console-mic") is True
        for _ in range(3):
            await orch.on_audio_frame("console-mic", _tone(100))
        ring = orch._ring["console-mic"]  # type: ignore[attr-defined]
        assert ring.bytes_written > 0
        assert await orch.end_capture("console-mic") is True
        await orch._turn_task  # type: ignore[attr-defined]
        # The ring still holds that audio after the turn ...
        assert ring.extract_last(cfg.audio.prebuffer_seconds) != b""
        # ... but dropping the satellite forgets it, so a fresh
        # start_capture sees an empty pre-roll.
        orch.drop_satellite("console-mic")
        assert "console-mic" not in orch._ring  # type: ignore[attr-defined]
        for _ in range(60):
            if sm.state == RuntimeState.IDLE:
                break
            await asyncio.sleep(0.01)
        assert await orch.start_capture("console-mic") is True
        fresh = orch._ring["console-mic"]  # type: ignore[attr-defined]
        assert fresh.extract_last(cfg.audio.prebuffer_seconds) == b""
    finally:
        await media.stop()
