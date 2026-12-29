import json

import pytest
from aiohttp import web

from otto_voice.orchestration.backends.gateway import (
    GatewayAuthError,
    GatewayError,
    GatewayHttpConnector,
    GatewaySessionError,
    VoiceEvent,
)


@pytest.fixture
async def server(aiohttp_unused_port):
    state = {
        "requests": [],
        "status": 200,
        "body": {"choices": [{"message": {"content": "hi back"}}]},
    }

    async def handler(request: web.Request) -> web.Response:
        body = await request.json()
        state["requests"].append(
            {
                "auth": request.headers.get("Authorization"),
                "session_key": request.headers.get("x-hermes-session-key"),
                "json": body,
            }
        )
        return web.json_response(state["body"], status=state["status"])

    async def sessions_handler(request: web.Request) -> web.Response:
        return web.json_response({"sessions": []})

    app = web.Application()
    app.router.add_post("/v1/chat/completions", handler)
    app.router.add_get("/api/sessions", sessions_handler)
    runner = web.AppRunner(app)
    await runner.setup()
    port = aiohttp_unused_port()
    site = web.TCPSite(runner, "127.0.0.1", port)
    await site.start()
    try:
        yield port, state
    finally:
        await runner.cleanup()


@pytest.fixture
def aiohttp_unused_port():
    import socket

    def _get():
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        return port

    return _get


@pytest.mark.asyncio
async def test_submit_returns_reply(server):
    port, state = server
    conn = GatewayHttpConnector(f"http://127.0.0.1:{port}", "tok123")
    reply = await conn.submit_voice_event("S1", VoiceEvent(text="hello"))
    assert reply.text == "hi back"
    assert reply.conversation_continue is False
    assert state["requests"][0]["session_key"] == "S1"
    assert state["requests"][0]["auth"] == "Bearer tok123"
    assert state["requests"][0]["json"]["model"] == "hermes-agent"
    content = state["requests"][0]["json"]["messages"][0]["content"]
    assert content.startswith("hello\n\n[VOICE_INTERCOM_INSTRUCTION:")


@pytest.mark.asyncio
async def test_submit_uses_configured_timeout_and_explicit_budget_override(server):
    """The connector's `timeout_ms` is the default per-call budget, and an
    explicit `budget_ms` overrides it."""
    port, state = server
    conn = GatewayHttpConnector(f"http://127.0.0.1:{port}", "tok", timeout_ms=7000)
    assert conn._timeout_ms == 7000  # type: ignore[attr-defined]
    # Explicit per-call budget exercises the override branch.
    reply = await conn.submit_voice_event("S1", VoiceEvent(text="hi"), budget_ms=9000)
    assert reply.text == "hi back"


@pytest.mark.asyncio
async def test_submit_logs_prompt_and_reply(server, caplog):
    """The connector logs both the prompt text sent to the gateway and
    the reply text received, so they surface in the Control Web Console
    'gateway' log lane."""
    import logging

    port, state = server
    state["body"] = {"choices": [{"message": {"content": "the answer"}}]}
    conn = GatewayHttpConnector(f"http://127.0.0.1:{port}", "tok")
    with caplog.at_level(logging.INFO, logger="otto_voice.orchestration.backends.gateway.connector"):
        await conn.submit_voice_event("S1", VoiceEvent(text="what time is it?"))
    messages = [r.getMessage() for r in caplog.records]
    assert any("prompt -> " in m and "what time is it?" in m for m in messages)
    assert any("reply <- " in m and "the answer" in m for m in messages)


@pytest.mark.asyncio
async def test_auth_error(server):
    port, state = server
    state["status"] = 401
    state["body"] = {"error": "no"}
    conn = GatewayHttpConnector(f"http://127.0.0.1:{port}", "tok")
    with pytest.raises(GatewayAuthError):
        await conn.submit_voice_event("S1", VoiceEvent(text="hi"))


@pytest.mark.asyncio
async def test_session_error(server):
    port, state = server
    state["status"] = 404
    state["body"] = {"error": "missing"}
    conn = GatewayHttpConnector(f"http://127.0.0.1:{port}", "tok")
    with pytest.raises(GatewaySessionError):
        await conn.submit_voice_event("missing-sess", VoiceEvent(text="hi"))


@pytest.mark.asyncio
async def test_bad_response_shape(server):
    port, state = server
    state["body"] = {"oops": True}
    conn = GatewayHttpConnector(f"http://127.0.0.1:{port}", "tok")
    with pytest.raises(GatewayError):
        await conn.submit_voice_event("S1", VoiceEvent(text="hi"))


@pytest.mark.asyncio
async def test_reply_tags_are_stripped(server):
    port, state = server
    state["body"] = {"choices": [{"message": {"content": "[[reply_to_current]] hi there"}}]}
    conn = GatewayHttpConnector(f"http://127.0.0.1:{port}", "tok")
    reply = await conn.submit_voice_event("S1", VoiceEvent(text="hi"))
    assert reply.text == "hi there"
