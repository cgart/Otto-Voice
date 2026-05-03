import json

import pytest
from aiohttp import web

from otto_voice.orchestration.backends.openclaw import (
    OpenClawAuthError,
    OpenClawError,
    OpenClawHttpConnector,
    OpenClawSessionError,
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
                "session_key": request.headers.get("x-openclaw-session-key"),
                "message_channel": request.headers.get("x-openclaw-message-channel"),
                "model_override": request.headers.get("x-openclaw-model"),
                "json": body,
            }
        )
        return web.json_response(state["body"], status=state["status"])

    app = web.Application()
    app.router.add_post("/v1/chat/completions", handler)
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
    conn = OpenClawHttpConnector(
        f"http://127.0.0.1:{port}",
        "tok123",
        agent_target="openclaw/default",
        message_channel="telegram",
        backend_model_override="anthropic/claude-sonnet-4-6",
    )
    reply = await conn.submit_voice_event("S1", VoiceEvent(text="hello"))
    assert reply.text == "hi back"
    assert reply.conversation_continue is False
    assert state["requests"][0]["session_key"] == "S1"
    assert state["requests"][0]["auth"] == "Bearer tok123"
    assert state["requests"][0]["message_channel"] == "telegram"
    assert state["requests"][0]["model_override"] == "anthropic/claude-sonnet-4-6"
    assert state["requests"][0]["json"]["model"] == "openclaw/default"
    assert "[VOICE_INTERCOM_API] hello" in state["requests"][0]["json"]["messages"][0]["content"]


@pytest.mark.asyncio
async def test_auth_error(server):
    port, state = server
    state["status"] = 401
    state["body"] = {"error": "no"}
    conn = OpenClawHttpConnector(f"http://127.0.0.1:{port}", "tok")
    with pytest.raises(OpenClawAuthError):
        await conn.submit_voice_event("S1", VoiceEvent(text="hi"))


@pytest.mark.asyncio
async def test_session_error(server):
    port, state = server
    state["status"] = 404
    state["body"] = {"error": "missing"}
    conn = OpenClawHttpConnector(f"http://127.0.0.1:{port}", "tok")
    with pytest.raises(OpenClawSessionError):
        await conn.submit_voice_event("missing-sess", VoiceEvent(text="hi"))


@pytest.mark.asyncio
async def test_bad_response_shape(server):
    port, state = server
    state["body"] = {"oops": True}
    conn = OpenClawHttpConnector(f"http://127.0.0.1:{port}", "tok")
    with pytest.raises(OpenClawError):
        await conn.submit_voice_event("S1", VoiceEvent(text="hi"))


@pytest.mark.asyncio
async def test_reply_tags_are_stripped(server):
    port, state = server
    state["body"] = {"choices": [{"message": {"content": "[[reply_to_current]] hi there"}}]}
    conn = OpenClawHttpConnector(f"http://127.0.0.1:{port}", "tok")
    reply = await conn.submit_voice_event("S1", VoiceEvent(text="hi"))
    assert reply.text == "hi there"
