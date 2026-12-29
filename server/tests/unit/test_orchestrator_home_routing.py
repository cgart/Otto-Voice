"""Tests for the optional home-routing stage in the orchestrator."""
from __future__ import annotations

import asyncio
import logging
import math
import struct
import time
from datetime import datetime, timezone

import pytest

from otto_voice.capture.wakeword import FakeWakeEngine
from otto_voice.core.config import RuntimeConfig
from otto_voice.core.state import RuntimeState, StateMachine
from otto_voice.media_server import MediaConfig, MediaServer
from otto_voice.media_server.backends.tts import TtsRequest, TtsResult
from otto_voice.media_server.playback import FakePlayer
from otto_voice.orchestration.backends.audio_understanding import (
    AudioClip,
    AudioUnderstanding,
    Background,
)
from otto_voice.orchestration.backends.gateway import (
    GatewayError,
    GatewayReply,
    GatewayTimeout,
    VoiceEvent,
)
from otto_voice.orchestration.backends.home_agent import HomeAgentConnector
from otto_voice.core.prompt import format_history_block
from otto_voice.orchestration.orchestrator import Orchestrator


def _cfg(enabled: bool = False, base_url: str | None = None) -> RuntimeConfig:
    payload = {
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
        "home_routing": {
            "enabled": enabled,
            "base_url": base_url,
            "model": "hermes-agent",
            "timeout_ms": 15000,
            "session_prefix": "voice-home-",
            "session_idle_s": 7000,
            "history_turns": 4,
            "followup_window_s": 600,
            "persona": "You are the home helper.",
            "pass_token": "PASS",
        },
    }
    return RuntimeConfig.model_validate(payload)


class FakeAU:
    name = "fake-au"

    def __init__(self, output: AudioUnderstanding) -> None:
        self.output = output
        self.calls: list[tuple[AudioClip, str | None]] = []

    async def understand(
        self,
        clip: AudioClip,
        *,
        budget_ms: int = 8000,
        effective_prompt: str | None = None,
    ):
        self.calls.append((clip, effective_prompt))
        return self.output


class FakeGateway:
    def __init__(self, reply: str | Exception = "main reply") -> None:
        self.reply = reply
        self.events: list[VoiceEvent] = []

    async def submit_voice_event(self, session_key, voice_event, *, budget_ms=12000):
        self.events.append(voice_event)
        if isinstance(self.reply, Exception):
            raise self.reply
        return GatewayReply(text=self.reply, conversation_continue=False)


class FakeHomeAgent:
    def __init__(self, reply: str | Exception = "home reply") -> None:
        self.reply = reply
        self.calls: list[AudioUnderstanding] = []
        self.submit_returned: list[GatewayReply] = []

    async def submit(
        self,
        transcript: str,
        au: AudioUnderstanding,
        *,
        budget_ms: int | None = None,
    ):
        self.calls.append(au)
        if isinstance(self.reply, Exception):
            raise self.reply
        reply = GatewayReply(text=self.reply, conversation_continue=False)
        self.submit_returned.append(reply)
        return reply


class FakeTts:
    name = "fake-tts"

    def __init__(self) -> None:
        self.calls: list[TtsRequest] = []

    async def synthesize(self, req: TtsRequest, *, budget_ms: int = 8000) -> TtsResult:
        self.calls.append(req)
        return TtsResult(audio=b"\xff", mime="audio/mpeg")


def _tone(ms: int, sr: int = 16000) -> bytes:
    n = int(sr * ms / 1000)
    out = bytearray()
    for i in range(n):
        v = int(8000 * math.sin(2 * math.pi * 440 * i / sr))
        out += struct.pack("<h", v)
    return bytes(out)


def _silence(ms: int, sr: int = 16000) -> bytes:
    return b"\x00\x00" * int(sr * ms / 1000)


async def _orch_factory(*, au=None, home=None, gw=None, tts=None, state=None):
    cfg = _cfg(enabled=home is not None)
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
            wake_engine_factory=lambda s: FakeWakeEngine(satellite_id=s),
            au_backend=au or FakeAU(_au_directed("hello")),
            gateway=gw or FakeGateway(),
            tts=tts or FakeTts(),
            media=media,
            player=FakePlayer(devices=["Living Room speaker"]),
            home_agent=home,
        ),
        media,
        state,
    )


def _au_directed(text: str = "hello", route: str | None = "main") -> AudioUnderstanding:
    return AudioUnderstanding(
        speaker="Alex",
        heard=text,
        tone="casual",
        background=Background(type="quiet"),
        actions=[],
        scene="kitchen",
        is_intelligible_speech=True,
        is_directed_at_assistant=True,
        route=route,
    )


@pytest.mark.asyncio
async def test_disabled_path_uses_gateway_no_home_call():
    cfg = _cfg(enabled=False)
    sm = StateMachine()
    sm.transition(RuntimeState.IDLE)
    sm.set_configured(True, degraded=False)
    sm.set_output_device(cfg.playback.default_device)

    au = FakeAU(_au_directed("hello", route="home"))
    gw = FakeGateway("hi there")
    tts = FakeTts()
    media = MediaServer(MediaConfig(port=0))
    await media.start()
    try:
        orch = Orchestrator(
            state=sm,
            config=cfg,
            wake_engine_factory=lambda s: FakeWakeEngine(satellite_id=s),
            au_backend=au,
            gateway=gw,
            tts=tts,
            media=media,
            player=FakePlayer(devices=["Living Room speaker"]),
            home_agent=None,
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
        for _ in range(5):
            await orch.on_audio_frame("sat1", _tone(100))
        await orch.on_audio_frame("sat1", _silence(400))
        for _ in range(60):
            if sm.state == RuntimeState.IDLE:
                break
            await asyncio.sleep(0.05)

        assert gw.events, "gateway should be called when home routing is disabled"
        assert "Recent voice turns" in au.calls[0][1], "default prompt still contains routing section"
        assert tts.calls
        runner.cancel()
        try:
            await runner
        except asyncio.CancelledError:
            pass
    finally:
        await media.stop()


@pytest.mark.asyncio
async def test_home_route_uses_home_agent_not_gateway():
    au = FakeAU(_au_directed("turn on the lights", route="home"))
    home = FakeHomeAgent("the light is on")
    gw = FakeGateway("should not be used")
    tts = FakeTts()
    orch, media, state = await _orch_factory(au=au, home=home, gw=gw, tts=tts)
    try:
        runner = asyncio.create_task(orch.run())
        await orch.on_satellite_connection("sat1", True)
        engine = next(iter(orch._wake.values()))
        engine.trigger()
        await orch.on_audio_frame("sat1", _tone(200))
        for _ in range(40):
            if state.state == RuntimeState.CAPTURING:
                break
            await asyncio.sleep(0.01)
        for _ in range(5):
            await orch.on_audio_frame("sat1", _tone(100))
        await orch.on_audio_frame("sat1", _silence(400))
        for _ in range(60):
            if state.state == RuntimeState.IDLE:
                break
            await asyncio.sleep(0.05)

        assert home.calls, "home agent should be called for route=home"
        assert not gw.events, "main gateway should not be called"
        assert "Recent voice turns" in au.calls[0][1], "routing section present in prompt"
        assert tts.calls
        assert tts.calls[0].text == "the light is on"
        runner.cancel()
        try:
            await runner
        except asyncio.CancelledError:
            pass
    finally:
        await media.stop()


@pytest.mark.asyncio
async def test_home_pass_reply_falls_back_to_gateway():
    au = FakeAU(_au_directed("what is the weather", route="home"))
    home = FakeHomeAgent("PASS")
    gw = FakeGateway("mostly sunny")
    tts = FakeTts()
    orch, media, state = await _orch_factory(au=au, home=home, gw=gw, tts=tts)
    try:
        runner = asyncio.create_task(orch.run())
        await orch.on_satellite_connection("sat1", True)
        engine = next(iter(orch._wake.values()))
        engine.trigger()
        await orch.on_audio_frame("sat1", _tone(200))
        for _ in range(40):
            if state.state == RuntimeState.CAPTURING:
                break
            await asyncio.sleep(0.01)
        for _ in range(5):
            await orch.on_audio_frame("sat1", _tone(100))
        await orch.on_audio_frame("sat1", _silence(400))
        for _ in range(60):
            if state.state == RuntimeState.IDLE:
                break
            await asyncio.sleep(0.05)

        assert home.calls, "home agent should be tried"
        assert gw.events, "gateway should be used after PASS"
        assert tts.calls[0].text == "mostly sunny"
        runner.cancel()
        try:
            await runner
        except asyncio.CancelledError:
            pass
    finally:
        await media.stop()


@pytest.mark.asyncio
async def test_home_error_falls_back_to_gateway():
    au = FakeAU(_au_directed("lights on", route="home"))
    home = FakeHomeAgent(GatewayError("HTTP_500", "boom"))
    gw = FakeGateway("fallback reply")
    tts = FakeTts()
    orch, media, state = await _orch_factory(au=au, home=home, gw=gw, tts=tts)
    try:
        runner = asyncio.create_task(orch.run())
        await orch.on_satellite_connection("sat1", True)
        engine = next(iter(orch._wake.values()))
        engine.trigger()
        await orch.on_audio_frame("sat1", _tone(200))
        for _ in range(40):
            if state.state == RuntimeState.CAPTURING:
                break
            await asyncio.sleep(0.01)
        for _ in range(5):
            await orch.on_audio_frame("sat1", _tone(100))
        await orch.on_audio_frame("sat1", _silence(400))
        for _ in range(60):
            if state.state == RuntimeState.IDLE:
                break
            await asyncio.sleep(0.05)

        assert home.calls, "home agent should be tried"
        assert gw.events, "gateway should be fallback after error"
        assert tts.calls[0].text == "fallback reply"
        runner.cancel()
        try:
            await runner
        except asyncio.CancelledError:
            pass
    finally:
        await media.stop()


@pytest.mark.asyncio
async def test_home_timeout_falls_back_to_gateway():
    au = FakeAU(_au_directed("lights on", route="home"))
    home = FakeHomeAgent(GatewayTimeout("too slow"))
    gw = FakeGateway("timeout fallback")
    tts = FakeTts()
    orch, media, state = await _orch_factory(au=au, home=home, gw=gw, tts=tts)
    try:
        runner = asyncio.create_task(orch.run())
        await orch.on_satellite_connection("sat1", True)
        engine = next(iter(orch._wake.values()))
        engine.trigger()
        await orch.on_audio_frame("sat1", _tone(200))
        for _ in range(40):
            if state.state == RuntimeState.CAPTURING:
                break
            await asyncio.sleep(0.01)
        for _ in range(5):
            await orch.on_audio_frame("sat1", _tone(100))
        await orch.on_audio_frame("sat1", _silence(400))
        for _ in range(60):
            if state.state == RuntimeState.IDLE:
                break
            await asyncio.sleep(0.05)

        assert home.calls
        assert gw.events
        runner.cancel()
        try:
            await runner
        except asyncio.CancelledError:
            pass
    finally:
        await media.stop()


@pytest.mark.asyncio
async def test_addendum_contains_only_recent_turns(monkeypatch):
    import time as time_mod

    # Build an orchestrator with a pre-seeded history and inspect the addendum.
    cfg = _cfg(enabled=True)
    sm = StateMachine()
    sm.transition(RuntimeState.IDLE)
    sm.set_configured(True, degraded=False)
    sm.set_output_device(cfg.playback.default_device)
    media = MediaServer(MediaConfig(port=0))
    await media.start()
    try:
        orch = Orchestrator(
            state=sm,
            config=cfg,
            wake_engine_factory=lambda s: FakeWakeEngine(satellite_id=s),
            au_backend=FakeAU(_au_directed("follow-up")),
            gateway=FakeGateway(),
            tts=FakeTts(),
            media=media,
            player=FakePlayer(devices=["Living Room speaker"]),
            home_agent=HomeAgentConnector(
                base_url="https://home.example.lan",
                api_key="k",
                persona="p",
            ),
        )
        now = time.monotonic()
        # Seed history: one recent home turn, one stale main turn.
        orch._turn_history.append((now - 10, "first lights on", "home", "done"))
        orch._turn_history.append((now - 900, "old news", "main", "ok"))
        preview = orch.effective_prompt_preview()
        assert "first lights on" in preview
        assert "route: home" in preview
        assert "old news" not in preview
        # history_turns limits to 4 here; smaller verifies still works.
        runner = asyncio.create_task(orch.run())
        runner.cancel()
        try:
            await runner
        except asyncio.CancelledError:
            pass
    finally:
        await media.stop()


@pytest.mark.asyncio
async def test_active_route_main_uses_gateway_and_addendum_present():
    au = FakeAU(_au_directed("who won the game", route="main"))
    home = FakeHomeAgent("should not be used")
    gw = FakeGateway("team won")
    tts = FakeTts()
    orch, media, state = await _orch_factory(au=au, home=home, gw=gw, tts=tts)
    try:
        runner = asyncio.create_task(orch.run())
        await orch.on_satellite_connection("sat1", True)
        engine = next(iter(orch._wake.values()))
        engine.trigger()
        await orch.on_audio_frame("sat1", _tone(200))
        for _ in range(40):
            if state.state == RuntimeState.CAPTURING:
                break
            await asyncio.sleep(0.01)
        for _ in range(5):
            await orch.on_audio_frame("sat1", _tone(100))
        await orch.on_audio_frame("sat1", _silence(400))
        for _ in range(60):
            if state.state == RuntimeState.IDLE:
                break
            await asyncio.sleep(0.05)

        assert not home.calls, "home agent should not be called for route=main"
        assert gw.events
        assert "Recent voice turns" in au.calls[0][1], "routing section still present in prompt"
        runner.cancel()
        try:
            await runner
        except asyncio.CancelledError:
            pass
    finally:
        await media.stop()


def test_build_home_agent_disabled_returns_none(monkeypatch):
    from otto_voice.main import _build_home_agent

    cfg = _cfg(enabled=False)
    assert _build_home_agent(cfg) is None


def test_build_home_agent_missing_key_logs_warning(monkeypatch, caplog):
    from otto_voice.main import _build_home_agent

    monkeypatch.delenv("OTTO_HOME_AGENT_KEY", raising=False)
    cfg = _cfg(enabled=True, base_url="https://home.example.lan")
    with caplog.at_level(logging.WARNING, logger="otto_voice.main"):
        agent = _build_home_agent(cfg)
    assert agent is None
    assert "OTTO_HOME_AGENT_KEY missing" in caplog.text


def test_build_home_agent_missing_base_url_logs_warning(monkeypatch, caplog):
    from otto_voice.main import _build_home_agent

    monkeypatch.setenv("OTTO_HOME_AGENT_KEY", "k")
    cfg = _cfg(enabled=True, base_url=None)
    with caplog.at_level(logging.WARNING, logger="otto_voice.main"):
        agent = _build_home_agent(cfg)
    assert agent is None
    assert "OTTO_HOME_AGENT_KEY missing" in caplog.text


@pytest.mark.asyncio
async def test_followup_after_home_ignores_au_route_and_uses_home(monkeypatch):
    """A conversation follow-up after a home-routed turn stays on the
    home agent even if the AU returns 'main'."""
    home = FakeHomeAgent("locking the doors")
    gw = FakeGateway("should not be used")
    au = FakeAU(_au_directed("and the back door", route="main"))
    orch, media, _state = await _orch_factory(au=au, home=home, gw=gw)
    try:
        orch._turn_history.append(
            (time.monotonic() - 5, "lock the front door", "home", "locking front")
        )
        responded: list[str] = []

        async def _fake_respond(reply, au, *, satellite_id, allow_followup=True):
            responded.append(reply.text)

        monkeypatch.setattr(orch, "_respond", _fake_respond)
        await orch._process_understanding(
            au.output,
            satellite_id="sat1",
            captured_at=datetime.now(timezone.utc),
            is_followup=True,
        )
        assert home.calls, "home agent should be used for follow-up after home"
        assert not gw.events, "main gateway should not be used"
        assert responded == ["locking the doors"]
    finally:
        await media.stop()


@pytest.mark.asyncio
async def test_followup_after_main_ignores_au_route_and_uses_main(monkeypatch):
    """A conversation follow-up after a main-routed turn stays on the
    main gateway even if the AU returns 'home'."""
    home = FakeHomeAgent("should not be used")
    gw = FakeGateway("checking that")
    au = FakeAU(_au_directed("and the weather", route="home"))
    orch, media, _state = await _orch_factory(au=au, home=home, gw=gw)
    try:
        orch._turn_history.append(
            (time.monotonic() - 5, "what's the weather", "main", "sunny")
        )
        responded: list[str] = []

        async def _fake_respond(reply, au, *, satellite_id, allow_followup=True):
            responded.append(reply.text)

        monkeypatch.setattr(orch, "_respond", _fake_respond)
        await orch._process_understanding(
            au.output,
            satellite_id="sat1",
            captured_at=datetime.now(timezone.utc),
            is_followup=True,
        )
        assert not home.calls, "home agent should not be used for follow-up after main"
        assert gw.events, "main gateway should be used"
        assert responded == ["checking that"]
    finally:
        await media.stop()


@pytest.mark.asyncio
async def test_history_block_includes_assistant_reply_text():
    """The formatted history lists the assistant reply snippet for each turn."""
    orch, media, _state = await _orch_factory(home=FakeHomeAgent("x"))
    try:
        orch._turn_history.append(
            (time.monotonic() - 5, "lights on", "home", "the lights are on now")
        )
        block = format_history_block(orch._build_history_entries())
        assert 'user "lights on"' in block
        assert 'assistant "the lights are on now"' in block
        assert "route: home" in block
    finally:
        await media.stop()


@pytest.mark.asyncio
async def test_reply_text_truncated_in_history():
    """Assistant replies longer than 200 chars are truncated in the
    history used for the prompt."""
    orch, media, _state = await _orch_factory(home=FakeHomeAgent("x"))
    try:
        long_reply = "x" * 300
        orch._turn_history.append((time.monotonic() - 5, "hi", "main", long_reply))
        block = format_history_block(orch._build_history_entries())
        assert "x" * 200 in block
        assert "x" * 201 not in block
    finally:
        await media.stop()
