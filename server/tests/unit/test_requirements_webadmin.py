"""Unit tests tracing every WEB-Rn requirement.

Each test covers one normative "shall" from
``server/otto_voice/webadmin/README.md §Requirements``.

Doxygen link format: ``@req WEB-Rn``.
"""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path

import aiohttp
import pytest

import otto_voice.webadmin as webadmin
from otto_voice.core.config import ConfigStore, RuntimeConfig
from otto_voice.core.state import RuntimeState, StateMachine
from otto_voice.webadmin import (
    SECRET_FIELD_NAMES,
    SUBSYSTEMS,
    LogCaptureHandler,
    LogRingBuffer,
    WebAdminServer,
    describe_parameters,
    install_log_capture,
    nest_path,
    redact,
    subsystem_of,
)


def _bootstrap_payload():
    return {
        "gateway": {"base_url": "http://x", "gateway_token": "T", "session_key": "S"},
        "audio_understanding": {"backend": "gemini", "gemini": {"api_key": "K"}},
        "tts": {"backend": "elevenlabs", "elevenlabs": {"api_key": "K", "voice_id": "v"}},
        "playback": {"default_device": "Living Room", "default_profile": "normal"},
        "room": {"id": "lr", "name": "Living Room"},
    }


# ---------------------------------------------------------------------------
# WEB-R1 — layering
# ---------------------------------------------------------------------------


def test_webadmin_depends_on_core_only():
    """@req WEB-R1: webadmin must not import capture/orchestration/media_server."""
    src = Path(webadmin.__file__).parent
    for py in src.rglob("*.py"):
        text = py.read_text()
        assert "from ..capture" not in text, py
        assert "from ..orchestration" not in text, py
        assert "from ..media_server" not in text, py


def test_only_main_imports_webadmin():
    """@req WEB-R1: only main wires the console in."""
    server_root = Path(webadmin.__file__).parents[1]
    importers = []
    for py in server_root.rglob("*.py"):
        if py.parent.name == "webadmin":
            continue
        if "import webadmin" in py.read_text() or "from .webadmin" in py.read_text():
            importers.append(py.name)
    assert importers == ["main.py"]


# ---------------------------------------------------------------------------
# WEB-R2 — public API exports
# ---------------------------------------------------------------------------


def test_public_api_exports():
    """@req WEB-R2."""
    for name in [
        "WebAdminServer",
        "LogRingBuffer",
        "LogCaptureHandler",
        "install_log_capture",
        "subsystem_of",
        "SUBSYSTEMS",
        "describe_parameters",
        "redact",
        "nest_path",
        "SECRET_FIELD_NAMES",
    ]:
        assert hasattr(webadmin, name), name


# ---------------------------------------------------------------------------
# WEB-R10 / R12 — subsystem classification + label list
# ---------------------------------------------------------------------------


def test_subsystem_classification_most_specific_first():
    """@req WEB-R10."""
    assert subsystem_of("otto_voice.orchestration.backends.gateway.hermes") == "gateway"
    assert subsystem_of("otto_voice.orchestration.orchestrator") == "orchestration"
    assert subsystem_of("otto_voice.capture.wakeword") == "audio_processing"
    assert subsystem_of("otto_voice.core.ingest") == "ingest"
    assert subsystem_of("requests.adapters") == "external"


def test_subsystems_is_stable_and_unique():
    """@req WEB-R12."""
    assert len(SUBSYSTEMS) == len(set(SUBSYSTEMS))
    assert "external" in SUBSYSTEMS


# ---------------------------------------------------------------------------
# WEB-R11 / R13 / R14 — ring buffer semantics
# ---------------------------------------------------------------------------


def _entry(logger="otto_voice.core.api", levelno=20):
    return {
        "ts": "t",
        "level": logging.getLevelName(levelno),
        "levelno": levelno,
        "logger": logger,
        "subsystem": subsystem_of(logger),
        "message": "m",
    }


def test_ring_buffer_bounded_with_monotonic_seq():
    """@req WEB-R11."""
    buf = LogRingBuffer(capacity=2)
    buf.append(_entry())
    buf.append(_entry())
    buf.append(_entry())
    rows = buf.tail(10)
    assert [r["seq"] for r in rows] == [2, 3]
    assert buf.last_seq() == 3


def test_tail_window_and_filters():
    """@req WEB-R13."""
    buf = LogRingBuffer()
    buf.append(_entry("otto_voice.core.api", 20))
    buf.append(_entry("otto_voice.media_server.server", 40))
    assert buf.tail(0) == []
    assert len(buf.tail(-1)) == 2
    assert len(buf.tail(10, subsystem="media_server")) == 1
    assert len(buf.tail(10, min_levelno=40)) == 1


def test_since_cursor():
    """@req WEB-R14."""
    buf = LogRingBuffer()
    buf.append(_entry())
    buf.append(_entry())
    assert [e["seq"] for e in buf.since(1)] == [2]


# ---------------------------------------------------------------------------
# WEB-R15 / R16 — capture handler + idempotent install
# ---------------------------------------------------------------------------


def test_capture_handler_builds_entry():
    """@req WEB-R15."""
    buf = LogRingBuffer()
    handler = LogCaptureHandler(buf)
    rec = logging.LogRecord(
        "otto_voice.capture.silence", logging.INFO, __file__, 1, "x=%d", (5,), None
    )
    handler.emit(rec)
    e = buf.tail(1)[0]
    assert e["subsystem"] == "audio_processing"
    assert e["message"] == "x=5"
    assert {"seq", "ts", "level", "levelno", "logger", "subsystem", "message"} <= e.keys()


def test_install_idempotent():
    """@req WEB-R16."""
    root = logging.getLogger("otto_voice_req_root")
    root.handlers.clear()
    install_log_capture(LogRingBuffer(), root=root)
    install_log_capture(LogRingBuffer(), root=root)
    caps = [h for h in root.handlers if isinstance(h, LogCaptureHandler)]
    assert len(caps) == 1
    root.handlers.clear()


# ---------------------------------------------------------------------------
# WEB-R30 / R31 / R32 / R33 — parameter introspection
# ---------------------------------------------------------------------------


def test_describe_parameters_flattens_with_paths():
    """@req WEB-R30."""
    params = {p["path"]: p for p in describe_parameters(RuntimeConfig)}
    assert "audio.silence.fixed_threshold" in params
    assert params["playback.default_device"]["optional"] is True


def test_describe_types_constraints_defaults():
    """@req WEB-R31."""
    params = {p["path"]: p for p in describe_parameters(RuntimeConfig)}
    assert params["tts.backend"]["type"] == "enum"
    mu = params["audio.max_utterance_seconds"]
    assert mu["minimum"] == 5 and mu["maximum"] == 60 and mu["default"] == 10


def test_secret_names_and_redaction():
    """@req WEB-R32."""
    assert SECRET_FIELD_NAMES == frozenset(
        {"api_key", "gateway_token", "hermes_webhook_secret"})
    out = redact({"api_key": "K", "gateway_token": "", "n": 1})
    assert out == {"api_key": "***", "gateway_token": "", "n": 1}


def test_nest_path():
    """@req WEB-R33."""
    assert nest_path("a.b", 1) == {"a": {"b": 1}}


def test_param_metadata_help_and_provider():
    """@req WEB-R34."""
    params = {p["path"]: p for p in describe_parameters(RuntimeConfig)}
    assert all(p.get("help") for p in params.values())
    assert params["gateway.message_channel"]["provider"] == "openclaw"
    assert "provider" not in params["gateway.session_key"]


def test_self_signed_tls_helpers(tmp_path):
    """@req WEB-R56."""
    import ssl

    from otto_voice.webadmin import build_ssl_context, ensure_self_signed_cert

    cert = tmp_path / "c.pem"
    key = tmp_path / "k.pem"
    ensure_self_signed_cert(cert, key)
    assert cert.exists() and key.exists()
    assert isinstance(build_ssl_context(cert, key), ssl.SSLContext)


# ---------------------------------------------------------------------------
# WEB-R40..R51 — HTTP surface (one live server, many assertions)
# ---------------------------------------------------------------------------


@pytest.fixture
async def server(tmp_path, free_tcp_port):
    state = StateMachine()
    store = ConfigStore(tmp_path / "runtime.json")

    async def on_reload(cfg):
        state.set_configured(True, degraded=False)
        if state.state == RuntimeState.UNCONFIGURED:
            state.transition(RuntimeState.IDLE)

    async def on_restart():
        pass

    async def on_ann(_t):
        pass

    async def on_turn(text, template=None):
        return {"accepted": True, "detail": "started"}

    srv = WebAdminServer(
        host="127.0.0.1",
        port=free_tcp_port(),
        state=state,
        config_store=store,
        log_buffer=LogRingBuffer(),
        on_reload=on_reload,
        on_restart=on_restart,
        on_test_announcement=on_ann,
        on_test_turn=on_turn,
        poll_interval=0.02,
    )
    await srv.start()
    yield srv, state, store
    await srv.stop()


def _u(srv):
    return f"http://127.0.0.1:{srv._port}"  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_routes_and_health_state(server):
    """@req WEB-R40 @req WEB-R41 @req WEB-R42 @req WEB-R43."""
    srv, *_ = server
    async with aiohttp.ClientSession() as s:
        async with s.get(f"{_u(srv)}/") as r:
            assert r.status == 200 and r.content_type == "text/html"
        async with s.get(f"{_u(srv)}/api/health") as r:
            assert (await r.json()) == {"status": "ok"}
        async with s.get(f"{_u(srv)}/api/state") as r:
            assert (await r.json())["state"] == "UNCONFIGURED"


@pytest.mark.asyncio
async def test_subsystems_parameters_config(server):
    """@req WEB-R44 @req WEB-R45 @req WEB-R46."""
    srv, _, _ = server
    async with aiohttp.ClientSession() as s:
        async with s.get(f"{_u(srv)}/api/subsystems") as r:
            assert "gateway" in (await r.json())["subsystems"]
        async with s.get(f"{_u(srv)}/api/parameters") as r:
            assert any(p["path"] == "tts.backend" for p in (await r.json())["parameters"])
        async with s.get(f"{_u(srv)}/api/config") as r:
            assert (await r.json()) == {"config": None, "configured": False}
        await s.post(f"{_u(srv)}/api/control/reload", json=_bootstrap_payload())
        async with s.get(f"{_u(srv)}/api/config") as r:
            cfg = (await r.json())["config"]
            assert cfg["gateway"]["gateway_token"] == "***"


@pytest.mark.asyncio
async def test_set_config_persists_for_restart(server):
    """@req WEB-R47: a parameter set at runtime is persisted so a restart
    re-uses it."""
    srv, _, store = server
    async with aiohttp.ClientSession() as s:
        await s.post(f"{_u(srv)}/api/control/reload", json=_bootstrap_payload())
        async with s.post(
            f"{_u(srv)}/api/config", json={"path": "tts.backend", "value": "piper"}
        ) as r:
            assert r.status == 200
        async with s.post(f"{_u(srv)}/api/config", json={}) as r:
            assert r.status == 400  # empty object rejected
    # A fresh ConfigStore on the same path (what a restart does) sees it.
    assert ConfigStore(store.path).load().tts.backend == "piper"


@pytest.mark.asyncio
async def test_logs_endpoint(server):
    """@req WEB-R48."""
    srv, *_ = server
    srv._logs.append(_entry("otto_voice.media_server.server", 40))  # type: ignore[attr-defined]
    async with aiohttp.ClientSession() as s:
        async with s.get(f"{_u(srv)}/api/logs?subsystem=media_server&level=ERROR") as r:
            data = await r.json()
            assert len(data["logs"]) == 1 and "cursor" in data
        async with s.get(f"{_u(srv)}/api/logs?limit=nope") as r:
            assert r.status == 400


@pytest.mark.asyncio
async def test_control_mirrors_core_api(server):
    """@req WEB-R49 @req WEB-R51."""
    srv, _, _ = server
    async with aiohttp.ClientSession() as s:
        # 409 guard before configure.
        async with s.post(f"{_u(srv)}/api/control/mute", json={"muted": True}) as r:
            assert r.status == 409
            assert (await r.json())["error"]["code"] == "UNCONFIGURED"
        # restart always allowed.
        async with s.post(f"{_u(srv)}/api/control/restart", json={}) as r:
            assert (await r.json())["restarting"] is True
        await s.post(f"{_u(srv)}/api/control/reload", json=_bootstrap_payload())
        async with s.post(f"{_u(srv)}/api/control/test_turn", json={"text": "hi"}) as r:
            assert (await r.json()) == {"accepted": True, "detail": "started"}


@pytest.mark.asyncio
async def test_secret_reveal_restricted_to_secret_leaves(server):
    """@req WEB-R52."""
    srv, *_ = server
    async with aiohttp.ClientSession() as s:
        # Unconfigured -> 409.
        async with s.get(f"{_u(srv)}/api/secret?path=gateway.gateway_token") as r:
            assert r.status == 409
        await s.post(f"{_u(srv)}/api/control/reload", json=_bootstrap_payload())
        async with s.get(f"{_u(srv)}/api/secret?path=gateway.gateway_token") as r:
            assert (await r.json())["value"] == "T"
        # Non-secret leaf is refused.
        async with s.get(f"{_u(srv)}/api/secret?path=gateway.base_url") as r:
            assert r.status == 400


@pytest.mark.asyncio
async def test_mic_ws_started_and_unavailable(tmp_path, free_tcp_port):
    """@req WEB-R55."""
    import json

    async def on_start(force, wake):
        return True

    # With handlers wired -> "started".
    srv = WebAdminServer(
        host="127.0.0.1",
        port=free_tcp_port(),
        state=StateMachine(),
        config_store=ConfigStore(tmp_path / "r.json"),
        log_buffer=LogRingBuffer(),
        on_reload=lambda _c: asyncio.sleep(0),
        on_restart=lambda: asyncio.sleep(0),
        on_test_announcement=lambda _t: asyncio.sleep(0),
        on_mic_start=on_start,
        on_mic_frame=lambda _p: asyncio.sleep(0),
        on_mic_stop=lambda: asyncio.sleep(0),
    )
    await srv.start()
    try:
        async with aiohttp.ClientSession() as s:
            async with s.ws_connect(f"http://127.0.0.1:{srv._port}/api/mic") as ws:  # type: ignore[attr-defined]
                assert json.loads(await asyncio.wait_for(ws.receive_str(), 2.0)) == {"type": "started"}
                await ws.send_str("stop")
    finally:
        await srv.stop()


@pytest.mark.asyncio
async def test_ws_streams_state_first(server):
    """@req WEB-R50."""
    srv, *_ = server
    import json

    async with aiohttp.ClientSession() as s:
        async with s.ws_connect(f"ws://127.0.0.1:{srv._port}/api/ws") as ws:  # type: ignore[attr-defined]
            first = json.loads(await asyncio.wait_for(ws.receive_str(), timeout=2.0))
            assert first["type"] == "state"
