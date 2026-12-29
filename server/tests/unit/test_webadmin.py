"""Control Web Console server tests (WEB-R40..R69).

Spins the real `WebAdminServer` on a free port with a real
`StateMachine`, `ConfigStore`, and `LogRingBuffer`. The reload /
restart / test handlers are recorded callables, mirroring how
`main.App` wires the same callbacks into both control surfaces.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import aiohttp
import pytest

from otto_voice.core.config import ConfigStore
from otto_voice.core.state import RuntimeState, StateMachine
from otto_voice.webadmin.logbuffer import LogRingBuffer, subsystem_of
from otto_voice.webadmin.server import WebAdminServer


def _bootstrap_payload(**over):
    p = {
        "gateway": {"base_url": "http://x", "gateway_token": "T", "session_key": "S"},
        "audio_understanding": {"backend": "gemini", "gemini": {"api_key": "K"}},
        "tts": {"backend": "elevenlabs", "elevenlabs": {"api_key": "K", "voice_id": "v"}},
        "playback": {"default_device": "Living Room", "default_profile": "normal"},
        "room": {"id": "lr", "name": "Living Room"},
    }
    p.update(over)
    return p


def _log(buf: LogRingBuffer, logger="otto_voice.media_server.server", level="INFO", levelno=20, msg="m"):
    return buf.append(
        {
            "ts": "2026-06-13T00:00:00+00:00",
            "level": level,
            "levelno": levelno,
            "logger": logger,
            "subsystem": subsystem_of(logger),
            "message": msg,
        }
    )


@pytest.fixture
async def web(tmp_path: Path, free_tcp_port):
    state = StateMachine()
    store = ConfigStore(tmp_path / "runtime.json")
    logs = LogRingBuffer(capacity=100)
    reload_calls: list = []
    restart_calls = {"n": 0}
    ann_calls: list[str] = []
    turn_calls: list[str] = []

    async def on_reload(cfg):
        reload_calls.append(cfg)
        state.set_configured(True, degraded=False)
        if state.state == RuntimeState.UNCONFIGURED:
            state.transition(RuntimeState.IDLE)

    async def on_restart():
        restart_calls["n"] += 1

    async def on_ann(text):
        ann_calls.append(text)

    async def on_turn(text, template=None):
        turn_calls.append((text, template))
        return {"accepted": text != "drop", "detail": "busy" if text == "drop" else "started"}

    server = WebAdminServer(
        host="127.0.0.1",
        port=free_tcp_port(),
        state=state,
        config_store=store,
        log_buffer=logs,
        on_reload=on_reload,
        on_restart=on_restart,
        on_test_announcement=on_ann,
        on_test_turn=on_turn,
        poll_interval=0.02,
    )
    await server.start()
    yield server, state, store, logs, reload_calls, restart_calls, ann_calls, turn_calls
    await server.stop()


def _url(server: WebAdminServer) -> str:
    return f"http://127.0.0.1:{server._port}"  # type: ignore[attr-defined]


async def _configure(s: aiohttp.ClientSession, server: WebAdminServer) -> None:
    async with s.post(f"{_url(server)}/api/control/reload", json=_bootstrap_payload()) as r:
        assert r.status == 200


# -------------------- static + status ---------------------------------------


@pytest.mark.asyncio
async def test_index_serves_html(web):
    server, *_ = web
    async with aiohttp.ClientSession() as s:
        async with s.get(f"{_url(server)}/") as r:
            assert r.status == 200
            assert r.content_type == "text/html"
            body = await r.text()
            assert "Otto Voice" in body


@pytest.mark.asyncio
async def test_health_and_state(web):
    server, *_ = web
    async with aiohttp.ClientSession() as s:
        async with s.get(f"{_url(server)}/api/health") as r:
            assert (await r.json()) == {"status": "ok"}
        async with s.get(f"{_url(server)}/api/state") as r:
            payload = await r.json()
            assert payload["state"] == "UNCONFIGURED"
            # No extra_status provider in this fixture -> no merged keys.
            assert "ha_connected" not in payload


@pytest.mark.asyncio
async def test_state_merges_extra_status(tmp_path, free_tcp_port):
    """/api/state merges the injected extra_status (e.g. ha_connected)."""
    state = StateMachine()
    server = WebAdminServer(
        host="127.0.0.1",
        port=free_tcp_port(),
        state=state,
        config_store=ConfigStore(tmp_path / "r.json"),
        log_buffer=LogRingBuffer(),
        on_reload=lambda _c: asyncio.sleep(0),
        on_restart=lambda: asyncio.sleep(0),
        on_test_announcement=lambda _t: asyncio.sleep(0),
        extra_status=lambda: {"ha_connected": True},
    )
    await server.start()
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(f"http://127.0.0.1:{server._port}/api/state") as r:  # type: ignore[attr-defined]
                assert (await r.json())["ha_connected"] is True
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_subsystems_and_parameters(web):
    server, *_ = web
    async with aiohttp.ClientSession() as s:
        async with s.get(f"{_url(server)}/api/subsystems") as r:
            subs = (await r.json())["subsystems"]
            assert "gateway" in subs and "media_server" in subs
        async with s.get(f"{_url(server)}/api/parameters") as r:
            params = (await r.json())["parameters"]
            paths = {p["path"] for p in params}
            assert "audio.max_utterance_seconds" in paths
            assert "tts.backend" in paths


# -------------------- config get/set ----------------------------------------


@pytest.mark.asyncio
async def test_get_config_unconfigured_returns_null(web):
    server, *_ = web
    async with aiohttp.ClientSession() as s:
        async with s.get(f"{_url(server)}/api/config") as r:
            data = await r.json()
            assert data == {"config": None, "configured": False}


@pytest.mark.asyncio
async def test_get_config_redacts_secrets_after_configure(web):
    server, *_ = web
    async with aiohttp.ClientSession() as s:
        await _configure(s, server)
        async with s.get(f"{_url(server)}/api/config") as r:
            data = await r.json()
            assert data["configured"] is True
            cfg = data["config"]
            assert cfg["gateway"]["gateway_token"] == "***"
            assert cfg["audio_understanding"]["gemini"]["api_key"] == "***"


@pytest.mark.asyncio
async def test_effective_prompt_preview_unconfigured_409(web):
    server, *_ = web
    async with aiohttp.ClientSession() as s:
        async with s.get(f"{_url(server)}/api/effective_prompt_preview") as r:
            assert r.status == 409


@pytest.mark.asyncio
async def test_effective_prompt_preview_with_example_history(web):
    server, *_ = web
    async with aiohttp.ClientSession() as s:
        await _configure(s, server)
        # Enable home routing so the routing section is rendered.
        async with s.post(
            f"{_url(server)}/api/control/reload",
            json=_bootstrap_payload(home_routing={"enabled": True}),
        ) as r:
            assert r.status == 200
        async with s.get(f"{_url(server)}/api/effective_prompt_preview") as r:
            assert r.status == 200
            data = await r.json()
            assert "effective_prompt" in data
            prompt = data["effective_prompt"]
            assert "Recent voice turns" in prompt
            assert "Soll ich die beiden abschliessen?" in prompt


@pytest.mark.asyncio
async def test_get_config_loads_from_disk_when_store_not_yet_applied(web, tmp_path):
    """`config or load()` second branch: a runtime.json exists on disk
    but the store instance has not applied it in-process yet."""
    server, _, store, *_ = web
    # Write a valid persisted config directly to the store's path.
    from otto_voice.core.config import RuntimeConfig

    store.path.write_text(json.dumps(RuntimeConfig.model_validate(_bootstrap_payload()).model_dump()))
    assert store.config is None  # not loaded in-process
    async with aiohttp.ClientSession() as s:
        async with s.get(f"{_url(server)}/api/config") as r:
            data = await r.json()
            assert data["configured"] is True
            assert data["config"]["gateway"]["gateway_token"] == "***"


@pytest.mark.asyncio
async def test_set_config_by_path_persists_and_reloads(web):
    server, _, store, _, reload_calls, *_ = web
    async with aiohttp.ClientSession() as s:
        await _configure(s, server)
        async with s.post(
            f"{_url(server)}/api/config", json={"path": "tts.backend", "value": "piper"}
        ) as r:
            assert r.status == 200
            assert (await r.json())["accepted"] is True
    # Persisted to disk so the change survives a restart.
    assert store.load().tts.backend == "piper"
    assert reload_calls  # reload handler fired


@pytest.mark.asyncio
async def test_set_config_nested_partial_dict(web):
    server, *_ = web
    async with aiohttp.ClientSession() as s:
        await _configure(s, server)
        async with s.post(
            f"{_url(server)}/api/config", json={"conversation": {"max_consecutive_turns": 3}}
        ) as r:
            assert r.status == 200
    _, _, store, *_ = web
    assert store.load().conversation.max_consecutive_turns == 3


@pytest.mark.asyncio
async def test_set_config_invalid_json_and_empty_and_bad_path(web):
    server, *_ = web
    async with aiohttp.ClientSession() as s:
        async with s.post(
            f"{_url(server)}/api/config", data="not-json{", headers={"Content-Type": "application/json"}
        ) as r:
            assert r.status == 400
        # A JSON list is not an object body.
        async with s.post(f"{_url(server)}/api/config", json=[1, 2]) as r:
            assert r.status == 400
        # Empty object.
        async with s.post(f"{_url(server)}/api/config", json={}) as r:
            assert r.status == 400
        # {path,value} with empty path.
        async with s.post(f"{_url(server)}/api/config", json={"path": "", "value": 1}) as r:
            assert r.status == 400


@pytest.mark.asyncio
async def test_set_config_invalid_value_reports_invalid_config(web):
    server, *_ = web
    async with aiohttp.ClientSession() as s:
        await _configure(s, server)
        # max_utterance_seconds is bounded to [5, 60]; 9999 fails validation.
        async with s.post(
            f"{_url(server)}/api/config",
            json={"path": "audio.max_utterance_seconds", "value": 9999},
        ) as r:
            assert r.status == 400
            assert (await r.json())["error"]["code"] == "INVALID_CONFIG"


# -------------------- secret reveal -----------------------------------------


@pytest.mark.asyncio
async def test_get_secret_reveals_value_for_eye_toggle(web):
    server, *_ = web
    async with aiohttp.ClientSession() as s:
        await _configure(s, server)
        async with s.get(f"{_url(server)}/api/secret?path=gateway.gateway_token") as r:
            assert r.status == 200
            assert (await r.json()) == {"path": "gateway.gateway_token", "value": "T"}


@pytest.mark.asyncio
async def test_get_secret_rejects_non_secret_and_empty_path(web):
    server, *_ = web
    async with aiohttp.ClientSession() as s:
        await _configure(s, server)
        async with s.get(f"{_url(server)}/api/secret?path=gateway.base_url") as r:
            assert r.status == 400  # not a secret field
        async with s.get(f"{_url(server)}/api/secret") as r:
            assert r.status == 400  # no path


@pytest.mark.asyncio
async def test_get_secret_unconfigured_and_unknown_path(web):
    server, *_ = web
    async with aiohttp.ClientSession() as s:
        # Unconfigured server -> 409.
        async with s.get(f"{_url(server)}/api/secret?path=gateway.gateway_token") as r:
            assert r.status == 409
        await _configure(s, server)
        # Secret leaf under an absent section (tts.gemini is None) -> 404.
        async with s.get(f"{_url(server)}/api/secret?path=tts.gemini.api_key") as r:
            assert r.status == 404


# -------------------- logs ---------------------------------------------------


@pytest.mark.asyncio
async def test_get_logs_all_and_filtered(web):
    server, _, _, logs, *_ = web
    _log(logs, "otto_voice.core.api", "INFO", 20, "core up")
    _log(logs, "otto_voice.media_server.server", "ERROR", 40, "cast failed")
    _log(logs, "otto_voice.orchestration.backends.gateway.hermes", "INFO", 20, "hermes call")
    async with aiohttp.ClientSession() as s:
        async with s.get(f"{_url(server)}/api/logs") as r:
            data = await r.json()
            assert len(data["logs"]) == 3
            assert data["cursor"] == logs.last_seq()
        async with s.get(f"{_url(server)}/api/logs?subsystem=gateway") as r:
            rows = (await r.json())["logs"]
            assert len(rows) == 1 and rows[0]["message"] == "hermes call"
        # Level by name and by number.
        async with s.get(f"{_url(server)}/api/logs?level=ERROR") as r:
            assert len((await r.json())["logs"]) == 1
        async with s.get(f"{_url(server)}/api/logs?level=40") as r:
            assert len((await r.json())["logs"]) == 1
        # Unrecognised level name -> no level filter (all rows).
        async with s.get(f"{_url(server)}/api/logs?level=BOGUS") as r:
            assert len((await r.json())["logs"]) == 3


@pytest.mark.asyncio
async def test_get_logs_bad_limit(web):
    server, *_ = web
    async with aiohttp.ClientSession() as s:
        async with s.get(f"{_url(server)}/api/logs?limit=abc") as r:
            assert r.status == 400


# -------------------- live controls -----------------------------------------


@pytest.mark.asyncio
async def test_controls_blocked_when_unconfigured(web):
    server, *_ = web
    async with aiohttp.ClientSession() as s:
        for path, body in [
            ("mute", {"muted": True}),
            ("volume", {"volume": 50}),
            ("profile", {"profile": "normal"}),
            ("output_device", {"device": "X"}),
            ("test_announcement", {"text": "hi"}),
            ("test_turn", {"text": "hi"}),
        ]:
            async with s.post(f"{_url(server)}/api/control/{path}", json=body) as r:
                assert r.status == 409, path


@pytest.mark.asyncio
async def test_control_mute_volume_profile_device(web):
    server, state, *_ = web
    async with aiohttp.ClientSession() as s:
        await _configure(s, server)
        async with s.post(f"{_url(server)}/api/control/mute", json={"muted": True}) as r:
            assert (await r.json())["muted"] is True
        async with s.post(f"{_url(server)}/api/control/mute", json={}) as r:
            assert r.status == 400
        async with s.post(f"{_url(server)}/api/control/volume", json={"volume": 73}) as r:
            assert (await r.json())["volume"] == 73
        async with s.post(f"{_url(server)}/api/control/volume", json={"volume": 9999}) as r:
            assert r.status == 400
        async with s.post(f"{_url(server)}/api/control/volume", json={}) as r:
            assert r.status == 400
        async with s.post(f"{_url(server)}/api/control/profile", json={"profile": "loud"}) as r:
            assert (await r.json())["profile"] == "loud"
        async with s.post(f"{_url(server)}/api/control/profile", json={"profile": "nope"}) as r:
            assert r.status == 400 and (await r.json())["error"]["code"] == "INVALID_PROFILE"
        async with s.post(f"{_url(server)}/api/control/profile", json={}) as r:
            assert r.status == 400
        async with s.post(f"{_url(server)}/api/control/output_device", json={"device": "Kitchen"}) as r:
            assert (await r.json())["device"] == "Kitchen"
        async with s.post(f"{_url(server)}/api/control/output_device", json={}) as r:
            assert r.status == 400
    assert state.snapshot().muted is True


@pytest.mark.asyncio
async def test_test_announcement_variants(web):
    server, _, _, _, _, _, ann_calls, _ = web
    async with aiohttp.ClientSession() as s:
        await _configure(s, server)
        async with s.post(f"{_url(server)}/api/control/test_announcement", json={"text": "Hi"}) as r:
            assert (await r.json())["queued"] is True
        await s.post(f"{_url(server)}/api/control/test_announcement", json={})
        async with s.post(
            f"{_url(server)}/api/control/test_announcement",
            data="not-json{",
            headers={"Content-Type": "application/json"},
        ) as r:
            assert r.status == 200
    assert "Hi" in ann_calls
    assert any("Otto announcement test" in t for t in ann_calls)


@pytest.mark.asyncio
async def test_test_turn_happy_drop_and_validation(web):
    server, _, _, _, _, _, _, turn_calls = web
    async with aiohttp.ClientSession() as s:
        await _configure(s, server)
        # Optional prompt_template is forwarded to the handler.
        async with s.post(
            f"{_url(server)}/api/control/test_turn",
            json={"text": "hi", "prompt_template": "{t}"},
        ) as r:
            assert (await r.json()) == {"accepted": True, "detail": "started"}
        async with s.post(f"{_url(server)}/api/control/test_turn", json={"text": "drop"}) as r:
            assert (await r.json()) == {"accepted": False, "detail": "busy"}
        async with s.post(f"{_url(server)}/api/control/test_turn", json={}) as r:
            assert r.status == 400
        async with s.post(f"{_url(server)}/api/control/test_turn", json={"text": "   "}) as r:
            assert r.status == 400
    assert turn_calls == [("hi", "{t}"), ("drop", None)]


@pytest.mark.asyncio
async def test_get_test_template(web):
    server, *_ = web
    async with aiohttp.ClientSession() as s:
        async with s.get(f"{_url(server)}/api/test_template") as r:
            data = await r.json()
            assert data["placeholder"] == "[text]"
            assert "[text]" in data["template"]


@pytest.mark.asyncio
async def test_test_turn_unwired_handler_returns_unsupported(tmp_path, free_tcp_port):
    state = StateMachine()
    state.set_configured(True)
    state.transition(RuntimeState.IDLE)
    server = WebAdminServer(
        host="127.0.0.1",
        port=free_tcp_port(),
        state=state,
        config_store=ConfigStore(tmp_path / "r.json"),
        log_buffer=LogRingBuffer(),
        on_reload=lambda _c: asyncio.sleep(0),
        on_restart=lambda: asyncio.sleep(0),
        on_test_announcement=lambda _t: asyncio.sleep(0),
        on_test_turn=None,
    )
    await server.start()
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(f"http://127.0.0.1:{server._port}/api/control/test_turn", json={"text": "hi"}) as r:  # type: ignore[attr-defined]
                assert r.status == 400
                assert (await r.json())["error"]["code"] == "UNSUPPORTED"
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_restart_always_allowed_even_unconfigured(web):
    server, _, _, _, _, restart_calls, _, _ = web
    async with aiohttp.ClientSession() as s:
        async with s.post(f"{_url(server)}/api/control/restart", json={}) as r:
            assert (await r.json())["restarting"] is True
    assert restart_calls["n"] == 1


# -------------------- reload ------------------------------------------------


@pytest.mark.asyncio
async def test_reload_empty_no_persisted_returns_no_config(web):
    server, *_ = web
    async with aiohttp.ClientSession() as s:
        async with s.post(
            f"{_url(server)}/api/control/reload", data="", headers={"Content-Type": "application/json"}
        ) as r:
            assert r.status == 400
            assert (await r.json())["error"]["code"] == "NO_CONFIG"


@pytest.mark.asyncio
async def test_reload_invalid_json_body(web):
    server, *_ = web
    async with aiohttp.ClientSession() as s:
        async with s.post(
            f"{_url(server)}/api/control/reload",
            data="bad{",
            headers={"Content-Type": "application/json", "Content-Length": "4"},
        ) as r:
            assert r.status == 400


@pytest.mark.asyncio
async def test_reload_empty_after_configure_reapplies_persisted(web):
    server, _, _, _, reload_calls, *_ = web
    async with aiohttp.ClientSession() as s:
        await _configure(s, server)
        before = len(reload_calls)
        async with s.post(
            f"{_url(server)}/api/control/reload", data="", headers={"Content-Type": "application/json"}
        ) as r:
            assert r.status == 200
            assert (await r.json())["configured"] is True
    assert len(reload_calls) == before + 1


# -------------------- websocket ---------------------------------------------


@pytest.mark.asyncio
async def test_ws_streams_state_and_logs(web):
    server, state, _, logs, *_ = web
    async with aiohttp.ClientSession() as s:
        async with s.ws_connect(f"ws://127.0.0.1:{server._port}/api/ws") as ws:  # type: ignore[attr-defined]
            first = json.loads(await asyncio.wait_for(ws.receive_str(), timeout=2.0))
            assert first["type"] == "state"
            # Produce a log; the poller should stream it within a few cycles.
            _log(logs, "otto_voice.capture.silence", "INFO", 20, "endpointed")
            saw_logs = False
            for _ in range(20):
                msg = json.loads(await asyncio.wait_for(ws.receive_str(), timeout=2.0))
                if msg["type"] == "logs":
                    assert any(e["message"] == "endpointed" for e in msg["payload"])
                    saw_logs = True
                    break
            assert saw_logs


@pytest.mark.asyncio
async def test_serves_over_https_with_ssl_context(tmp_path, free_tcp_port):
    """When given an SSL context the console serves over HTTPS (needed so
    the browser treats it as a secure context for the mic)."""
    from otto_voice.webadmin.tls import build_ssl_context, ensure_self_signed_cert

    cert = tmp_path / "c.pem"
    key = tmp_path / "k.pem"
    ensure_self_signed_cert(cert, key)
    server = WebAdminServer(
        host="127.0.0.1",
        port=free_tcp_port(),
        state=StateMachine(),
        config_store=ConfigStore(tmp_path / "r.json"),
        log_buffer=LogRingBuffer(),
        on_reload=lambda _c: asyncio.sleep(0),
        on_restart=lambda: asyncio.sleep(0),
        on_test_announcement=lambda _t: asyncio.sleep(0),
        ssl_context=build_ssl_context(cert, key),
    )
    await server.start()
    try:
        async with aiohttp.ClientSession() as s:
            # ssl=False skips verification of the self-signed cert.
            async with s.get(f"https://127.0.0.1:{server._port}/api/health", ssl=False) as r:  # type: ignore[attr-defined]
                assert (await r.json()) == {"status": "ok"}
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_stop_without_start_is_noop(free_tcp_port):
    server = WebAdminServer(
        host="127.0.0.1",
        port=free_tcp_port(),
        state=StateMachine(),
        config_store=ConfigStore(Path("/tmp/_unused_web.json")),
        log_buffer=LogRingBuffer(),
        on_reload=lambda _c: asyncio.sleep(0),
        on_restart=lambda: asyncio.sleep(0),
        on_test_announcement=lambda _t: asyncio.sleep(0),
    )
    await server.stop()  # no runner -> short-circuit


# -------------------- microphone injection websocket ------------------------


def _mic_server(free_tcp_port, *, start_ok=True):
    """Build a WebAdminServer wired with recording mic callbacks."""
    rec = {"start": 0, "stop": 0, "frames": [], "force": None, "wake": None}

    async def on_start(force, wake):
        rec["start"] += 1
        rec["force"] = force
        rec["wake"] = wake
        return start_ok

    async def on_frame(pcm):
        rec["frames"].append(pcm)

    async def on_stop():
        rec["stop"] += 1

    server = WebAdminServer(
        host="127.0.0.1",
        port=free_tcp_port(),
        state=StateMachine(),
        config_store=ConfigStore(Path("/tmp/_mic_unused.json")),
        log_buffer=LogRingBuffer(),
        on_reload=lambda _c: asyncio.sleep(0),
        on_restart=lambda: asyncio.sleep(0),
        on_test_announcement=lambda _t: asyncio.sleep(0),
        on_mic_start=on_start,
        on_mic_frame=on_frame,
        on_mic_stop=on_stop,
    )
    return server, rec


@pytest.mark.asyncio
async def test_mic_ws_streams_frames_and_stops(free_tcp_port):
    server, rec = _mic_server(free_tcp_port)
    await server.start()
    try:
        async with aiohttp.ClientSession() as s:
            async with s.ws_connect(f"ws://127.0.0.1:{server._port}/api/mic") as ws:  # type: ignore[attr-defined]
                assert json.loads(await asyncio.wait_for(ws.receive_str(), 2.0)) == {"type": "started"}
                await ws.send_bytes(b"\x01\x02\x03\x04")
                await ws.send_str("noise")  # non-stop text is ignored
                await ws.send_str("stop")
                await asyncio.wait_for(ws.receive(), 2.0)  # server closes after stop
    finally:
        await server.stop()
    assert rec["start"] == 1 and rec["stop"] == 1
    assert rec["frames"] == [b"\x01\x02\x03\x04"]
    assert rec["force"] is False  # no ?force -> not forced
    assert rec["wake"] is False  # no ?wake -> capture immediately (wake bypassed)


@pytest.mark.asyncio
async def test_mic_ws_force_query_param(free_tcp_port):
    server, rec = _mic_server(free_tcp_port)
    await server.start()
    try:
        async with aiohttp.ClientSession() as s:
            async with s.ws_connect(f"ws://127.0.0.1:{server._port}/api/mic?force=1") as ws:  # type: ignore[attr-defined]
                await asyncio.wait_for(ws.receive_str(), 2.0)
                await ws.send_str("stop")
                await asyncio.wait_for(ws.receive(), 2.0)
    finally:
        await server.stop()
    assert rec["force"] is True


@pytest.mark.asyncio
async def test_mic_ws_wake_query_param(free_tcp_port):
    """@req WEB-R55: ?wake=1 routes the mic through wake-word detection."""
    server, rec = _mic_server(free_tcp_port)
    await server.start()
    try:
        async with aiohttp.ClientSession() as s:
            async with s.ws_connect(f"ws://127.0.0.1:{server._port}/api/mic?wake=1") as ws:  # type: ignore[attr-defined]
                await asyncio.wait_for(ws.receive_str(), 2.0)
                await ws.send_str("stop")
                await asyncio.wait_for(ws.receive(), 2.0)
    finally:
        await server.stop()
    assert rec["wake"] is True and rec["force"] is False


@pytest.mark.asyncio
async def test_mic_ws_stop_on_disconnect(free_tcp_port):
    server, rec = _mic_server(free_tcp_port)
    await server.start()
    try:
        async with aiohttp.ClientSession() as s:
            ws = await s.ws_connect(f"ws://127.0.0.1:{server._port}/api/mic")  # type: ignore[attr-defined]
            await asyncio.wait_for(ws.receive_str(), 2.0)
            await ws.send_bytes(b"\x00\x00")
            await ws.close()  # disconnect without "stop"
            await asyncio.sleep(0.05)
    finally:
        await server.stop()
    assert rec["stop"] == 1 and rec["frames"] == [b"\x00\x00"]


@pytest.mark.asyncio
async def test_mic_ws_busy_when_start_declines(free_tcp_port):
    server, rec = _mic_server(free_tcp_port, start_ok=False)
    await server.start()
    try:
        async with aiohttp.ClientSession() as s:
            async with s.ws_connect(f"ws://127.0.0.1:{server._port}/api/mic") as ws:  # type: ignore[attr-defined]
                msg = json.loads(await asyncio.wait_for(ws.receive_str(), 2.0))
                assert msg == {"type": "error", "detail": "busy"}
    finally:
        await server.stop()
    assert rec["stop"] == 0  # not started -> not stopped


@pytest.mark.asyncio
async def test_mic_ws_unavailable_without_handlers(web):
    server, *_ = web  # default fixture wires no mic handlers
    async with aiohttp.ClientSession() as s:
        async with s.ws_connect(f"ws://127.0.0.1:{server._port}/api/mic") as ws:  # type: ignore[attr-defined]
            msg = json.loads(await asyncio.wait_for(ws.receive_str(), 2.0))
            assert msg["type"] == "error" and "not available" in msg["detail"]


# -------------------- websocket branch coverage via fake ws -----------------


class _FakeWS:
    """Minimal stand-in for aiohttp's WebSocketResponse so the `_ws`
    loop branches can be driven deterministically."""

    def __init__(self, *, fail_at=None, close_at=None, on_send=None):
        self.closed = False
        self.sent: list = []
        self._fail_at = fail_at
        self._close_at = close_at
        self._on_send = on_send

    async def prepare(self, _req):
        return None

    async def send_json(self, payload):
        self.sent.append(payload)
        n = len(self.sent)
        if self._on_send is not None:
            self._on_send(n)
        if self._fail_at is not None and n >= self._fail_at:
            raise ConnectionResetError("client gone")
        if self._close_at is not None and n >= self._close_at:
            self.closed = True


def _ws_server(tmp_path, logs):
    return WebAdminServer(
        host="127.0.0.1",
        port=1,
        state=StateMachine(),
        config_store=ConfigStore(tmp_path / "r.json"),
        log_buffer=logs,
        on_reload=lambda _c: asyncio.sleep(0),
        on_restart=lambda: asyncio.sleep(0),
        on_test_announcement=lambda _t: asyncio.sleep(0),
        poll_interval=0.0,
    )


@pytest.mark.asyncio
async def test_ws_loop_streams_then_exits_on_close(monkeypatch, tmp_path):
    """Covers entries-true, entries-false, both sends, exit via ws.closed."""
    logs = LogRingBuffer()

    def _on_send(n):
        if n == 1:  # after the first (initial state) send, produce a log
            _log(logs, "otto_voice.core.api", "INFO", 20, "later")

    fake = _FakeWS(close_at=4, on_send=_on_send)
    server = _ws_server(tmp_path, logs)
    monkeypatch.setattr("otto_voice.webadmin.server.web.WebSocketResponse", lambda **k: fake)
    await server._ws(object())  # type: ignore[arg-type]
    types = [m["type"] for m in fake.sent]
    assert types[0] == "state"
    assert "logs" in types  # the produced log was streamed


@pytest.mark.asyncio
async def test_ws_loop_exits_when_log_send_fails(monkeypatch, tmp_path):
    """Covers entries-true with a failing logs send -> `if ok` false branch
    skips the trailing state send and the loop exits."""
    logs = LogRingBuffer()

    def _on_send(n):
        if n == 1:
            _log(logs, "otto_voice.core.api", "INFO", 20, "later")

    fake = _FakeWS(fail_at=2, on_send=_on_send)
    server = _ws_server(tmp_path, logs)
    monkeypatch.setattr("otto_voice.webadmin.server.web.WebSocketResponse", lambda **k: fake)
    await server._ws(object())  # type: ignore[arg-type]
    # First state send ok, logs send raised -> only two send attempts.
    assert [m["type"] for m in fake.sent] == ["state", "logs"]


@pytest.mark.asyncio
async def test_ws_loop_initial_send_failure_skips_loop(monkeypatch, tmp_path):
    """Covers the initial `_send` returning False (while never entered)."""
    logs = LogRingBuffer()
    fake = _FakeWS(fail_at=1)
    server = _ws_server(tmp_path, logs)
    monkeypatch.setattr("otto_voice.webadmin.server.web.WebSocketResponse", lambda **k: fake)
    await server._ws(object())  # type: ignore[arg-type]
    assert len(fake.sent) == 1  # only the failed initial state send


# -------------------- hermes session picker (ORCH-R6B) ----------------------


@pytest.mark.asyncio
async def test_hermes_sessions_unconfigured_returns_409(web):
    """@req WEB-R53 @req ORCH-R6B: the picker needs a configured gateway."""
    server, *_ = web
    async with aiohttp.ClientSession() as s:
        async with s.get(f"{_url(server)}/api/hermes/sessions") as r:
            assert r.status == 409


@pytest.mark.asyncio
async def test_hermes_sessions_rejects_non_hermes_provider(web):
    """@req ORCH-R6B: the picker only applies to the Hermes provider."""
    server, *_ = web
    async with aiohttp.ClientSession() as s:
        await _configure(s, server)  # default provider = openclaw
        async with s.get(f"{_url(server)}/api/hermes/sessions") as r:
            assert r.status == 400
            assert (await r.json())["error"]["code"] == "NOT_HERMES"


@pytest.mark.asyncio
async def test_hermes_sessions_unwired_handler_returns_unsupported(web):
    """@req ORCH-R6B: hermes provider but no wired fetcher -> UNSUPPORTED."""
    server, *_ = web
    async with aiohttp.ClientSession() as s:
        async with s.post(
            f"{_url(server)}/api/control/reload",
            json=_bootstrap_payload(gateway={
                "base_url": "http://x", "gateway_token": "T", "session_key": "S",
                "gateway_provider": "hermes",
            }),
        ) as r:
            assert r.status == 200
        async with s.get(f"{_url(server)}/api/hermes/sessions") as r:
            assert r.status == 400
            assert (await r.json())["error"]["code"] == "UNSUPPORTED"


@pytest.mark.asyncio
async def test_hermes_sessions_ok_and_unreachable(tmp_path, free_tcp_port):
    """@req WEB-R53 @req ORCH-R6B: with a wired fetcher, success returns
    options + the selected id; a failed fetch maps to 502."""
    state = StateMachine()
    store = ConfigStore(tmp_path / "r.json")
    handler_result = {
        "v": {"ok": True, "sessions": [{"id": "A", "title": "Fam", "label": "Fam"}]}
    }

    async def on_reload(cfg):
        state.set_configured(True, degraded=False)
        if state.state == RuntimeState.UNCONFIGURED:
            state.transition(RuntimeState.IDLE)

    async def on_hermes():
        return handler_result["v"]

    server = WebAdminServer(
        host="127.0.0.1", port=free_tcp_port(), state=state, config_store=store,
        log_buffer=LogRingBuffer(),
        on_reload=on_reload,
        on_restart=lambda: asyncio.sleep(0),
        on_test_announcement=lambda _t: asyncio.sleep(0),
        on_hermes_sessions=on_hermes,
    )
    await server.start()
    base = f"http://127.0.0.1:{server._port}"  # type: ignore[attr-defined]
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(f"{base}/api/control/reload", json=_bootstrap_payload(gateway={
                "base_url": "http://x", "gateway_token": "T", "session_key": "S",
                "gateway_provider": "hermes", "hermes_session_id": "A",
            })) as r:
                assert r.status == 200
            async with s.get(f"{base}/api/hermes/sessions") as r:
                assert r.status == 200
                body = await r.json()
                assert body["selected"] == "A"
                assert body["sessions"][0]["id"] == "A"
            handler_result["v"] = {"ok": False, "detail": "boom"}
            async with s.get(f"{base}/api/hermes/sessions") as r:
                assert r.status == 502
                assert (await r.json())["error"]["code"] == "HERMES_UNREACHABLE"
    finally:
        await server.stop()
