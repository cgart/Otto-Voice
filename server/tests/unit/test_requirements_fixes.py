"""Tests for the implementation-vs-documentation gap fixes.

Covers: ORCH-R37 (turn task decoupling), degraded-stage refusal
(architecture §7), CORE-R29 (force_idle restart recovery), CORE-R74
(partial /reload merge), CORE-R85 (broadcast_event), the documented
`wake` / `transcript` / `playback` / `error` WS event types, the cast
discovery loop, logging setup (deployment.md §Logs), and the
OTTO_ADVERTISE_ADDRESS knob.
"""
from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

import aiohttp
import pytest

from otto_voice.core.api import ControlApi
from otto_voice.core.config import ConfigStore, RuntimeConfig, deep_merge
from otto_voice.core.state import RuntimeState, StateMachine
from otto_voice.capture.wakeword import FakeWakeEngine
from otto_voice.media_server import MediaConfig, MediaServer
from otto_voice.media_server.playback import FakePlayer
from otto_voice.orchestration.backends.audio_understanding import (
    AudioUnderstanding,
    Background,
)
from otto_voice.orchestration.orchestrator import Orchestrator

from tests.unit.test_orchestrator import (
    FakeAU,
    FakeOpenClaw,
    FakeSignals,
    FakeTts,
    _make_config,
    _silence,
    _tone,
)


def _directed_au() -> FakeAU:
    return FakeAU(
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


async def _make_orch(**overrides):
    """Construct an orchestrator + media server with sane fakes."""
    cfg = _make_config()
    sm = StateMachine()
    sm.transition(RuntimeState.IDLE)
    sm.set_configured(True, degraded=False)
    sm.set_output_device(cfg.playback.default_device)
    media = MediaServer(MediaConfig(port=0))
    await media.start()
    engines: dict[str, FakeWakeEngine] = {}

    def factory(sat_id):
        engines[sat_id] = FakeWakeEngine(satellite_id=sat_id)
        return engines[sat_id]

    kwargs = dict(
        state=sm,
        config=cfg,
        wake_engine_factory=factory,
        au_backend=_directed_au(),
        gateway=FakeOpenClaw(reply="hello there"),
        tts=FakeTts(),
        media=media,
        player=FakePlayer(devices=["Living Room speaker"]),
        signal_sink=FakeSignals(),
    )
    kwargs.update(overrides)
    orch = Orchestrator(**kwargs)
    return orch, sm, media, engines, kwargs


async def _drive_turn(orch, sm, engines) -> None:
    """Trigger a wake and stream audio until the capture seals."""
    runner = asyncio.create_task(orch.run())
    try:
        await orch.on_satellite_connection("sat1", True)
        engines["sat1"].trigger()
        await orch.on_audio_frame("sat1", _tone(200))
        for _ in range(200):
            if sm.state == RuntimeState.CAPTURING:
                break
            await asyncio.sleep(0.01)
        assert sm.state == RuntimeState.CAPTURING
        for _ in range(10):
            await orch.on_audio_frame("sat1", _tone(100))
        await orch.on_audio_frame("sat1", _silence(400))
        # ORCH-R37: the turn runs on its own task; await it.
        await orch.wait_turn()
    finally:
        runner.cancel()
        try:
            await runner
        except asyncio.CancelledError:
            pass


# ---------------------------------------------------------------------------
# ORCH-R37 — turn processing decoupled from the frame path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_turn_runs_on_dedicated_task_and_wait_turn_joins_it():
    """@req ORCH-R37: the sealed capture is processed on a separate
    task; the frame that completed the capture returns immediately."""
    orch, sm, media, engines, kwargs = await _make_orch()
    try:
        await _drive_turn(orch, sm, engines)
        assert sm.state == RuntimeState.IDLE
        assert kwargs["signal_sink"].finished >= 1
        assert kwargs["tts"].calls  # reply was synthesized
    finally:
        await media.stop()


@pytest.mark.asyncio
async def test_unexpected_exception_in_turn_task_recovers_to_idle():
    """@req ORCH-R36/ORCH-R37: a non-backend exception inside the turn
    task is caught, routed ERROR → IDLE, and force_idle_reset fires."""

    class BoomGateway:
        async def submit_voice_event(self, session_key, voice_event, *, budget_ms=12000):
            raise RuntimeError("kaboom")

    events: list[tuple[str, dict]] = []
    orch, sm, media, engines, kwargs = await _make_orch(
        gateway=BoomGateway(),
        event_broadcaster=lambda t, p: events.append((t, p)),
    )
    try:
        await _drive_turn(orch, sm, engines)
        assert sm.state == RuntimeState.IDLE
        assert kwargs["signal_sink"].idle_resets >= 1
        assert ("error", {"code": "INTERNAL", "detail": "kaboom"}) in events
    finally:
        await media.stop()


# ---------------------------------------------------------------------------
# Degraded stage refusal (architecture §7)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_au_unavailable_refuses_turn():
    """Degraded AU (None backend): the stage refuses to run; the turn
    aborts with reason au_unavailable instead of calling a backend."""
    orch, sm, media, engines, kwargs = await _make_orch(au_backend=None)
    try:
        await _drive_turn(orch, sm, engines)
        assert sm.state == RuntimeState.IDLE
        assert "au_unavailable" in kwargs["signal_sink"].errors
        assert not kwargs["tts"].calls
    finally:
        await media.stop()


@pytest.mark.asyncio
async def test_tts_unavailable_refuses_turn():
    """Degraded TTS (None backend): AU + gateway run, then the TTS
    stage refuses with reason tts_unavailable."""
    orch, sm, media, engines, kwargs = await _make_orch(tts=None)
    try:
        await _drive_turn(orch, sm, engines)
        assert sm.state == RuntimeState.IDLE
        assert "tts_unavailable" in kwargs["signal_sink"].errors
        assert kwargs["gateway"].events  # gateway WAS consulted
    finally:
        await media.stop()


# ---------------------------------------------------------------------------
# WS event types: wake / transcript / playback / error (local-control-api.md)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_happy_turn_broadcasts_wake_transcript_and_playback_events():
    events: list[tuple[str, dict]] = []
    orch, sm, media, engines, kwargs = await _make_orch(
        event_broadcaster=lambda t, p: events.append((t, p)),
    )
    try:
        await _drive_turn(orch, sm, engines)
        types = [t for t, _ in events]
        assert "wake" in types
        assert "transcript" in types
        assert ("playback", {"phase": "start"}) in events
        assert ("playback", {"phase": "end"}) in events
        wake_payload = next(p for t, p in events if t == "wake")
        assert wake_payload["phrase"] == "ok_otto"
        transcript_payload = next(p for t, p in events if t == "transcript")
        assert transcript_payload["transcript"] == "hi otto"
        assert transcript_payload["speaker"] == "Alex"
    finally:
        await media.stop()


@pytest.mark.asyncio
async def test_playback_failure_broadcasts_fail_and_error_events():
    events: list[tuple[str, dict]] = []

    class FailingPlayer:
        async def list_devices(self):
            return []

        async def play(self, friendly_name, url, *, content_type, volume, expected_ms=None):
            from otto_voice.media_server.playback import PlaybackResult

            return PlaybackResult(False, "cast unreachable")

    orch, sm, media, engines, kwargs = await _make_orch(
        player=FailingPlayer(),
        event_broadcaster=lambda t, p: events.append((t, p)),
    )
    try:
        await _drive_turn(orch, sm, engines)
        assert sm.state == RuntimeState.IDLE
        assert ("playback", {"phase": "fail"}) in events
        assert any(t == "error" for t, _ in events)
    finally:
        await media.stop()


# ---------------------------------------------------------------------------
# CORE-R29 — StateMachine.force_idle()
# ---------------------------------------------------------------------------


def test_force_idle_recovers_wedged_configured_state():
    """@req CORE-R29: force_idle returns a configured machine to IDLE
    from any mid-turn state, bypassing the transition table."""
    sm = StateMachine()
    sm.set_configured(True)
    sm.transition(RuntimeState.IDLE)
    sm.transition(RuntimeState.WAKE_HIT)
    sm.transition(RuntimeState.CAPTURING)
    sm.transition(RuntimeState.PROCESSING)
    sm.force_idle()
    assert sm.state == RuntimeState.IDLE
    assert sm.conversation_depth == 0


def test_force_idle_unconfigured_stays_unconfigured():
    """@req CORE-R29: an unconfigured machine stays UNCONFIGURED."""
    sm = StateMachine()
    sm.force_idle()
    assert sm.state == RuntimeState.UNCONFIGURED


# ---------------------------------------------------------------------------
# CORE-R74 — partial /reload merge (the HA backend selects depend on it)
# ---------------------------------------------------------------------------


def _full_cfg_dict() -> dict:
    return {
        "gateway": {"base_url": "http://x", "gateway_token": "T", "session_key": "S"},
        "audio_understanding": {"backend": "gemini", "gemini": {"api_key": "K"}},
        "tts": {"backend": "elevenlabs", "elevenlabs": {"api_key": "K", "voice_id": "v"}},
        "playback": {"default_device": "Living Room", "default_profile": "normal"},
        "room": {"id": "lr", "name": "Living Room"},
    }


def test_deep_merge_nested_and_scalar():
    base = {"a": {"b": 1, "c": 2}, "d": [1, 2], "e": "x"}
    out = deep_merge(base, {"a": {"c": 3, "new": 4}, "d": [9], "f": True})
    assert out == {"a": {"b": 1, "c": 3, "new": 4}, "d": [9], "e": "x", "f": True}
    assert base["a"]["c"] == 2  # base untouched


def test_apply_partial_merges_onto_existing(tmp_path: Path):
    store = ConfigStore(tmp_path / "runtime.json")
    store.apply(_full_cfg_dict())
    cfg = store.apply_partial({"tts": {"backend": "piper"}})
    assert cfg.tts.backend == "piper"
    # untouched sections survive the merge
    assert cfg.gateway.gateway_token == "T"
    assert cfg.tts.elevenlabs is not None and cfg.tts.elevenlabs.api_key == "K"


def test_apply_partial_without_base_treats_payload_as_full(tmp_path: Path):
    store = ConfigStore(tmp_path / "runtime.json")
    cfg = store.apply_partial(_full_cfg_dict())
    assert cfg.gateway.session_key == "S"


@pytest.fixture
async def api_server(tmp_path: Path, free_tcp_port):
    state = StateMachine()
    store = ConfigStore(tmp_path / "runtime.json")

    async def on_bootstrap(cfg):
        state.set_configured(True, degraded=False)
        if state.state == RuntimeState.UNCONFIGURED:
            state.transition(RuntimeState.IDLE)

    async def on_restart():
        pass

    async def on_test(text):
        pass

    api = ControlApi(
        host="127.0.0.1",
        port=free_tcp_port(),
        state=state,
        config_store=store,
        on_bootstrap=on_bootstrap,
        on_restart=on_restart,
        on_test_announcement=on_test,
    )
    await api.start()
    yield api, state, store
    await api.stop()


@pytest.mark.asyncio
async def test_partial_reload_switches_backend_like_ha_selects(api_server):
    """@req CORE-R74: the exact payload HA's select entities send must
    merge cleanly instead of failing full-config validation."""
    api, state, store = api_server
    base = f"http://127.0.0.1:{api._port}"  # noqa: SLF001
    async with aiohttp.ClientSession() as s:
        async with s.post(f"{base}/bootstrap", json=_full_cfg_dict()) as r:
            assert r.status == 200
        async with s.post(f"{base}/reload", json={"tts": {"backend": "piper"}}) as r:
            assert r.status == 200
            body = await r.json()
            # CORE-R74: /reload responds with the same shape as /bootstrap
            assert body["accepted"] is True
            assert "configured" in body and "degraded" in body
    assert store.config is not None and store.config.tts.backend == "piper"


@pytest.mark.asyncio
async def test_partial_reload_invalid_merge_returns_400(api_server):
    api, state, store = api_server
    base = f"http://127.0.0.1:{api._port}"  # noqa: SLF001
    async with aiohttp.ClientSession() as s:
        async with s.post(f"{base}/bootstrap", json=_full_cfg_dict()) as r:
            assert r.status == 200
        async with s.post(f"{base}/reload", json={"tts": {"backend": "alien"}}) as r:
            assert r.status == 400
            body = await r.json()
            assert body["error"]["code"] == "INVALID_CONFIG"


# ---------------------------------------------------------------------------
# CORE-R85 — ControlApi.broadcast_event guards
# ---------------------------------------------------------------------------


def _make_api(tmp_path: Path) -> ControlApi:
    return ControlApi(
        host="127.0.0.1",
        port=1,
        state=StateMachine(),
        config_store=ConfigStore(tmp_path / "runtime.json"),
        on_bootstrap=lambda _c: asyncio.sleep(0),
        on_restart=lambda: asyncio.sleep(0),
        on_test_announcement=lambda _t: asyncio.sleep(0),
    )


def test_broadcast_event_with_non_running_loop_is_noop(tmp_path: Path):
    """@req CORE-R85: broadcast_event without a running loop is a no-op."""
    api = _make_api(tmp_path)
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        api.broadcast_event("error", {"code": "X", "detail": ""})
    finally:
        asyncio.set_event_loop(None)
        loop.close()


def test_on_state_change_with_non_running_loop_is_noop(tmp_path: Path):
    api = _make_api(tmp_path)
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        api._on_state_change(StateMachine().snapshot())  # noqa: SLF001
    finally:
        asyncio.set_event_loop(None)
        loop.close()


# ---------------------------------------------------------------------------
# main.App — restart recovery, discovery loop, advertise address, logging
# ---------------------------------------------------------------------------


def _set_env(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("OTTO_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("OTTO_INGEST_PORT", "0")
    monkeypatch.setenv("OTTO_CONTROL_PORT", "0")
    monkeypatch.setenv("OTTO_MEDIA_PORT", "0")
    monkeypatch.delenv("OTTO_ESPHOME_HOST", raising=False)
    monkeypatch.delenv("OTTO_ADVERTISE_ADDRESS", raising=False)


async def _cancel(task):
    if task is None:
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


@pytest.mark.asyncio
async def test_restart_recovers_wedged_state(monkeypatch, tmp_path):
    """@req CORE-R75/CORE-R29: /control/restart recovers a server
    wedged mid-turn (drivers table: api.py drives `* → IDLE`)."""
    _set_env(monkeypatch, tmp_path)
    from otto_voice.main import App

    app = App()
    app.config_store.apply(_full_cfg_dict())
    await app._on_bootstrap(app.config_store.config)  # noqa: SLF001
    first_task = app._orch_task  # noqa: SLF001
    # Wedge the state machine mid-turn.
    app.state.transition(RuntimeState.WAKE_HIT)
    app.state.transition(RuntimeState.CAPTURING)
    app.state.transition(RuntimeState.PROCESSING)
    await app._on_restart()  # noqa: SLF001
    assert app.state.state == RuntimeState.IDLE
    assert app._orch_task is not first_task  # noqa: SLF001
    await _cancel(first_task)
    await _cancel(app._orch_task)  # noqa: SLF001


@pytest.mark.asyncio
async def test_restart_without_persisted_config_stays_unconfigured(monkeypatch, tmp_path):
    _set_env(monkeypatch, tmp_path)
    from otto_voice.main import App

    app = App()
    await app._on_restart()  # noqa: SLF001
    assert app.state.state == RuntimeState.UNCONFIGURED


@pytest.mark.asyncio
async def test_discover_loop_populates_state(monkeypatch, tmp_path):
    """Architecture §3: the periodic rescan feeds /state.discovered_devices."""
    _set_env(monkeypatch, tmp_path)
    from otto_voice.main import App

    app = App()
    app.player = FakePlayer(devices=["Kitchen display"])
    app.discover_interval_seconds = 0.01
    task = asyncio.create_task(app._discover_loop())  # noqa: SLF001
    for _ in range(200):
        if app.state.snapshot().discovered_devices:
            break
        await asyncio.sleep(0.01)
    await _cancel(task)
    assert app.state.snapshot().discovered_devices == ["Kitchen display"]


@pytest.mark.asyncio
async def test_discover_loop_swallows_player_errors(monkeypatch, tmp_path):
    _set_env(monkeypatch, tmp_path)
    from otto_voice.main import App

    class BoomPlayer:
        async def list_devices(self):
            raise ValueError("no zeroconf")

    app = App()
    app.player = BoomPlayer()
    app.discover_interval_seconds = 0.01
    task = asyncio.create_task(app._discover_loop())  # noqa: SLF001
    await asyncio.sleep(0.05)
    assert not task.done()  # loop survived the failure
    await _cancel(task)


@pytest.mark.asyncio
async def test_advertise_address_env_overrides_autodetect(monkeypatch, tmp_path):
    """deployment.md §Bridge mode: OTTO_ADVERTISE_ADDRESS pins the URL
    host that cast devices fetch clips from."""
    _set_env(monkeypatch, tmp_path)
    monkeypatch.setenv("OTTO_ADVERTISE_ADDRESS", "192.0.2.10")
    from otto_voice.main import App

    app = App()
    assert app.media.advertise_address == "192.0.2.10"


# ---------------------------------------------------------------------------
# Logging setup (deployment.md §Logs)
# ---------------------------------------------------------------------------


@pytest.fixture
def _clean_root_handlers():
    root = logging.getLogger()
    before = list(root.handlers)
    yield
    for h in root.handlers[:]:
        if h not in before:
            root.removeHandler(h)
            h.close()


def test_setup_logging_writes_rotating_jsonl(monkeypatch, tmp_path, _clean_root_handlers):
    monkeypatch.setenv("OTTO_LOGS_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("OTTO_LOG_LEVEL", "INFO")
    monkeypatch.setenv("OTTO_DEBUG", "0")
    from otto_voice.main import setup_logging

    setup_logging()
    logging.getLogger("otto-test").warning("hello %s", "log")
    for h in logging.getLogger().handlers:
        h.flush()
    out = (tmp_path / "logs" / "otto-voice.jsonl").read_text().strip().splitlines()
    entry = json.loads(out[-1])
    assert entry["message"] == "hello log"
    assert entry["level"] == "WARNING"


def test_setup_logging_debug_env_forces_debug(monkeypatch, tmp_path, _clean_root_handlers):
    monkeypatch.delenv("OTTO_LOGS_DIR", raising=False)
    monkeypatch.setenv("OTTO_LOG_LEVEL", "WARNING")
    monkeypatch.setenv("OTTO_DEBUG", "1")
    from otto_voice.main import setup_logging

    setup_logging()
    assert logging.getLogger().getEffectiveLevel() == logging.DEBUG


def test_setup_logging_unwritable_dir_disables_file_logging(monkeypatch, tmp_path, _clean_root_handlers):
    blocker = tmp_path / "not_a_dir"
    blocker.write_text("file in the way")
    monkeypatch.setenv("OTTO_LOGS_DIR", str(blocker))
    monkeypatch.setenv("OTTO_DEBUG", "0")
    monkeypatch.setenv("OTTO_LOG_LEVEL", "INFO")
    from otto_voice.main import setup_logging

    setup_logging()  # must not raise


def test_json_line_formatter_includes_exception_info():
    from otto_voice.main import _JsonLineFormatter

    fmt = _JsonLineFormatter()
    try:
        raise ValueError("boom")
    except ValueError:
        import sys

        record = logging.LogRecord(
            "n", logging.ERROR, __file__, 1, "failed", None, sys.exc_info()
        )
    entry = json.loads(fmt.format(record))
    assert entry["message"] == "failed"
    assert "ValueError: boom" in entry["exc"]
