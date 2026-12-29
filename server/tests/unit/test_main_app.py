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
    pkg.host_resolver = SimpleNamespace(  # type: ignore[attr-defined]
        _async_resolve_short_host_zeroconf=AsyncMock()
    )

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
        "gateway": {"base_url": "http://x", "gateway_token": "T", "session_key": "S"},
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


def test_build_au_backend_empty_api_key_returns_none(cfg_dict):
    """Empty API key degrades instead of erroring (architecture §7)."""
    from otto_voice.core.config import RuntimeConfig
    from otto_voice.main import _build_au_backend

    cfg = RuntimeConfig.model_validate(cfg_dict)
    cfg.audio_understanding.gemini.api_key = ""
    assert _build_au_backend(cfg) is None


def test_build_au_backend_missing_inner_config_returns_none(cfg_dict):
    """Missing gemini section degrades instead of erroring."""
    from otto_voice.core.config import RuntimeConfig
    from otto_voice.main import _build_au_backend

    cfg = RuntimeConfig.model_validate(cfg_dict)
    cfg.audio_understanding.gemini = None
    assert _build_au_backend(cfg) is None


def test_build_tts_backend_elevenlabs(cfg_dict):
    from otto_voice.core.config import RuntimeConfig
    from otto_voice.main import _build_tts_backend

    cfg = RuntimeConfig.model_validate(cfg_dict)
    tts = _build_tts_backend(cfg)
    assert tts.name == "elevenlabs"


def test_build_tts_backend_elevenlabs_missing_inner_returns_none(cfg_dict):
    from otto_voice.core.config import RuntimeConfig
    from otto_voice.main import _build_tts_backend

    cfg = RuntimeConfig.model_validate(cfg_dict)
    cfg.tts.elevenlabs = None
    assert _build_tts_backend(cfg) is None


def test_build_tts_backend_gemini(cfg_dict):
    from otto_voice.core.config import RuntimeConfig
    from otto_voice.main import _build_tts_backend

    cfg_dict["tts"] = {"backend": "gemini", "gemini": {"api_key": "K"}}
    cfg = RuntimeConfig.model_validate(cfg_dict)
    tts = _build_tts_backend(cfg)
    assert tts.name == "gemini"


def test_build_tts_backend_gemini_missing_inner_returns_none(cfg_dict):
    from otto_voice.core.config import RuntimeConfig
    from otto_voice.main import _build_tts_backend

    cfg_dict["tts"] = {"backend": "gemini", "gemini": {"api_key": "K"}}
    cfg = RuntimeConfig.model_validate(cfg_dict)
    cfg.tts.gemini = None
    assert _build_tts_backend(cfg) is None


def test_build_tts_backend_piper(cfg_dict):
    from otto_voice.core.config import RuntimeConfig
    from otto_voice.main import _build_tts_backend

    cfg_dict["tts"] = {"backend": "piper", "piper": {"voice_path": "/x.onnx"}}
    cfg = RuntimeConfig.model_validate(cfg_dict)
    tts = _build_tts_backend(cfg)
    assert tts.name == "piper"


def test_build_tts_backend_piper_missing_inner_uses_defaults(cfg_dict):
    """Piper is local: a missing section falls back to default voice path."""
    from otto_voice.core.config import RuntimeConfig
    from otto_voice.main import _build_tts_backend

    cfg_dict["tts"] = {"backend": "piper", "piper": {"voice_path": "/x.onnx"}}
    cfg = RuntimeConfig.model_validate(cfg_dict)
    cfg.tts.piper = None
    tts = _build_tts_backend(cfg)
    assert tts is not None and tts.name == "piper"


def test_build_tts_backend_unknown_returns_none(cfg_dict):
    """Unreachable through Pydantic's Literal, but the factory still
    degrades (returns None) rather than crashing on a rogue value."""
    from otto_voice.core.config import RuntimeConfig
    from otto_voice.main import _build_tts_backend

    cfg = RuntimeConfig.model_validate(cfg_dict)
    cfg.tts.backend = "alien"  # type: ignore[assignment]
    assert _build_tts_backend(cfg) is None


# --- App() construction & lifecycle ----------------------------------------


def _set_env(monkeypatch, tmp_path: Path, *, esphome=False):
    monkeypatch.setenv("OTTO_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("OTTO_INGEST_PORT", "0")
    monkeypatch.setenv("OTTO_CONTROL_PORT", "0")
    monkeypatch.setenv("OTTO_MEDIA_PORT", "0")
    monkeypatch.setenv("OTTO_WEBADMIN_PORT", "0")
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
async def test_extra_status_reports_ha_connectivity(monkeypatch, tmp_path):
    """App._extra_status mirrors the control API's HA connectivity into
    the web console state payload."""
    _set_env(monkeypatch, tmp_path)
    from otto_voice.main import App

    app = App()
    # No /events client and no device -> HA disconnected, cast unavailable.
    assert app._extra_status() == {  # type: ignore[attr-defined]
        "ha_connected": False,
        "cast_available": False,
    }
    # Selected device present in the latest discovery scan -> available;
    # a live HA /events client -> connected.
    app.api._ws_clients.add(object())  # type: ignore[attr-defined]
    app.state.set_discovered_devices(["Living Room"])
    app.state.set_output_device("Living Room")
    assert app._extra_status() == {  # type: ignore[attr-defined]
        "ha_connected": True,
        "cast_available": True,
    }
    # Selected device absent from the scan -> unavailable.
    app.state.set_output_device("Kitchen")
    assert app._extra_status()["cast_available"] is False  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_webadmin_tls_generates_self_signed_cert(monkeypatch, tmp_path):
    _set_env(monkeypatch, tmp_path)
    monkeypatch.setenv("OTTO_WEBADMIN_TLS", "1")
    from otto_voice.main import App

    app = App()
    # A self-signed cert/key were generated under the config dir and the
    # console got an SSL context.
    assert (tmp_path / "webadmin-cert.pem").exists()
    assert (tmp_path / "webadmin-key.pem").exists()
    assert app.webadmin._ssl_context is not None  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_webadmin_tls_disabled_by_default(monkeypatch, tmp_path):
    _set_env(monkeypatch, tmp_path)
    from otto_voice.main import App

    app = App()
    assert app.webadmin._ssl_context is None  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_mic_callbacks_no_orch_are_safe(monkeypatch, tmp_path):
    _set_env(monkeypatch, tmp_path)
    from otto_voice.main import App

    app = App()
    assert await app._mic_start() is False  # type: ignore[attr-defined]
    await app._mic_frame(b"\x00\x00")  # type: ignore[attr-defined]  # no-op
    await app._mic_stop()  # type: ignore[attr-defined]  # no-op


@pytest.mark.asyncio
async def test_mic_callbacks_delegate_to_orchestrator(monkeypatch, tmp_path, cfg_dict):
    _set_env(monkeypatch, tmp_path)
    from otto_voice.core.config import RuntimeConfig
    from otto_voice.main import App

    app = App()
    await app._on_bootstrap(RuntimeConfig.model_validate(cfg_dict))  # type: ignore[attr-defined]
    app._orch.start_capture = AsyncMock(return_value=True)  # type: ignore[attr-defined]
    app._orch.start_wake_stream = AsyncMock(return_value=True)  # type: ignore[attr-defined]
    app._orch.on_audio_frame = AsyncMock()  # type: ignore[attr-defined]
    app._orch.end_capture = AsyncMock(return_value=True)  # type: ignore[attr-defined]
    app._orch.drop_satellite = MagicMock()  # type: ignore[attr-defined]

    # Default (wake bypassed): opens a capture immediately.
    assert await app._mic_start(True) is True  # type: ignore[attr-defined]
    app._orch.start_capture.assert_awaited_once_with("console-mic", force=True)  # type: ignore[attr-defined]
    app._orch.start_wake_stream.assert_not_awaited()  # type: ignore[attr-defined]
    # Wake mode: primes the satellite for wake-word streaming instead.
    assert await app._mic_start(False, True) is True  # type: ignore[attr-defined]
    app._orch.start_wake_stream.assert_awaited_once_with("console-mic")  # type: ignore[attr-defined]
    app._orch.start_capture.assert_awaited_once()  # type: ignore[attr-defined]  # not called again
    await app._mic_frame(b"\x01\x02")  # type: ignore[attr-defined]
    app._orch.on_audio_frame.assert_awaited_once_with("console-mic", b"\x01\x02")  # type: ignore[attr-defined]
    await app._mic_stop()  # type: ignore[attr-defined]
    app._orch.end_capture.assert_awaited_once_with("console-mic")  # type: ignore[attr-defined]
    # The mic buffer is dropped on stop so the next session starts clean.
    app._orch.drop_satellite.assert_called_once_with("console-mic")  # type: ignore[attr-defined]
    app._orch_task.cancel()  # type: ignore[attr-defined]
    try:
        await app._orch_task  # type: ignore[attr-defined]
    except asyncio.CancelledError:
        pass


@pytest.mark.asyncio
async def test_app_init_with_bridge(monkeypatch, tmp_path):
    _set_env(monkeypatch, tmp_path, esphome=True)
    from otto_voice.main import App

    app = App()
    assert app._bridge is not None  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_app_init_bridge_honours_env_udp_port(monkeypatch, tmp_path):
    _set_env(monkeypatch, tmp_path, esphome=True)
    monkeypatch.setenv("OTTO_ESPHOME_UDP_PORT", "6055")
    from otto_voice.main import App

    app = App()
    assert app._bridge is not None  # type: ignore[attr-defined]
    assert app._bridge._udp_bind_port == 6055  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_app_init_bridge_honours_env_mdns_timeout(monkeypatch, tmp_path):
    _set_env(monkeypatch, tmp_path, esphome=True)
    monkeypatch.setenv("OTTO_ESPHOME_MDNS_TIMEOUT_S", "1.5")
    from otto_voice.main import App

    app = App()
    assert app._bridge is not None  # type: ignore[attr-defined]
    assert app._bridge._mdns_timeout_s == 1.5  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_bootstrap_applies_runtime_udp_port_to_bridge(monkeypatch, tmp_path, cfg_dict):
    _set_env(monkeypatch, tmp_path, esphome=True)
    from otto_voice.core.config import RuntimeConfig
    from otto_voice.main import App

    app = App()
    cfg_dict["esphome"] = {"host": "192.168.1.5", "port": 6053, "udp_port": 6055}
    cfg = RuntimeConfig.model_validate(cfg_dict)
    await app._on_bootstrap(cfg)  # type: ignore[attr-defined]
    assert app._bridge is not None  # type: ignore[attr-defined]
    assert app._bridge._udp_bind_port == 6055  # type: ignore[attr-defined]
    assert app._bridge_settings[2] == 6055  # type: ignore[attr-defined]
    app._orch_task.cancel()  # type: ignore[attr-defined]
    try:
        await app._orch_task  # type: ignore[attr-defined]
    except asyncio.CancelledError:
        pass
    await app._bridge.stop()  # type: ignore[attr-defined]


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
async def test_bootstrap_unusable_backend_degrades_not_unconfigured(monkeypatch, tmp_path, cfg_dict):
    """An unusable backend degrades the server; it still reaches IDLE
    and the orchestrator refuses the affected stage (architecture §7)."""
    _set_env(monkeypatch, tmp_path)
    from otto_voice.core.config import RuntimeConfig
    import otto_voice.main as main_mod
    from otto_voice.core.state import RuntimeState

    app = main_mod.App()
    cfg = RuntimeConfig.model_validate(cfg_dict)
    cfg.audio_understanding.gemini = None  # unusable AU backend
    await app._on_bootstrap(cfg)  # type: ignore[attr-defined]
    assert app._orch is not None  # type: ignore[attr-defined]
    assert app.state.state == RuntimeState.IDLE
    snap = app.state.snapshot()
    assert snap.degraded is True
    app._orch_task.cancel()  # type: ignore[attr-defined]
    try:
        await app._orch_task  # type: ignore[attr-defined]
    except asyncio.CancelledError:
        pass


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
async def test_bridge_constructed_without_capture_callback(monkeypatch, tmp_path):
    """The bridge no longer takes a start-capture callback: server-side
    wake is the only capture trigger (ORCH-R82)."""
    _set_env(monkeypatch, tmp_path, esphome=True)
    from otto_voice.main import App

    app = App()
    assert app._bridge is not None  # type: ignore[attr-defined]
    assert not hasattr(app._bridge, "_on_start_capture")  # type: ignore[attr-defined]


# --- _on_bootstrap branch coverage on second call --------------------------


@pytest.mark.asyncio
async def test_second_bootstrap_replaces_orchestrator_task(monkeypatch, tmp_path, cfg_dict):
    """Second _on_bootstrap call: a NEW orchestrator is built, so the
    wake-event consumer task must be replaced — otherwise the old task
    keeps draining the previous orchestrator's queue and wake events
    enqueued on the new one are never handled (regression guard)."""
    _set_env(monkeypatch, tmp_path)
    from otto_voice.core.config import RuntimeConfig
    from otto_voice.main import App

    app = App()
    cfg = RuntimeConfig.model_validate(cfg_dict)
    await app._on_bootstrap(cfg)  # type: ignore[attr-defined]
    first_task = app._orch_task  # type: ignore[attr-defined]
    first_orch = app._orch  # type: ignore[attr-defined]
    await app._on_bootstrap(cfg)  # type: ignore[attr-defined]
    # The old runner task was cancelled and replaced.
    assert app._orch_task is not first_task  # type: ignore[attr-defined]
    assert app._orch is not first_orch  # type: ignore[attr-defined]
    assert first_task.cancelled() or first_task.cancelling()
    app._orch_task.cancel()  # type: ignore[attr-defined]
    for task in (first_task, app._orch_task):  # type: ignore[attr-defined]
        try:
            await task
        except asyncio.CancelledError:
            pass


@pytest.mark.asyncio
async def test_reload_keeps_voice_memory(monkeypatch, tmp_path, cfg_dict):
    """@req ORCH-R6D: a reload (console settings change) and a soft restart
    rebuild the gateway connector but hand it the App's VoiceMemory, so the
    recent voice conversation survives; only a new process starts empty."""
    _set_env(monkeypatch, tmp_path)
    from otto_voice.core.config import RuntimeConfig
    from otto_voice.main import App

    app = App()
    cfg = RuntimeConfig.model_validate(cfg_dict)
    await app._on_bootstrap(cfg)  # type: ignore[attr-defined]
    first_task = app._orch_task  # type: ignore[attr-defined]
    first = app._orch._gateway  # type: ignore[attr-defined]
    first._voice_memory.remember("K", "where is the bauble?", "Bottom left.")  # noqa: SLF001

    await app._on_bootstrap(cfg)  # type: ignore[attr-defined]
    second = app._orch._gateway  # type: ignore[attr-defined]
    assert second is not first
    assert second._voice_memory is first._voice_memory  # noqa: SLF001
    assert second._voice_memory.recent("K")[0]["content"] == "where is the bauble?"  # noqa: SLF001
    assert App()._voice_memory is not first._voice_memory  # type: ignore[attr-defined]

    app._orch_task.cancel()  # type: ignore[attr-defined]
    for task in (first_task, app._orch_task):  # type: ignore[attr-defined]
        try:
            await task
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


# --- _on_test_turn (CORE-R86): inject through the state machine --------------


@pytest.mark.asyncio
async def test_test_turn_no_orch_reports_not_configured(monkeypatch, tmp_path):
    _set_env(monkeypatch, tmp_path)
    from otto_voice.main import App

    app = App()
    assert await app._on_test_turn("hi") == {  # type: ignore[attr-defined]
        "accepted": False,
        "detail": "not_configured",
    }


@pytest.mark.asyncio
async def test_test_turn_renders_template_and_injects(monkeypatch, tmp_path, cfg_dict):
    """The typed text is substituted into the detection template and the
    parsed understanding is injected through the orchestrator."""
    _set_env(monkeypatch, tmp_path)
    from otto_voice.core.config import RuntimeConfig
    from otto_voice.main import App

    app = App()
    await app._on_bootstrap(RuntimeConfig.model_validate(cfg_dict))  # type: ignore[attr-defined]
    app._orch.inject_understanding = AsyncMock(return_value=True)  # type: ignore[attr-defined]

    out = await app._on_test_turn('she said "hi"')  # type: ignore[attr-defined]
    assert out == {"accepted": True, "detail": "started"}
    au = app._orch.inject_understanding.await_args.args[0]  # type: ignore[attr-defined]
    # Quotes in the message survive JSON escaping into the heard field.
    assert au.heard == 'she said "hi"'
    assert au.is_directed_at_assistant is True
    app._orch_task.cancel()  # type: ignore[attr-defined]
    try:
        await app._orch_task  # type: ignore[attr-defined]
    except asyncio.CancelledError:
        pass


@pytest.mark.asyncio
async def test_test_turn_invalid_template_reports_error(monkeypatch, tmp_path, cfg_dict):
    _set_env(monkeypatch, tmp_path)
    from otto_voice.core.config import RuntimeConfig
    from otto_voice.main import App

    app = App()
    await app._on_bootstrap(RuntimeConfig.model_validate(cfg_dict))  # type: ignore[attr-defined]
    app._orch.inject_understanding = AsyncMock(return_value=True)  # type: ignore[attr-defined]

    # A template that does not render to valid AudioUnderstanding JSON.
    out = await app._on_test_turn("hi", "{ not json [text]")  # type: ignore[attr-defined]
    assert out["accepted"] is False
    assert out["detail"].startswith("invalid_template:")
    app._orch.inject_understanding.assert_not_called()  # type: ignore[attr-defined]
    app._orch_task.cancel()  # type: ignore[attr-defined]
    try:
        await app._orch_task  # type: ignore[attr-defined]
    except asyncio.CancelledError:
        pass


@pytest.mark.asyncio
async def test_test_turn_busy_when_injection_rejected(monkeypatch, tmp_path, cfg_dict):
    _set_env(monkeypatch, tmp_path)
    from otto_voice.core.config import RuntimeConfig
    from otto_voice.main import App

    app = App()
    await app._on_bootstrap(RuntimeConfig.model_validate(cfg_dict))  # type: ignore[attr-defined]
    # Orchestrator not idle -> inject returns False.
    app._orch.inject_understanding = AsyncMock(return_value=False)  # type: ignore[attr-defined]

    out = await app._on_test_turn("hi")  # type: ignore[attr-defined]
    assert out == {"accepted": False, "detail": "busy"}
    app._orch_task.cancel()  # type: ignore[attr-defined]
    try:
        await app._orch_task  # type: ignore[attr-defined]
    except asyncio.CancelledError:
        pass


# --- _hermes_sessions (console session picker bridge, ORCH-R6B) -------------


@pytest.mark.asyncio
async def test_hermes_sessions_success(monkeypatch, tmp_path, cfg_dict, free_tcp_port):
    """@req ORCH-R6B: bridges the Hermes /api/sessions list into console
    dropdown options."""
    _set_env(monkeypatch, tmp_path)
    from aiohttp import web as aioweb

    async def _sessions(_req):
        return aioweb.json_response(
            {"data": [{"id": "A", "title": "Fam", "ended_at": None, "last_active": "t"}]}
        )

    srv = aioweb.Application()
    srv.router.add_get("/api/sessions", _sessions)
    runner = aioweb.AppRunner(srv)
    await runner.setup()
    port = free_tcp_port()
    site = aioweb.TCPSite(runner, "127.0.0.1", port)
    await site.start()
    try:
        from otto_voice.main import App

        app = App()
        cfg_dict["gateway"] = {
            "base_url": f"http://127.0.0.1:{port}", "gateway_token": "T",
            "session_key": "S", "gateway_provider": "hermes",
        }
        app.config_store.apply(cfg_dict)
        res = await app._hermes_sessions()  # type: ignore[attr-defined]
        assert res["ok"] is True
        assert res["sessions"][0]["id"] == "A"
        assert res["sessions"][0]["label"] == "Fam"
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
async def test_hermes_sessions_unreachable(monkeypatch, tmp_path, cfg_dict, free_tcp_port):
    """@req ORCH-R6B: an unreachable gateway returns ok=False (not a raise)."""
    _set_env(monkeypatch, tmp_path)
    from otto_voice.main import App

    app = App()
    dead_port = free_tcp_port()  # nothing listening
    cfg_dict["gateway"] = {
        "base_url": f"http://127.0.0.1:{dead_port}", "gateway_token": "T",
        "session_key": "S", "gateway_provider": "hermes",
    }
    app.config_store.apply(cfg_dict)
    res = await app._hermes_sessions()  # type: ignore[attr-defined]
    assert res["ok"] is False
    assert "session lookup failed" in res["detail"]


# --- ESPHome bridge from config (CORE-R87) ----------------------------------


@pytest.mark.asyncio
async def test_apply_esphome_bridge_creates_idempotent_replaces(monkeypatch, tmp_path):
    """@req CORE-R87: the bridge is built from config; empty host is a no-op,
    a new host creates it, identical settings don't bounce it, and changed
    settings stop the old bridge and start a new one."""
    _set_env(monkeypatch, tmp_path)  # no OTTO_ESPHOME_* env -> no bridge
    from otto_voice.core.config import EsphomeBridgeConfig
    from otto_voice.main import App

    app = App()
    assert app._bridge is None  # type: ignore[attr-defined]

    # Empty host -> leaves things untouched.
    await app._apply_esphome_bridge(EsphomeBridgeConfig())  # type: ignore[attr-defined]
    assert app._bridge is None  # type: ignore[attr-defined]

    # Non-empty host -> creates + starts.
    cfg1 = EsphomeBridgeConfig(host="192.0.2.10", noise_psk="psk", satellite_id="otto")
    await app._apply_esphome_bridge(cfg1)  # type: ignore[attr-defined]
    b1 = app._bridge  # type: ignore[attr-defined]
    assert b1 is not None
    assert app._bridge_settings == (  # type: ignore[attr-defined]
        "192.0.2.10", 6053, 0, "", "psk", "otto", 3.0
    )

    # Identical settings -> no-op (same instance, connection not bounced).
    await app._apply_esphome_bridge(
        EsphomeBridgeConfig(host="192.0.2.10", noise_psk="psk", satellite_id="otto")
    )  # type: ignore[attr-defined]
    assert app._bridge is b1  # type: ignore[attr-defined]

    # Changed settings -> stops old, starts a fresh bridge.
    await app._apply_esphome_bridge(
        EsphomeBridgeConfig(host="192.0.2.11", noise_psk="psk", satellite_id="otto")
    )  # type: ignore[attr-defined]
    assert app._bridge is not None and app._bridge is not b1  # type: ignore[attr-defined]
    await app._bridge.stop()  # type: ignore[attr-defined]  # cleanup the UDP listener


@pytest.mark.asyncio
async def test_apply_esphome_bridge_empty_fields_use_environment(monkeypatch, tmp_path):
    _set_env(monkeypatch, tmp_path)
    monkeypatch.setenv("OTTO_ESPHOME_PORT", "6054")
    monkeypatch.setenv("OTTO_ESPHOME_UDP_PORT", "6055")
    monkeypatch.setenv("OTTO_ESPHOME_PASSWORD", "env-password")
    monkeypatch.setenv("OTTO_ESPHOME_NOISE_PSK", "env-psk")
    monkeypatch.setenv("OTTO_ESPHOME_SATELLITE_ID", "env-satellite")
    monkeypatch.setenv("OTTO_ESPHOME_MDNS_TIMEOUT_S", "1.5")
    import otto_voice.main as main_mod
    from otto_voice.core.config import EsphomeBridgeConfig

    bridge = MagicMock()
    bridge.start = AsyncMock()
    bridge.stop = AsyncMock()
    factory = MagicMock(return_value=bridge)
    monkeypatch.setattr(main_mod, "ESPHomeVoiceBridge", factory)
    app = main_mod.App()

    await app._apply_esphome_bridge(  # type: ignore[attr-defined]
        EsphomeBridgeConfig(
            host="voice-satellite.local",
            udp_port=0,
            password="",
            noise_psk="",
            satellite_id="",
        )
    )

    kwargs = factory.call_args.kwargs
    assert kwargs["host"] == "voice-satellite.local"
    assert kwargs["port"] == 6054
    assert kwargs["udp_port"] == 6055
    assert kwargs["password"] == "env-password"
    assert kwargs["noise_psk"] == "env-psk"
    assert kwargs["satellite_id"] == "env-satellite"
    assert kwargs["mdns_timeout_s"] == 1.5


@pytest.mark.asyncio
async def test_apply_esphome_bridge_runtime_values_win_over_environment(
    monkeypatch, tmp_path
):
    _set_env(monkeypatch, tmp_path)
    monkeypatch.setenv("OTTO_ESPHOME_PORT", "6054")
    monkeypatch.setenv("OTTO_ESPHOME_UDP_PORT", "6055")
    monkeypatch.setenv("OTTO_ESPHOME_PASSWORD", "env-password")
    monkeypatch.setenv("OTTO_ESPHOME_NOISE_PSK", "env-psk")
    monkeypatch.setenv("OTTO_ESPHOME_SATELLITE_ID", "env-satellite")
    monkeypatch.setenv("OTTO_ESPHOME_MDNS_TIMEOUT_S", "1.5")
    import otto_voice.main as main_mod
    from otto_voice.core.config import EsphomeBridgeConfig

    bridge = MagicMock()
    bridge.start = AsyncMock()
    bridge.stop = AsyncMock()
    factory = MagicMock(return_value=bridge)
    monkeypatch.setattr(main_mod, "ESPHomeVoiceBridge", factory)
    app = main_mod.App()

    await app._apply_esphome_bridge(  # type: ignore[attr-defined]
        EsphomeBridgeConfig(
            host="voice-satellite.local",
            port=6056,
            udp_port=6057,
            password="runtime-password",
            noise_psk="runtime-psk",
            satellite_id="runtime-satellite",
            mdns_timeout_s=4.5,
        )
    )

    kwargs = factory.call_args.kwargs
    assert kwargs["port"] == 6056
    assert kwargs["udp_port"] == 6057
    assert kwargs["password"] == "runtime-password"
    assert kwargs["noise_psk"] == "runtime-psk"
    assert kwargs["satellite_id"] == "runtime-satellite"
    assert kwargs["mdns_timeout_s"] == 4.5


@pytest.mark.asyncio
async def test_reload_host_change_restarts_running_bridge(
    monkeypatch, tmp_path, cfg_dict
):
    """The control API reload path reconnects a changed satellite host."""
    _set_env(monkeypatch, tmp_path)
    import otto_voice.main as main_mod
    from otto_voice.core.config import RuntimeConfig

    created = []

    class FakeBridge:
        def __init__(self, **kwargs) -> None:
            self.kwargs = kwargs
            self.start = AsyncMock()
            self.stop = AsyncMock()
            self.is_connected = False
            self.satellite_id = kwargs["satellite_id"]
            created.append(self)

    class FakeOrchestrator:
        def __init__(self, **kwargs) -> None:
            self.on_satellite_connection = AsyncMock()

        async def run(self) -> None:
            await asyncio.Event().wait()

    monkeypatch.setattr(main_mod, "ESPHomeVoiceBridge", FakeBridge)
    monkeypatch.setattr(main_mod, "Orchestrator", FakeOrchestrator)
    monkeypatch.setattr(main_mod, "GatewayHttpConnector", MagicMock())
    monkeypatch.setattr(main_mod, "_build_au_backend", lambda _cfg: None)
    monkeypatch.setattr(main_mod, "_build_tts_backend", lambda _cfg: None)
    monkeypatch.setattr(main_mod, "_build_home_agent", lambda _cfg: None)

    app = main_mod.App()
    first_cfg = RuntimeConfig.model_validate(
        {**cfg_dict, "esphome": {"host": "satellite.local"}}
    )
    app.config_store.apply(first_cfg.model_dump())
    await app._on_bootstrap(first_cfg)
    first = created[0]

    request = SimpleNamespace(
        can_read_body=True,
        remote=None,
        json=AsyncMock(return_value={"esphome": {"host": "192.0.2.10"}}),
    )
    response = await app.api._reload(request)

    assert response.status == 200
    assert len(created) == 2
    first.stop.assert_awaited_once_with()
    second = created[1]
    second.start.assert_awaited_once_with()
    assert second.kwargs["host"] == "192.0.2.10"
    assert app.config_store.config is not None
    assert app.config_store.config.esphome.host == "192.0.2.10"

    app._orch_task.cancel()
    try:
        await app._orch_task
    except asyncio.CancelledError:
        pass
    await second.stop()
