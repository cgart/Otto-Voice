import json

import pytest
from aiohttp import web

from otto_voice.backends.openclaw import (
    OpenClawAuthError,
    OpenClawError,
    OpenClawHttpConnector,
    OpenClawSessionError,
    VoiceEvent,
)


@pytest.fixture
async def server(aiohttp_unused_port):
    state = {"requests": [], "status": 200, "body": {"reply": {"text": "hi back"}}}

    async def handler(request: web.Request) -> web.Response:
        state["requests"].append(
            {
                "auth": request.headers.get("Authorization"),
                "json": await request.json(),
                "session_key": request.match_info["sk"],
            }
        )
        return web.json_response(state["body"], status=state["status"])

    app = web.Application()
    app.router.add_post("/v1/sessions/{sk}/messages", handler)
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
    conn = OpenClawHttpConnector(f"http://127.0.0.1:{port}", "tok123")
    reply = await conn.submit_voice_event("S1", VoiceEvent(text="hello"))
    assert reply == "hi back"
    assert state["requests"][0]["session_key"] == "S1"
    assert state["requests"][0]["auth"] == "Bearer tok123"
    assert state["requests"][0]["json"]["text"] == "hello"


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
