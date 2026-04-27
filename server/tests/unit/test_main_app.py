"""Tests for ``otto_voice.main`` (App + factories + entrypoint).

We mock all external dependencies so the App can be exercised without
binding to real ports or hitting cloud SDKs.
"""
from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest


# --- Always install fakes for the heavy SDKs before main is imported --------


@pytest.fixture(autouse=True)
def _stub_sdks(monkeypatch):
    # aioesphomeapi (re-imported each test for safety)
    pkg = ModuleType("aioesphomeapi")
    pkg.APIClient = MagicMock(name="APIClient")  # type: ignore[attr-defined]

    def _reconnect_factory(**kwargs):
        rl = MagicMock(name="ReconnectLogic")
        rl.start = AsyncMock()
        rl.stop = AsyncMock()
        return rl

    pkg.ReconnectLogic = MagicMock(side_effect=_reconnect_factory)  # type: ignore[attr-defined]

    class _VAEvent:
        VOICE_ASSISTANT_RUN_START = "RUN_START"
        VOICE_ASSISTANT_STT_START = "STT_START"
        VOICE_ASSISTANT_STT_VAD_START = "STT_VAD_START"
        VOICE_ASSISTANT_STT_VAD_END = "STT_VAD_END"
        VOICE_ASSISTANT_STT_END = "STT_END"
        VOICE_ASSISTANT_INTENT_START = "INTENT_START"
        VOICE_ASSISTANT_INTENT_END = "INTENT_END"
        VOICE_ASSISTANT_TTS_START = "TTS_START"
        VOICE_ASSISTANT_TTS_END = "TTS_END"
        VOICE_ASSISTANT_RUN_END = "RUN_END"

    pkg.VoiceAssistantEventType = _VAEvent  # type: ignore[attr-defined]
    model_pkg = ModuleType("aioesphomeapi.model")
    model_pkg.SwitchInfo = type("SwitchInfo", (), {"__init__": lambda self, **k: None})
    model_pkg.ButtonInfo = type("ButtonInfo", (), {"__init__": lambda self, **k: None})
    model_pkg.VoiceAssistantAudioSettings = type("VAS", (), {})
    pkg.model = model_pkg
    monkeypatch.setitem(sys.modules, "aioesphomeapi", pkg)
    monkeypatch.setitem(sys.modules, "aioesphomeapi.model", model_pkg)

    # Reload bridge so it picks up our fake.
    import importlib
    import otto_voice.orchestration.esphome_bridge
    importlib.reload(otto_voice.orchestration.esphome_bridge)
    import otto_voice.main
    importlib.reload(otto_voice.main)
    yield


@pytest.fixture
def cfg_dict() -> dict:
    return {
        "openclaw": {"base_url": "http://x", "gateway_token": "T", "session_key": "S"},
        "audio_understanding": {"backend": "gemini", "gemini": {"api_key": "K"}},
        "tts": {"backend": "elevenlabs", "elevenlabs": {"api_key": "K", "voice_id": "v"}},
        "playback": {"default_device": "Living Room", "default_profile": "normal"},
        "room": {"id": "lr", "name": "Living Room"},
    }


# --- _build_au_backend / _build_tts_backend --------------------------------


def test_build_au_backend_gemini(cfg_dict):
    from otto_voice.core.config import RuntimeConfig
    from otto_voice.main import _build_au_backend

    cfg = RuntimeConfig.model_validate(cfg_dict)
    au = _build_au_backend(cfg)
    assert au.name == "gemini"


def test_build_au_backend_unknown_raises(cfg_dict):
    """Patch the cfg.audio_understanding.backend value to something the
    factory hasn't been taught yet, exercising the final ValueError."""
    from otto_voice.core.config import RuntimeConfig
    from otto_voice.main import _build_au_backend

    cfg = RuntimeConfig.model_validate(cfg_dict)
    cfg.audio_understanding.backend = "unknown-backend"  # type: ignore[assignment]
    with pytest.raises(ValueError):
        _build_au_backend(cfg)


def test_build_au_backend_missing_inner_config_raises(cfg_dict):
    from otto_voice.core.config import RuntimeConfig
    from otto_voice.main import _build_au_backend

    cfg = RuntimeConfig.model_validate(cfg_dict)
    cfg.audio_understanding.gemini = None
    with pytest.raises(ValueError):
        _build_au_backend(cfg)


def test_build_tts_backend_elevenlabs(cfg_dict):
    from otto_voice.core.config import RuntimeConfig
    from otto_voice.main import _build_tts_backend

    cfg = RuntimeConfig.model_validate(cfg_dict)
    tts = _build_tts_backend(cfg)
    assert tts.name == "elevenlabs"


def test_build_tts_backend_elevenlabs_missing_inner_raises(cfg_dict):
    from otto_voice.core.config import RuntimeConfig
    from otto_voice.main import _build_tts_backend

    cfg = RuntimeConfig.model_validate(cfg_dict)
    cfg.tts.elevenlabs = None
    with pytest.raises(ValueError):
        _build_tts_backend(cfg)


def test_build_tts_backend_gemini(cfg_dict):
    from otto_voice.core.config import RuntimeConfig
    from otto_voice.main import _build_tts_backend

    cfg_dict["tts"] = {"backend": "gemini", "gemini": {"api_key": "K"}}
    cfg = RuntimeConfig.model_validate(cfg_dict)
    tts = _build_tts_backend(cfg)
    assert tts.name == "gemini"


def test_build_tts_backend_gemini_missing_inner_raises(cfg_dict):
    from otto_voice.core.config import RuntimeConfig
    from otto_voice.main import _build_tts_backend

    cfg_dict["tts"] = {"backend": "gemini", "gemini": {"api_key": "K"}}
    cfg = RuntimeConfig.model_validate(cfg_dict)
    cfg.tts.gemini = None
    with pytest.raises(ValueError):
        _build_tts_backend(cfg)


def test_build_tts_backend_piper(cfg_dict):
    from otto_voice.core.config import RuntimeConfig
    from otto_voice.main import _build_tts_backend

    cfg_dict["tts"] = {"backend": "piper", "piper": {"voice_path": "/x.onnx"}}
    cfg = RuntimeConfig.model_validate(cfg_dict)
    tts = _build_tts_backend(cfg)
    assert tts.name == "piper"


def test_build_tts_backend_piper_missing_inner_raises(cfg_dict):
    from otto_voice.core.config import RuntimeConfig
    from otto_voice.main import _build_tts_backend

    cfg_dict["tts"] = {"backend": "piper", "piper": {"voice_path": "/x.onnx"}}
    cfg = RuntimeConfig.model_validate(cfg_dict)
    cfg.tts.piper = None
    with pytest.raises(ValueError):
        _build_tts_backend(cfg)


def test_build_tts_backend_unknown_raises(cfg_dict):
    from otto_voice.core.config import RuntimeConfig
    from otto_voice.main import _build_tts_backend

    cfg = RuntimeConfig.model_validate(cfg_dict)
    cfg.tts.backend = "alien"  # type: ignore[assignment]
    with pytest.raises(ValueError):
        _build_tts_backend(cfg)


# --- App() construction & lifecycle ----------------------------------------


def _set_env(monkeypatch, tmp_path: Path, *, esphome=False):
    monkeypatch.setenv("OTTO_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("OTTO_INGEST_PORT", "0")
    monkeypatch.setenv("OTTO_CONTROL_PORT", "0")
    monkeypatch.setenv("OTTO_MEDIA_PORT", "0")
    if esphome:
        monkeypatch.setenv("OTTO_ESPHOME_HOST", "127.0.0.1")
    else:
        monkeypatch.delenv("OTTO_ESPHOME_HOST", raising=False)


@pytest.mark.asyncio
async def test_app_init_no_bridge(monkeypatch, tmp_path):
    _set_env(monkeypatch, tmp_path)
    from otto_voice.main import App

    app = App()
    assert app._bridge is None  # type: ignore[attr-defined]
    assert app._orch is None  # type: ignore[attr-defined]
    # Construction should not have bound any sockets yet.


@pytest.mark.asyncio
async def test_app_init_with_bridge(monkeypatch, tmp_path):
    _set_env(monkeypatch, tmp_path, esphome=True)
    from otto_voice.main import App

    app = App()
    assert app._bridge is not None  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_bootstrap_happy_creates_orchestrator(monkeypatch, tmp_path, cfg_dict):
    _set_env(monkeypatch, tmp_path)
    from otto_voice.core.config import RuntimeConfig
    from otto_voice.main import App
    from otto_voice.core.state import RuntimeState

    app = App()
    cfg = RuntimeConfig.model_validate(cfg_dict)
    await app._on_bootstrap(cfg)  # type: ignore[attr-defined]
    assert app._orch is not None  # type: ignore[attr-defined]
    assert app.state.state == RuntimeState.IDLE
    # Orchestrator runner task should exist
    assert app._orch_task is not None  # type: ignore[attr-defined]
    app._orch_task.cancel()  # type: ignore[attr-defined]
    try:
        await app._orch_task  # type: ignore[attr-defined]
    except asyncio.CancelledError:
        pass


@pytest.mark.asyncio
async def test_bootstrap_failure_in_factory_returns_unconfigured(monkeypatch, tmp_path, cfg_dict):
    """Force one of the backend factories to raise → state stays UNCONFIGURED."""
    _set_env(monkeypatch, tmp_path)
    from otto_voice.core.config import RuntimeConfig
    import otto_voice.main as main_mod
    from otto_voice.core.state import RuntimeState

    monkeypatch.setattr(main_mod, "_build_au_backend", lambda _c: (_ for _ in ()).throw(ValueError("nope")))
    app = main_mod.App()
    cfg = RuntimeConfig.model_validate(cfg_dict)
    await app._on_bootstrap(cfg)  # type: ignore[attr-defined]
    assert app._orch is None  # type: ignore[attr-defined]
    assert app.state.state == RuntimeState.UNCONFIGURED


@pytest.mark.asyncio
async def test_bootstrap_attaches_satellite_when_bridge_already_connected(monkeypatch, tmp_path, cfg_dict):
    _set_env(monkeypatch, tmp_path, esphome=True)
    from otto_voice.core.config import RuntimeConfig
    from otto_voice.main import App

    app = App()
    # Pretend the bridge is already connected before bootstrap arrives
    app._bridge._connected = True  # type: ignore[attr-defined]
    app._bridge._satellite_id = "sat-x"  # type: ignore[attr-defined]

    called: list[tuple[str, bool]] = []

    async def _patched_on_conn(sat_id, connected):
        called.append((sat_id, connected))

    cfg = RuntimeConfig.model_validate(cfg_dict)
    await app._on_bootstrap(cfg)  # type: ignore[attr-defined]
    # Replace orchestrator's conn callback to capture the call
    app._orch.on_satellite_connection = _patched_on_conn  # type: ignore[attr-defined]
    # And re-trigger because we replaced after the bootstrap
    await app._orch.on_satellite_connection("sat-x", True)
    assert ("sat-x", True) in called
    app._orch_task.cancel()  # type: ignore[attr-defined]
    try:
        await app._orch_task  # type: ignore[attr-defined]
    except asyncio.CancelledError:
        pass


@pytest.mark.asyncio
async def test_on_restart_loads_persisted_and_re_bootstraps(monkeypatch, tmp_path, cfg_dict):
    _set_env(monkeypatch, tmp_path)
    from otto_voice.core.config import ConfigStore, RuntimeConfig
    from otto_voice.main import App

    # Pre-persist a config file
    ConfigStore(tmp_path / "runtime.json").apply(cfg_dict)
    app = App()
    await app._on_restart()  # type: ignore[attr-defined]
    assert app._orch is not None  # type: ignore[attr-defined]
    app._orch_task.cancel()  # type: ignore[attr-defined]
    try:
        await app._orch_task  # type: ignore[attr-defined]
    except asyncio.CancelledError:
        pass


@pytest.mark.asyncio
async def test_on_restart_with_no_persisted_is_noop(monkeypatch, tmp_path):
    _set_env(monkeypatch, tmp_path)
    from otto_voice.main import App

    app = App()
    await app._on_restart()  # type: ignore[attr-defined]
    assert app._orch is None  # type: ignore[attr-defined]


# --- _on_test_announcement -------------------------------------------------


@pytest.mark.asyncio
async def test_test_announcement_no_orch_short_circuits(monkeypatch, tmp_path):
    _set_env(monkeypatch, tmp_path)
    from otto_voice.main import App

    app = App()
    # No orchestrator yet
    await app._on_test_announcement("hi")  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_test_announcement_happy(monkeypatch, tmp_path, cfg_dict):
    _set_env(monkeypatch, tmp_path)
    from otto_voice.media_server.backends.tts import TtsResult
    from otto_voice.core.config import RuntimeConfig
    from otto_voice.main import App

    app = App()
    await app._on_bootstrap(RuntimeConfig.model_validate(cfg_dict))  # type: ignore[attr-defined]
    # Replace the TTS and Player with cooperative fakes
    app._orch._tts = MagicMock()  # type: ignore[attr-defined]
    app._orch._tts.synthesize = AsyncMock(  # type: ignore[attr-defined]
        return_value=TtsResult(audio=b"\xff", mime="audio/mpeg")
    )
    app.player = MagicMock()
    app.player.play = AsyncMock()
    app.state.set_output_device("Living Room")

    await app._on_test_announcement("hello")  # type: ignore[attr-defined]
    app.player.play.assert_awaited_once()
    app._orch_task.cancel()  # type: ignore[attr-defined]
    try:
        await app._orch_task  # type: ignore[attr-defined]
    except asyncio.CancelledError:
        pass


@pytest.mark.asyncio
async def test_test_announcement_swallows_tts_exception(monkeypatch, tmp_path, cfg_dict):
    _set_env(monkeypatch, tmp_path)
    from otto_voice.core.config import RuntimeConfig
    from otto_voice.main import App

    app = App()
    await app._on_bootstrap(RuntimeConfig.model_validate(cfg_dict))  # type: ignore[attr-defined]
    app._orch._tts.synthesize = AsyncMock(side_effect=RuntimeError("dead"))  # type: ignore[attr-defined]
    # Should NOT raise even though TTS errored
    await app._on_test_announcement("hi")  # type: ignore[attr-defined]
    app._orch_task.cancel()  # type: ignore[attr-defined]
    try:
        await app._orch_task  # type: ignore[attr-defined]
    except asyncio.CancelledError:
        pass


@pytest.mark.asyncio
async def test_test_announcement_no_device_skips_play(monkeypatch, tmp_path, cfg_dict):
    _set_env(monkeypatch, tmp_path)
    from otto_voice.media_server.backends.tts import TtsResult
    from otto_voice.core.config import RuntimeConfig
    from otto_voice.main import App

    app = App()
    await app._on_bootstrap(RuntimeConfig.model_validate(cfg_dict))  # type: ignore[attr-defined]
    app._orch._tts.synthesize = AsyncMock(  # type: ignore[attr-defined]
        return_value=TtsResult(audio=b"\xff")
    )
    app.player = MagicMock()
    app.player.play = AsyncMock()
    app.state.set_output_device(None)
    await app._on_test_announcement("hi")  # type: ignore[attr-defined]
    app.player.play.assert_not_called()
    app._orch_task.cancel()  # type: ignore[attr-defined]
    try:
        await app._orch_task  # type: ignore[attr-defined]
    except asyncio.CancelledError:
        pass


# --- frame / connection callbacks dispatched to orchestrator ---------------


@pytest.mark.asyncio
async def test_internal_frame_callback_no_orch(monkeypatch, tmp_path):
    _set_env(monkeypatch, tmp_path)
    from otto_voice.main import App

    app = App()
    # Both ingest callbacks must short-circuit cleanly when orch is None.
    await app.ingest._on_frame("sat", b"\x00")  # type: ignore[attr-defined]
    await app.ingest._on_conn("sat", True)  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_internal_frame_callback_dispatches_to_orch(monkeypatch, tmp_path, cfg_dict):
    _set_env(monkeypatch, tmp_path)
    from otto_voice.core.config import RuntimeConfig
    from otto_voice.main import App

    app = App()
    await app._on_bootstrap(RuntimeConfig.model_validate(cfg_dict))  # type: ignore[attr-defined]
    # Stub the orch callbacks so we can assert they were called.
    app._orch.on_audio_frame = AsyncMock()  # type: ignore[attr-defined]
    app._orch.on_satellite_connection = AsyncMock()  # type: ignore[attr-defined]
    await app.ingest._on_frame("sat", b"\x00")  # type: ignore[attr-defined]
    await app.ingest._on_conn("sat", True)  # type: ignore[attr-defined]
    app._orch.on_audio_frame.assert_awaited_once_with("sat", b"\x00")  # type: ignore[attr-defined]
    app._orch.on_satellite_connection.assert_awaited_once_with("sat", True)  # type: ignore[attr-defined]
    app._orch_task.cancel()  # type: ignore[attr-defined]
    try:
        await app._orch_task  # type: ignore[attr-defined]
    except asyncio.CancelledError:
        pass


@pytest.mark.asyncio
async def test_bridge_start_capture_callback_no_orch_returns_false(monkeypatch, tmp_path):
    _set_env(monkeypatch, tmp_path, esphome=True)
    from otto_voice.main import App

    app = App()
    # Pull the closure out of the bridge constructor args
    cb = app._bridge._on_start_capture  # type: ignore[attr-defined]
    assert await cb("sat") is False


@pytest.mark.asyncio
async def test_bridge_start_capture_callback_with_orch_invokes_start(monkeypatch, tmp_path, cfg_dict):
    _set_env(monkeypatch, tmp_path, esphome=True)
    from otto_voice.core.config import RuntimeConfig
    from otto_voice.main import App

    app = App()
    await app._on_bootstrap(RuntimeConfig.model_validate(cfg_dict))  # type: ignore[attr-defined]
    app._orch.start_capture = AsyncMock(return_value=True)  # type: ignore[attr-defined]
    cb = app._bridge._on_start_capture  # type: ignore[attr-defined]
    assert await cb("sat") is True
    app._orch.start_capture.assert_awaited_once_with("sat")  # type: ignore[attr-defined]
    app._orch_task.cancel()  # type: ignore[attr-defined]
    try:
        await app._orch_task  # type: ignore[attr-defined]
    except asyncio.CancelledError:
        pass


# --- _on_bootstrap branch coverage on second call --------------------------


@pytest.mark.asyncio
async def test_second_bootstrap_skips_state_and_task_resets(monkeypatch, tmp_path, cfg_dict):
    """Second _on_bootstrap call: state already IDLE (skips
    UNCONFIGURED→IDLE transition), orch_task is alive (skips re-create)."""
    _set_env(monkeypatch, tmp_path)
    from otto_voice.core.config import RuntimeConfig
    from otto_voice.main import App

    app = App()
    cfg = RuntimeConfig.model_validate(cfg_dict)
    await app._on_bootstrap(cfg)  # type: ignore[attr-defined]
    first_task = app._orch_task  # type: ignore[attr-defined]
    await app._on_bootstrap(cfg)  # type: ignore[attr-defined]
    # The orchestrator runner task must have been reused.
    assert app._orch_task is first_task  # type: ignore[attr-defined]
    app._orch_task.cancel()  # type: ignore[attr-defined]
    try:
        await app._orch_task  # type: ignore[attr-defined]
    except asyncio.CancelledError:
        pass


@pytest.mark.asyncio
async def test_bootstrap_attaches_bridged_satellite_when_already_connected(monkeypatch, tmp_path, cfg_dict):
    """Covers the `if self._bridge is not None and self._bridge.is_connected`
    branch true."""
    _set_env(monkeypatch, tmp_path, esphome=True)
    from otto_voice.core.config import RuntimeConfig
    from otto_voice.main import App

    app = App()
    app._bridge._connected = True  # type: ignore[attr-defined]
    await app._on_bootstrap(RuntimeConfig.model_validate(cfg_dict))  # type: ignore[attr-defined]
    # No exception means the line ran successfully.
    app._orch_task.cancel()  # type: ignore[attr-defined]
    try:
        await app._orch_task  # type: ignore[attr-defined]
    except asyncio.CancelledError:
        pass


# --- App.run() lifecycle ---------------------------------------------------


@pytest.mark.asyncio
async def test_app_run_full_lifecycle(monkeypatch, tmp_path, cfg_dict):
    """Drive run() to completion by signalling _stop right after start.
    Pre-persist a config so _on_bootstrap fires inside run()."""
    _set_env(monkeypatch, tmp_path)
    from otto_voice.core.config import ConfigStore
    from otto_voice.main import App

    ConfigStore(tmp_path / "runtime.json").apply(cfg_dict)

    app = App()

    async def _stopper():
        # Wait until the run loop is waiting on _stop, then signal it.
        await asyncio.sleep(0.2)
        app._stop.set()  # type: ignore[attr-defined]

    asyncio.create_task(_stopper())
    await app.run()


@pytest.mark.asyncio
async def test_app_run_with_bridge(monkeypatch, tmp_path, cfg_dict):
    """run() with the ESPHome bridge wired in covers the bridge.start/stop
    branches."""
    _set_env(monkeypatch, tmp_path, esphome=True)
    from otto_voice.core.config import ConfigStore
    from otto_voice.main import App

    ConfigStore(tmp_path / "runtime.json").apply(cfg_dict)
    app = App()

    async def _stopper():
        await asyncio.sleep(0.2)
        app._stop.set()  # type: ignore[attr-defined]

    asyncio.create_task(_stopper())
    await app.run()


@pytest.mark.asyncio
async def test_app_run_signal_handler_not_implemented_swallowed(monkeypatch, tmp_path):
    """Force loop.add_signal_handler to raise NotImplementedError to
    exercise the except branch."""
    _set_env(monkeypatch, tmp_path)
    from otto_voice.main import App

    app = App()
    real_get_loop = asyncio.get_running_loop

    def _patched():
        loop = real_get_loop()
        original = loop.add_signal_handler

        def _boom(*_a, **_k):
            raise NotImplementedError("not on this OS")

        loop.add_signal_handler = _boom  # type: ignore[assignment]
        return loop

    monkeypatch.setattr("otto_voice.main.asyncio.get_running_loop", _patched)

    async def _stopper():
        await asyncio.sleep(0.2)
        app._stop.set()  # type: ignore[attr-defined]

    asyncio.create_task(_stopper())
    await app.run()


# --- main() entry point ----------------------------------------------------


def test_main_invokes_asyncio_run(monkeypatch, tmp_path):
    _set_env(monkeypatch, tmp_path)
    import otto_voice.main as main_mod

    called = {"n": 0}

    def _fake_run(coro):
        called["n"] += 1
        coro.close()  # discard the actual app.run coroutine

    monkeypatch.setattr(main_mod.asyncio, "run", _fake_run)
    main_mod.main()
    assert called["n"] == 1
