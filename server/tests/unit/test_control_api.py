"""Control API tests.

Spins the real ControlApi on a free port using a real StateMachine and
ConfigStore. The bootstrap/restart/test-announcement handlers are
recorded callables. Verifies every endpoint, every error path, and the
WS /events stream.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import aiohttp
import pytest

from otto_voice.core.api import ControlApi
from otto_voice.core.config import ConfigStore, RuntimeConfig


def _run_coro(coro):
    """Run a coroutine on a private event loop (order-independent)."""
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()
from otto_voice.core.state import RuntimeState, StateMachine


def _bootstrap_payload(**over):
    p = {
        "gateway": {
            "base_url": "http://x",
            "gateway_token": "T",
            "session_key": "S",
        },
        "audio_understanding": {"backend": "gemini", "gemini": {"api_key": "K"}},
        "tts": {"backend": "elevenlabs", "elevenlabs": {"api_key": "K", "voice_id": "v"}},
        "playback": {"default_device": "Living Room", "default_profile": "normal"},
        "room": {"id": "lr", "name": "Living Room"},
    }
    p.update(over)
    return p


@pytest.fixture
async def api_server(tmp_path: Path, free_tcp_port):
    state = StateMachine()
    store = ConfigStore(tmp_path / "runtime.json")
    bootstrap_calls: list[RuntimeConfig] = []
    restart_calls = {"n": 0}
    test_calls: list[str] = []

    async def on_bootstrap(cfg):
        bootstrap_calls.append(cfg)
        # Reflect the configured-state mark, mimicking main.App
        state.set_configured(True, degraded=False)
        if state.state == RuntimeState.UNCONFIGURED:
            state.transition(RuntimeState.IDLE)

    async def on_restart():
        restart_calls["n"] += 1

    async def on_test(text):
        test_calls.append(text)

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
    yield api, state, store, bootstrap_calls, restart_calls, test_calls
    await api.stop()


def _base_url(api: ControlApi) -> str:
    return f"http://127.0.0.1:{api._port}"  # type: ignore[attr-defined]


# -------------------- /healthz, /state --------------------------------------


@pytest.mark.asyncio
async def test_healthz_returns_ok(api_server):
    api, *_ = api_server
    async with aiohttp.ClientSession() as s:
        async with s.get(f"{_base_url(api)}/healthz") as r:
            assert r.status == 200
            assert (await r.json()) == {"status": "ok"}


@pytest.mark.asyncio
async def test_state_endpoint_returns_snapshot(api_server):
    api, state, *_ = api_server
    async with aiohttp.ClientSession() as s:
        async with s.get(f"{_base_url(api)}/state") as r:
            assert r.status == 200
            payload = await r.json()
            assert payload["state"] == "UNCONFIGURED"


# -------------------- /bootstrap, /reload -----------------------------------


@pytest.mark.asyncio
async def test_bootstrap_accepts_valid_payload(api_server):
    api, state, store, calls, _, _ = api_server
    async with aiohttp.ClientSession() as s:
        async with s.post(f"{_base_url(api)}/bootstrap", json=_bootstrap_payload()) as r:
            assert r.status == 200
            data = await r.json()
            assert data["accepted"] is True
            assert data["configured"] is True
    assert len(calls) == 1
    assert state.state == RuntimeState.IDLE


@pytest.mark.asyncio
async def test_bootstrap_rejects_invalid_json(api_server):
    api, *_ = api_server
    async with aiohttp.ClientSession() as s:
        async with s.post(
            f"{_base_url(api)}/bootstrap",
            data="not-json{",
            headers={"Content-Type": "application/json"},
        ) as r:
            assert r.status == 400
            data = await r.json()
            assert data["error"]["code"] == "BAD_REQUEST"


@pytest.mark.asyncio
async def test_bootstrap_rejects_invalid_schema(api_server):
    api, *_ = api_server
    async with aiohttp.ClientSession() as s:
        # Missing required Hermes gateway fields
        async with s.post(f"{_base_url(api)}/bootstrap", json={"gateway": {}}) as r:
            assert r.status == 400
            data = await r.json()
            assert data["error"]["code"] == "INVALID_CONFIG"


@pytest.mark.asyncio
async def test_reload_with_partial_payload_re_applies(api_server):
    api, state, store, calls, *_ = api_server
    async with aiohttp.ClientSession() as s:
        await s.post(f"{_base_url(api)}/bootstrap", json=_bootstrap_payload())
        async with s.post(f"{_base_url(api)}/reload", json=_bootstrap_payload()) as r:
            assert r.status == 200


@pytest.mark.asyncio
async def test_reload_no_payload_loads_persisted(api_server):
    api, state, store, calls, *_ = api_server
    async with aiohttp.ClientSession() as s:
        await s.post(f"{_base_url(api)}/bootstrap", json=_bootstrap_payload())
        # Empty body
        async with s.post(f"{_base_url(api)}/reload", data="", headers={"Content-Type": "application/json"}) as r:
            # When body empty, can_read_body is False → loads from disk
            assert r.status == 200


@pytest.mark.asyncio
async def test_reload_no_payload_no_persisted_returns_400(tmp_path: Path, free_tcp_port):
    state = StateMachine()
    store = ConfigStore(tmp_path / "runtime.json")  # nothing persisted
    api = ControlApi(
        host="127.0.0.1",
        port=free_tcp_port(),
        state=state,
        config_store=store,
        on_bootstrap=lambda _c: asyncio.sleep(0),
        on_restart=lambda: asyncio.sleep(0),
        on_test_announcement=lambda _t: asyncio.sleep(0),
    )
    await api.start()
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(f"http://127.0.0.1:{api._port}/reload", data="", headers={"Content-Type": "application/json"}) as r:  # type: ignore[attr-defined]
                assert r.status == 400
                data = await r.json()
                assert data["error"]["code"] == "NO_CONFIG"
    finally:
        await api.stop()


@pytest.mark.asyncio
async def test_reload_invalid_json_body_400(api_server):
    api, *_ = api_server
    async with aiohttp.ClientSession() as s:
        async with s.post(
            f"{_base_url(api)}/reload",
            data="bad{",
            headers={"Content-Type": "application/json", "Content-Length": "4"},
        ) as r:
            assert r.status == 400


@pytest.mark.asyncio
async def test_reload_invalid_schema_body_400(api_server):
    api, *_ = api_server
    async with aiohttp.ClientSession() as s:
        async with s.post(f"{_base_url(api)}/reload", json={"gateway": {}}) as r:
            assert r.status == 400


# -------------------- /control/* require configured -------------------------


@pytest.mark.asyncio
async def test_control_endpoints_blocked_when_unconfigured(api_server):
    api, *_ = api_server
    async with aiohttp.ClientSession() as s:
        for path, body in [
            ("control/mute", {"muted": True}),
            ("control/profile", {"profile": "normal"}),
            ("control/output_device", {"device": "X"}),
            ("control/volume", {"volume": 50}),
            ("control/test_announcement", {"text": "hi"}),
        ]:
            async with s.post(f"{_base_url(api)}/{path}", json=body) as r:
                assert r.status == 409, path


# -------------------- /control/* happy paths and validation -----------------


@pytest.mark.asyncio
async def test_control_mute_set_and_unset(api_server):
    api, state, *_ = api_server
    async with aiohttp.ClientSession() as s:
        await s.post(f"{_base_url(api)}/bootstrap", json=_bootstrap_payload())
        async with s.post(f"{_base_url(api)}/control/mute", json={"muted": True}) as r:
            assert (await r.json())["muted"] is True
        async with s.post(f"{_base_url(api)}/control/mute", json={"muted": False}) as r:
            assert (await r.json())["muted"] is False


@pytest.mark.asyncio
async def test_control_mute_missing_field_400(api_server):
    api, *_ = api_server
    async with aiohttp.ClientSession() as s:
        await s.post(f"{_base_url(api)}/bootstrap", json=_bootstrap_payload())
        async with s.post(f"{_base_url(api)}/control/mute", json={}) as r:
            assert r.status == 400


@pytest.mark.asyncio
async def test_control_profile_valid_and_invalid(api_server):
    api, *_ = api_server
    async with aiohttp.ClientSession() as s:
        await s.post(f"{_base_url(api)}/bootstrap", json=_bootstrap_payload())
        async with s.post(f"{_base_url(api)}/control/profile", json={"profile": "loud"}) as r:
            assert (await r.json())["profile"] == "loud"
        async with s.post(f"{_base_url(api)}/control/profile", json={"profile": "ear-shattering"}) as r:
            assert r.status == 400
            assert (await r.json())["error"]["code"] == "INVALID_PROFILE"
        async with s.post(f"{_base_url(api)}/control/profile", json={}) as r:
            assert r.status == 400


@pytest.mark.asyncio
async def test_control_output_device_set(api_server):
    api, *_ = api_server
    async with aiohttp.ClientSession() as s:
        await s.post(f"{_base_url(api)}/bootstrap", json=_bootstrap_payload())
        async with s.post(f"{_base_url(api)}/control/output_device", json={"device": "Kitchen"}) as r:
            assert (await r.json())["device"] == "Kitchen"
        async with s.post(f"{_base_url(api)}/control/output_device", json={}) as r:
            assert r.status == 400


@pytest.mark.asyncio
async def test_control_volume_in_range_and_out_of_range(api_server):
    api, *_ = api_server
    async with aiohttp.ClientSession() as s:
        await s.post(f"{_base_url(api)}/bootstrap", json=_bootstrap_payload())
        async with s.post(f"{_base_url(api)}/control/volume", json={"volume": 73}) as r:
            assert (await r.json())["volume"] == 73
        async with s.post(f"{_base_url(api)}/control/volume", json={"volume": 9999}) as r:
            assert r.status == 400
        async with s.post(f"{_base_url(api)}/control/volume", json={"volume": -1}) as r:
            assert r.status == 400
        async with s.post(f"{_base_url(api)}/control/volume", json={}) as r:
            assert r.status == 400


@pytest.mark.asyncio
async def test_control_test_announcement_text_provided_and_default(api_server):
    api, _, _, _, _, test_calls = api_server
    async with aiohttp.ClientSession() as s:
        await s.post(f"{_base_url(api)}/bootstrap", json=_bootstrap_payload())
        await s.post(f"{_base_url(api)}/control/test_announcement", json={"text": "Hi"})
        await s.post(f"{_base_url(api)}/control/test_announcement", json={})
    assert "Hi" in test_calls
    assert any("Otto announcement test" in t for t in test_calls)


@pytest.mark.asyncio
async def test_control_test_announcement_invalid_json_uses_default(api_server):
    """When the body is non-JSON, the handler swallows and uses the
    default text."""
    api, _, _, _, _, test_calls = api_server
    async with aiohttp.ClientSession() as s:
        await s.post(f"{_base_url(api)}/bootstrap", json=_bootstrap_payload())
        async with s.post(
            f"{_base_url(api)}/control/test_announcement",
            data="not-json{",
            headers={"Content-Type": "application/json"},
        ) as r:
            assert r.status == 200
    assert any("Otto announcement test" in t for t in test_calls)


@pytest.mark.asyncio
async def test_control_restart_invokes_handler(api_server):
    api, _, _, _, restart_calls, _ = api_server
    async with aiohttp.ClientSession() as s:
        await s.post(f"{_base_url(api)}/bootstrap", json=_bootstrap_payload())
        async with s.post(f"{_base_url(api)}/control/restart", json={}) as r:
            assert (await r.json())["restarting"] is True
    assert restart_calls["n"] == 1


# -------------------- WS /events -------------------------------------------


@pytest.mark.asyncio
async def test_ws_events_sends_initial_state_then_diffs(api_server):
    api, state, *_ = api_server
    async with aiohttp.ClientSession() as s:
        async with s.ws_connect(f"ws://127.0.0.1:{api._port}/events") as ws:  # type: ignore[attr-defined]
            initial = json.loads(await asyncio.wait_for(ws.receive_str(), timeout=2.0))
            assert initial["type"] == "state"
            assert initial["payload"]["state"] == "UNCONFIGURED"

            # Trigger a state change after the WS is connected.
            state.transition(RuntimeState.IDLE)
            state.set_volume(33)

            # Drain a couple of follow-up events. The first one fires from
            # the listener thread via run_coroutine_threadsafe, so we just
            # collect for a short window.
            seen_volume = False
            for _ in range(5):
                try:
                    msg = await asyncio.wait_for(ws.receive_str(), timeout=1.0)
                except asyncio.TimeoutError:
                    break
                payload = json.loads(msg)["payload"]
                if payload.get("volume") == 33:
                    seen_volume = True
                    break
            assert seen_volume


@pytest.mark.asyncio
async def test_ws_events_close_drops_client(api_server):
    api, state, *_ = api_server
    async with aiohttp.ClientSession() as s:
        ws = await s.ws_connect(f"ws://127.0.0.1:{api._port}/events")  # type: ignore[attr-defined]
        await ws.receive()
        await ws.close()
    # After close, state changes don't crash the server even though
    # _safe_send still iterates the (now-emptied) client set.
    state.transition(RuntimeState.IDLE)
    state.set_volume(50)


def test_safe_send_handles_closed_ws(monkeypatch):
    """_safe_send must swallow exceptions on the listener path."""
    api = ControlApi(
        host="127.0.0.1",
        port=1,
        state=StateMachine(),
        config_store=ConfigStore(Path("/tmp/_unused.json")),
        on_bootstrap=lambda _c: asyncio.sleep(0),
        on_restart=lambda: asyncio.sleep(0),
        on_test_announcement=lambda _t: asyncio.sleep(0),
    )

    class _BoomWs:
        closed = False

        async def send_json(self, payload):
            raise RuntimeError("dead")

    _run_coro(api._safe_send(_BoomWs(), {"x": 1}))


def test_safe_send_skips_already_closed_ws():
    api = ControlApi(
        host="127.0.0.1",
        port=1,
        state=StateMachine(),
        config_store=ConfigStore(Path("/tmp/_unused.json")),
        on_bootstrap=lambda _c: asyncio.sleep(0),
        on_restart=lambda: asyncio.sleep(0),
        on_test_announcement=lambda _t: asyncio.sleep(0),
    )

    class _ClosedWs:
        closed = True

        async def send_json(self, payload):
            raise AssertionError("send_json must not be called on a closed ws")

    _run_coro(api._safe_send(_ClosedWs(), {"x": 1}))


def test_on_state_change_no_loop_swallowed():
    """When called outside a running loop, the listener short-circuits."""
    api = ControlApi(
        host="127.0.0.1",
        port=1,
        state=StateMachine(),
        config_store=ConfigStore(Path("/tmp/_unused.json")),
        on_bootstrap=lambda _c: asyncio.sleep(0),
        on_restart=lambda: asyncio.sleep(0),
        on_test_announcement=lambda _t: asyncio.sleep(0),
    )
    # No loop is running here; this should NOT raise.
    api._on_state_change(api._state.snapshot())  # type: ignore[attr-defined]


def test_on_state_change_get_event_loop_raises(monkeypatch):
    """asyncio.get_event_loop raising RuntimeError is swallowed."""
    api = ControlApi(
        host="127.0.0.1",
        port=1,
        state=StateMachine(),
        config_store=ConfigStore(Path("/tmp/_unused.json")),
        on_bootstrap=lambda _c: asyncio.sleep(0),
        on_restart=lambda: asyncio.sleep(0),
        on_test_announcement=lambda _t: asyncio.sleep(0),
    )

    def _boom():
        raise RuntimeError("no loop")

    monkeypatch.setattr("otto_voice.core.api.asyncio.get_event_loop", _boom)
    api._on_state_change(api._state.snapshot())  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_stop_without_start_is_noop_on_api(free_tcp_port):
    """ControlApi.stop() before start() should not raise — the
    `if self._runner:` branch short-circuits."""
    api = ControlApi(
        host="127.0.0.1",
        port=free_tcp_port(),
        state=StateMachine(),
        config_store=ConfigStore(Path("/tmp/_unused.json")),
        on_bootstrap=lambda _c: asyncio.sleep(0),
        on_restart=lambda: asyncio.sleep(0),
        on_test_announcement=lambda _t: asyncio.sleep(0),
    )
    await api.stop()  # No runner, no site


@pytest.mark.asyncio
async def test_ws_events_breaks_on_error_message(api_server, monkeypatch):
    """The async-for loop breaks on a WSMsgType.ERROR message."""
    api, *_ = api_server

    # We can't make the client send an ERROR message, but we can patch
    # the WS receive iterator on the server side. Instead, we directly
    # invoke the handler with a stub request whose ws emits ERROR.
    from aiohttp import WSMessage, WSMsgType

    class _Req:
        pass

    class _WS:
        closed = False

        async def prepare(self, _r):
            return None

        async def send_json(self, _payload):
            return None

        def __aiter__(self):
            self._step = 0
            return self

        async def __anext__(self):
            self._step += 1
            if self._step == 1:
                # First a benign message — exercises the "not ERROR" branch
                return WSMessage(WSMsgType.TEXT, "ping", None)
            if self._step == 2:
                # Then ERROR — exercises the break
                return WSMessage(WSMsgType.ERROR, None, None)
            raise StopAsyncIteration

    monkeypatch.setattr("otto_voice.core.api.web.WebSocketResponse", lambda **k: _WS())
    await api._events_ws(_Req())  # type: ignore[attr-defined]


# -------------------- /control/test_turn (CORE-R86) -------------------------


@pytest.fixture
async def turn_api_server(tmp_path: Path, free_tcp_port):
    """ControlApi with a wired test-turn handler."""
    state = StateMachine()
    store = ConfigStore(tmp_path / "runtime_turn.json")
    turn_calls: list[str] = []

    async def on_bootstrap(cfg):
        state.set_configured(True, degraded=False)
        if state.state == RuntimeState.UNCONFIGURED:
            state.transition(RuntimeState.IDLE)

    async def on_restart():
        pass

    async def on_test(text):
        pass

    async def on_test_turn(text: str, template: str | None = None) -> dict:
        turn_calls.append((text, template))
        # "drop" simulates a turn the handler could not start (e.g. busy).
        if text == "drop":
            return {"accepted": False, "detail": "busy"}
        return {"accepted": True, "detail": "started"}

    api = ControlApi(
        host="127.0.0.1",
        port=free_tcp_port(),
        state=state,
        config_store=store,
        on_bootstrap=on_bootstrap,
        on_restart=on_restart,
        on_test_announcement=on_test,
        on_test_turn=on_test_turn,
    )
    await api.start()
    yield api, turn_calls
    await api.stop()


@pytest.mark.asyncio
async def test_control_test_turn_blocked_when_unconfigured(turn_api_server):
    """@req CORE-R86: test_turn requires a configured server."""
    api, _ = turn_api_server
    async with aiohttp.ClientSession() as s:
        async with s.post(f"{_base_url(api)}/control/test_turn", json={"text": "hi"}) as r:
            assert r.status == 409


@pytest.mark.asyncio
async def test_control_test_turn_happy_returns_result(turn_api_server):
    """@req CORE-R86: text (and optional template) reach the handler; the
    handler's result dict is returned verbatim."""
    api, turn_calls = turn_api_server
    async with aiohttp.ClientSession() as s:
        await s.post(f"{_base_url(api)}/bootstrap", json=_bootstrap_payload())
        async with s.post(
            f"{_base_url(api)}/control/test_turn",
            json={"text": "hi", "prompt_template": "{tmpl}"},
        ) as r:
            assert r.status == 200
            assert (await r.json()) == {"accepted": True, "detail": "started"}
    assert turn_calls == [("hi", "{tmpl}")]


@pytest.mark.asyncio
async def test_control_test_turn_dropped_turn_not_accepted(turn_api_server):
    """@req CORE-R86: a turn the handler could not start reports
    accepted=False."""
    api, _ = turn_api_server
    async with aiohttp.ClientSession() as s:
        await s.post(f"{_base_url(api)}/bootstrap", json=_bootstrap_payload())
        async with s.post(f"{_base_url(api)}/control/test_turn", json={"text": "drop"}) as r:
            assert r.status == 200
            assert (await r.json()) == {"accepted": False, "detail": "busy"}


@pytest.mark.asyncio
async def test_control_test_turn_missing_or_empty_text_400(turn_api_server):
    """@req CORE-R86: text is required and must be non-empty."""
    api, turn_calls = turn_api_server
    async with aiohttp.ClientSession() as s:
        await s.post(f"{_base_url(api)}/bootstrap", json=_bootstrap_payload())
        async with s.post(f"{_base_url(api)}/control/test_turn", json={}) as r:
            assert r.status == 400
        async with s.post(f"{_base_url(api)}/control/test_turn", json={"text": "   "}) as r:
            assert r.status == 400
    assert turn_calls == []


@pytest.mark.asyncio
async def test_control_test_turn_unwired_handler_400(api_server):
    """@req CORE-R86: without a wired handler the endpoint reports
    UNSUPPORTED (the default api_server fixture passes no on_test_turn)."""
    api, *_ = api_server
    async with aiohttp.ClientSession() as s:
        await s.post(f"{_base_url(api)}/bootstrap", json=_bootstrap_payload())
        async with s.post(f"{_base_url(api)}/control/test_turn", json={"text": "hi"}) as r:
            assert r.status == 400
            assert (await r.json())["error"]["code"] == "UNSUPPORTED"
