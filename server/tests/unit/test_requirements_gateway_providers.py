"""Unit tests tracing the gateway-provider requirements (OpenClaw + Hermes).

Each test covers exactly one normative "shall" from the connector
contract section in
``server/otto_voice/orchestration/README.md`` (ORCH-R60..R69),
the OpenClaw-config requirements in
``server/otto_voice/core/README.md`` (CORE-R14, CORE-R19), and the
contract document at ``docs/contracts/gateway-connector.md``.

Doxygen link format: ``@req ORCH-Rn`` or ``@req CORE-Rn``.
"""
from __future__ import annotations

from typing import Any

import aiohttp
import pytest
from aiohttp import web
from pydantic import ValidationError

from otto_voice.core.config import GatewayConfig, RuntimeConfig
from otto_voice.orchestration.backends.gateway import (
    GatewayHttpConnector,
    VoiceEvent,
)

# ---------------------------------------------------------------------------
# Shared fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
async def gateway_capture(free_tcp_port):
    """Capture the headers + body of one POST and reply with a stock body."""
    state: dict[str, Any] = {
        "headers": {},
        "body": None,
        "reply_text": "hi back",
        # Hermes session lookup (GET /api/sessions) controls.
        "sessions": [],
        "sessions_envelope": "sessions",
        "sessions_status": 200,
        "sessions_query": None,
        "sessions_auth": None,
    }

    async def handler(request: web.Request) -> web.Response:
        state["headers"] = dict(request.headers)
        state["body"] = await request.json()
        return web.json_response(
            {"choices": [{"message": {"content": state["reply_text"]}}]}
        )

    async def sessions_handler(request: web.Request) -> web.Response:
        state["sessions_query"] = dict(request.query)
        state["sessions_auth"] = request.headers.get("Authorization")
        envelope = state.get("sessions_envelope", "sessions")
        return web.json_response({envelope: state["sessions"]}, status=state["sessions_status"])

    app = web.Application()
    app.router.add_post("/v1/chat/completions", handler)
    app.router.add_get("/api/sessions", sessions_handler)
    runner = web.AppRunner(app)
    await runner.setup()
    port = free_tcp_port()
    site = web.TCPSite(runner, "127.0.0.1", port)
    await site.start()
    try:
        yield port, state
    finally:
        await runner.cleanup()


def _min_payload(**overrides):
    base = {
        "gateway": {
            "base_url": "http://x",
            "gateway_token": "t",
            "session_key": "s",
        },
        "audio_understanding": {"backend": "gemini", "gemini": {"api_key": "K"}},
        "tts": {"backend": "elevenlabs", "elevenlabs": {"api_key": "K", "voice_id": "v"}},
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# CORE-R19 — gateway_provider field & validation
# ---------------------------------------------------------------------------


def test_gateway_provider_default_is_openclaw():
    """@req CORE-R19: gateway_provider defaults to 'openclaw'."""
    cfg = GatewayConfig(base_url="http://x", gateway_token="t", session_key="s")
    assert cfg.gateway_provider == "openclaw"


def test_gateway_provider_accepts_hermes():
    """@req CORE-R19: gateway_provider accepts 'hermes'."""
    cfg = GatewayConfig(
        base_url="http://x", gateway_token="t", session_key="s",
        gateway_provider="hermes",
    )
    assert cfg.gateway_provider == "hermes"


def test_gateway_provider_unknown_value_fails_validation():
    """@req CORE-R19: unknown gateway_provider values fail Pydantic validation."""
    with pytest.raises(ValidationError):
        GatewayConfig(
            base_url="http://x", gateway_token="t", session_key="s",
            gateway_provider="bogus_provider",
        )


def test_message_channel_accepts_null():
    """@req CORE-R19: message_channel accepts null (Hermes use case)."""
    cfg = GatewayConfig(
        base_url="http://x", gateway_token="t", session_key="s",
        gateway_provider="hermes", message_channel=None,
    )
    assert cfg.message_channel is None


# ---------------------------------------------------------------------------
# CORE-R14 — backend_model_override is never a required secret
# ---------------------------------------------------------------------------


def test_hermes_does_not_require_model_override():
    """@req CORE-R14: Hermes does NOT require backend_model_override (the
    Hermes API server selects the actual LLM server-side)."""
    cfg = RuntimeConfig.model_validate(_min_payload(
        gateway={
            "gateway_provider": "hermes",
            "base_url": "http://x", "gateway_token": "t", "session_key": "s",
            # backend_model_override deliberately omitted.
        }
    ))
    assert "gateway.backend_model_override" not in cfg.required_secrets()


def test_openclaw_provider_does_not_require_model_override():
    """@req CORE-R14: OpenClaw provider does NOT require backend_model_override."""
    cfg = RuntimeConfig.model_validate(_min_payload(
        gateway={
            "gateway_provider": "openclaw",
            "base_url": "http://x", "gateway_token": "t", "session_key": "s",
            # backend_model_override omitted — fine for OpenClaw.
        }
    ))
    assert "gateway.backend_model_override" not in cfg.required_secrets()


# ---------------------------------------------------------------------------
# ORCH-R62 — both providers POST to /v1/chat/completions
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_openclaw_provider_posts_to_chat_completions(gateway_capture):
    """@req ORCH-R62: OpenClaw provider posts to /v1/chat/completions."""
    port, state = gateway_capture
    conn = GatewayHttpConnector(
        f"http://127.0.0.1:{port}", "tok", gateway_provider="openclaw",
    )
    await conn.submit_voice_event("S", VoiceEvent(text="hi"))
    # If we got here without exception the URL was reachable; the server
    # only registered POST /v1/chat/completions, so the call landed there.
    assert state["body"] is not None


@pytest.mark.asyncio
async def test_hermes_provider_posts_to_chat_completions(gateway_capture):
    """@req ORCH-R62: Hermes provider posts to /v1/chat/completions."""
    port, state = gateway_capture
    conn = GatewayHttpConnector(
        f"http://127.0.0.1:{port}", "tok",
        gateway_provider="hermes",
    )
    await conn.submit_voice_event("S", VoiceEvent(text="hi"))
    assert state["body"] is not None


# ---------------------------------------------------------------------------
# ORCH-R63 — OpenClaw headers & body
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_openclaw_provider_sends_x_openclaw_session_key(gateway_capture):
    """@req ORCH-R63: OpenClaw provider sends x-openclaw-session-key header."""
    port, state = gateway_capture
    conn = GatewayHttpConnector(
        f"http://127.0.0.1:{port}", "tok", gateway_provider="openclaw",
    )
    await conn.submit_voice_event("MY-SESSION", VoiceEvent(text="hi"))
    assert state["headers"].get("x-openclaw-session-key") == "MY-SESSION"


@pytest.mark.asyncio
async def test_openclaw_provider_sends_message_channel_header(gateway_capture):
    """@req ORCH-R63: OpenClaw provider sends x-openclaw-message-channel header."""
    port, state = gateway_capture
    conn = GatewayHttpConnector(
        f"http://127.0.0.1:{port}", "tok",
        gateway_provider="openclaw", message_channel="telegram",
    )
    await conn.submit_voice_event("S", VoiceEvent(text="hi"))
    assert state["headers"].get("x-openclaw-message-channel") == "telegram"


@pytest.mark.asyncio
async def test_openclaw_provider_sends_model_override_header_when_configured(gateway_capture):
    """@req ORCH-R63: OpenClaw provider sends x-openclaw-model when overridden."""
    port, state = gateway_capture
    conn = GatewayHttpConnector(
        f"http://127.0.0.1:{port}", "tok",
        gateway_provider="openclaw",
        backend_model_override="anthropic/claude-sonnet-4-6",
    )
    await conn.submit_voice_event("S", VoiceEvent(text="hi"))
    assert state["headers"].get("x-openclaw-model") == "anthropic/claude-sonnet-4-6"


@pytest.mark.asyncio
async def test_openclaw_provider_omits_model_header_when_not_configured(gateway_capture):
    """@req ORCH-R63: OpenClaw provider omits x-openclaw-model when no override."""
    port, state = gateway_capture
    conn = GatewayHttpConnector(
        f"http://127.0.0.1:{port}", "tok", gateway_provider="openclaw",
    )
    await conn.submit_voice_event("S", VoiceEvent(text="hi"))
    assert "x-openclaw-model" not in state["headers"]


@pytest.mark.asyncio
async def test_openclaw_body_uses_agent_target_as_model(gateway_capture):
    """@req ORCH-R63: OpenClaw body's `model` field is `agent_target`."""
    port, state = gateway_capture
    conn = GatewayHttpConnector(
        f"http://127.0.0.1:{port}", "tok",
        gateway_provider="openclaw", agent_target="openclaw/custom",
    )
    await conn.submit_voice_event("S", VoiceEvent(text="hi"))
    assert state["body"]["model"] == "openclaw/custom"


@pytest.mark.asyncio
async def test_openclaw_body_wraps_text_in_voice_intercom_envelope(gateway_capture):
    """@req ORCH-R63: OpenClaw body wraps text in [VOICE_INTERCOM_API] envelope."""
    port, state = gateway_capture
    conn = GatewayHttpConnector(
        f"http://127.0.0.1:{port}", "tok", gateway_provider="openclaw",
    )
    await conn.submit_voice_event("S", VoiceEvent(text="dinner please"))
    content = state["body"]["messages"][0]["content"]
    assert content.startswith("[VOICE_INTERCOM_API] dinner please")
    assert "[VOICE_INTERCOM_INSTRUCTION:" in content


# ---------------------------------------------------------------------------
# ORCH-R67 — Hermes headers
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_hermes_sends_x_hermes_session_key(gateway_capture):
    """@req ORCH-R67: Hermes provider sends x-hermes-session-key header."""
    port, state = gateway_capture
    conn = GatewayHttpConnector(
        f"http://127.0.0.1:{port}", "tok", gateway_provider="hermes",
    )
    await conn.submit_voice_event("HERMES-SESS", VoiceEvent(text="hi"))
    assert state["headers"].get("x-hermes-session-key") == "HERMES-SESS"


@pytest.mark.asyncio
async def test_hermes_no_session_id_without_target_user(gateway_capture):
    """@req ORCH-R6B: with no Hermes target configured, no session lookup
    happens and no x-hermes-session-id is sent (memory-only behaviour)."""
    port, state = gateway_capture
    conn = GatewayHttpConnector(
        f"http://127.0.0.1:{port}", "tok", gateway_provider="hermes",
    )
    await conn.submit_voice_event("HERMES-SESS", VoiceEvent(text="hi"))
    assert "x-hermes-session-id" not in {k.lower() for k in state["headers"]}
    assert state["sessions_query"] is None  # never looked up sessions


@pytest.mark.asyncio
async def test_hermes_does_not_send_x_openclaw_headers(gateway_capture):
    """@req ORCH-R67: Hermes provider sends NO x-openclaw-* headers."""
    port, state = gateway_capture
    conn = GatewayHttpConnector(
        f"http://127.0.0.1:{port}", "tok",
        gateway_provider="hermes",
        message_channel="telegram",  # would set x-openclaw-message-channel for OpenClaw
    )
    await conn.submit_voice_event("S", VoiceEvent(text="hi"))
    for key in state["headers"]:
        assert not key.lower().startswith("x-openclaw-"), f"unexpected header {key}"


@pytest.mark.asyncio
async def test_hermes_sends_bearer_authorization(gateway_capture):
    """@req ORCH-R67: Hermes provider sends Authorization: Bearer <token>."""
    port, state = gateway_capture
    conn = GatewayHttpConnector(
        f"http://127.0.0.1:{port}", "my-hermes-token",
        gateway_provider="hermes",
    )
    await conn.submit_voice_event("S", VoiceEvent(text="hi"))
    assert state["headers"].get("Authorization") == "Bearer my-hermes-token"


# ---------------------------------------------------------------------------
# ORCH-R68 — Hermes body shape
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_hermes_body_model_is_hermes_agent_literal(gateway_capture):
    """@req ORCH-R68: Hermes body's `model` is the cosmetic literal
    "hermes-agent"; backend_model_override is not consumed."""
    port, state = gateway_capture
    conn = GatewayHttpConnector(
        f"http://127.0.0.1:{port}", "tok",
        gateway_provider="hermes",
        backend_model_override="google/gemini-2.5-pro",  # must be ignored
    )
    await conn.submit_voice_event("S", VoiceEvent(text="hi"))
    assert state["body"]["model"] == "hermes-agent"


@pytest.mark.asyncio
async def test_hermes_body_starts_with_voice_event_text(gateway_capture):
    """@req ORCH-R68: Hermes body's content starts with the raw voice_event.text."""
    port, state = gateway_capture
    conn = GatewayHttpConnector(
        f"http://127.0.0.1:{port}", "tok",
        gateway_provider="hermes",
    )
    await conn.submit_voice_event("S", VoiceEvent(text="dinner please"))
    content = state["body"]["messages"][0]["content"]
    assert content.startswith("dinner please")
    # Hermes specifically does NOT get the OpenClaw `[VOICE_INTERCOM_API]`
    # prefix or the OpenClaw-specific tool-restriction addendum.
    assert "[VOICE_INTERCOM_API]" not in content
    assert "[VOICE_INTERCOM_OPENCLAW_NOTES:" not in content


@pytest.mark.asyncio
async def test_hermes_body_includes_shared_instruction_block(gateway_capture):
    """@req ORCH-R6A / ORCH-R68: Hermes body includes the shared
    [VOICE_INTERCOM_INSTRUCTION:] block describing the [VOICE_CONTINUE] protocol."""
    port, state = gateway_capture
    conn = GatewayHttpConnector(
        f"http://127.0.0.1:{port}", "tok",
        gateway_provider="hermes",
    )
    await conn.submit_voice_event("S", VoiceEvent(text="hi"))
    content = state["body"]["messages"][0]["content"]
    assert "[VOICE_INTERCOM_INSTRUCTION:" in content
    assert "[VOICE_CONTINUE]" in content


@pytest.mark.asyncio
async def test_openclaw_body_includes_shared_instruction_block(gateway_capture):
    """@req ORCH-R6A: OpenClaw body also goes through the shared
    instruction-block helper (same [VOICE_CONTINUE] protocol)."""
    port, state = gateway_capture
    conn = GatewayHttpConnector(
        f"http://127.0.0.1:{port}", "tok", gateway_provider="openclaw",
    )
    await conn.submit_voice_event("S", VoiceEvent(text="hi"))
    content = state["body"]["messages"][0]["content"]
    assert "[VOICE_INTERCOM_INSTRUCTION:" in content
    assert "[VOICE_CONTINUE]" in content
    # OpenClaw-only addendum still present.
    assert "[VOICE_INTERCOM_OPENCLAW_NOTES:" in content


# ---------------------------------------------------------------------------
# ORCH-R69 — shared response parsing (marker detection works for Hermes too)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_hermes_response_marker_detection_works(gateway_capture):
    """@req ORCH-R69: [VOICE_CONTINUE] in Hermes reply triggers conversation_continue."""
    port, state = gateway_capture
    state["reply_text"] = "sure thing [VOICE_CONTINUE]"
    conn = GatewayHttpConnector(
        f"http://127.0.0.1:{port}", "tok",
        gateway_provider="hermes",
    )
    reply = await conn.submit_voice_event("S", VoiceEvent(text="hi"))
    assert reply.text == "sure thing"
    assert reply.conversation_continue is True


@pytest.mark.asyncio
async def test_openclaw_response_marker_detection_works(gateway_capture):
    """@req ORCH-R69: [VOICE_CONTINUE] in OpenClaw reply also triggers it."""
    port, state = gateway_capture
    state["reply_text"] = "sure [VOICE_CONTINUE]"
    conn = GatewayHttpConnector(
        f"http://127.0.0.1:{port}", "tok", gateway_provider="openclaw",
    )
    reply = await conn.submit_voice_event("S", VoiceEvent(text="hi"))
    assert reply.text == "sure"
    assert reply.conversation_continue is True


# ---------------------------------------------------------------------------
# ORCH-R64 — error handling shared between providers
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_hermes_provider_auth_error(free_tcp_port):
    """@req ORCH-R64: Hermes provider 401 raises GatewayAuthError."""
    from otto_voice.orchestration.backends.gateway import GatewayAuthError

    async def handler(request):
        return web.Response(status=401, text="nope")

    app = web.Application()
    app.router.add_post("/v1/chat/completions", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    port = free_tcp_port()
    site = web.TCPSite(runner, "127.0.0.1", port)
    await site.start()
    try:
        conn = GatewayHttpConnector(
            f"http://127.0.0.1:{port}", "tok",
            gateway_provider="hermes",
        )
        with pytest.raises(GatewayAuthError):
            await conn.submit_voice_event("S", VoiceEvent(text="hi"))
    finally:
        await runner.cleanup()


# ---------------------------------------------------------------------------
# Provider readback property
# ---------------------------------------------------------------------------


def test_connector_exposes_gateway_provider():
    """@req ORCH-R61: connector exposes gateway_provider for inspection."""
    conn = GatewayHttpConnector("http://x", "t", gateway_provider="hermes")
    assert conn.gateway_provider == "hermes"


def test_connector_default_provider_is_openclaw():
    """@req ORCH-R61: connector default provider is 'openclaw'."""
    conn = GatewayHttpConnector("http://x", "t")
    assert conn.gateway_provider == "openclaw"


# ---------------------------------------------------------------------------
# ORCH-R6B — Hermes live-session injection (resolve session id by target)
# ---------------------------------------------------------------------------


from otto_voice.orchestration.backends.gateway import hermes  # noqa: E402


def test_hermes_sessions_url():
    """@req ORCH-R6B: list-sessions URL shape."""
    assert (
        hermes.sessions_url("http://h", "telegram")
        == "http://h/api/sessions?source=telegram&limit=20"
    )


def test_hermes_gateway_session_key_for_group_topic():
    """@req ORCH-R6B: Telegram group/topic targets use the Hermes gateway key."""
    assert (
        hermes.gateway_session_key(
            platform="telegram",
            chat_type="group",
            chat_id="-1001234567890",
            thread_id="1",
        )
        == "agent:main:telegram:group:-1001234567890:1"
    )


def test_hermes_find_session_id_matches_private_dm_user_id_only():
    """@req ORCH-R6B: user_id matching is retained for private DM targets."""
    sessions = [
        {"id": "A", "user_id": "123456789", "ended_at": "2026-..."},  # ended
        {"id": "B", "user_id": "999", "ended_at": None},               # mismatch
        {"id": "C", "user_id": "123456789", "ended_at": None},       # match
    ]
    assert hermes.find_session_id_by_user_id(sessions, "123456789") == "C"


def test_hermes_find_session_id_by_chat_id_uses_session_key_not_user_id():
    """@req ORCH-R6B: group targeting ignores sender user_id and matches chat key."""
    sessions = [
        {
            "id": "sess-DM",
            "session_key": "agent:main:telegram:dm:123456789",
            "user_id": "123456789",
            "ended_at": None,
        },
        {
            "id": "sess-GROUP",
            "session_key": "agent:main:telegram:group:-1001234567890:1",
            "user_id": "123456789",
            "ended_at": None,
        },
    ]
    assert (
        hermes.find_session_id_by_chat_id(
            sessions,
            platform="telegram",
            chat_id="-1001234567890",
            thread_id="1",
        )
        == "sess-GROUP"
    )


def test_hermes_find_session_id_by_chat_id_accepts_origin_fields():
    """@req ORCH-R6B: future API shapes can expose origin chat/thread fields."""
    sessions = [
        {
            "id": "sess-GROUP",
            "user_id": "123456789",
            "origin": {
                "chat_id": "-1001234567890",
                "chat_type": "group",
                "thread_id": "1",
            },
            "ended_at": None,
        }
    ]
    assert (
        hermes.find_session_id_by_chat_id(
            sessions,
            platform="telegram",
            chat_id="-1001234567890",
            thread_id="1",
        )
        == "sess-GROUP"
    )


def test_hermes_find_session_id_no_match_returns_none():
    """@req ORCH-R6B."""
    assert (
        hermes.find_session_id_by_user_id(
            [{"id": "A", "user_id": "x", "ended_at": None}], "y"
        )
        is None
    )


def test_hermes_find_session_id_missing_id_returns_none():
    """@req ORCH-R6B: a matched session lacking an id yields None."""
    assert hermes.find_session_id_by_user_id([{"user_id": "z", "ended_at": None}], "z") is None


@pytest.mark.asyncio
async def test_hermes_injects_resolved_group_chat_session_id(gateway_capture):
    """@req ORCH-R6B: group chat id + thread id resolve to x-hermes-session-id."""
    port, state = gateway_capture
    state["sessions"] = [
        {
            "id": "sess-DM",
            "session_key": "agent:main:telegram:dm:123456789",
            "user_id": "123456789",
            "ended_at": None,
        },
        {
            "id": "sess-GROUP",
            "session_key": "agent:main:telegram:group:-1001234567890:1",
            "user_id": "123456789",
            "ended_at": None,
        },
    ]
    conn = GatewayHttpConnector(
        f"http://127.0.0.1:{port}", "tok",
        gateway_provider="hermes",
        hermes_target_chat_id="-1001234567890",
        hermes_target_thread_id="1",
    )
    await conn.submit_voice_event("MEMORY-KEY", VoiceEvent(text="hi"))
    assert state["headers"].get("x-hermes-session-id") == "sess-GROUP"
    assert state["headers"].get("x-hermes-session-key") == "MEMORY-KEY"
    assert state["sessions_auth"] == "Bearer tok"
    assert state["sessions_query"] == {"source": "telegram", "limit": "20"}


@pytest.mark.asyncio
async def test_hermes_injects_resolved_dm_session_id_from_user_id(gateway_capture):
    """@req ORCH-R6B: private DM lookup still works via hermes_target_user_id."""
    port, state = gateway_capture
    state["sessions"] = [
        {"id": "sess-DM", "user_id": "123456789", "ended_at": None},
    ]
    conn = GatewayHttpConnector(
        f"http://127.0.0.1:{port}", "tok",
        gateway_provider="hermes",
        hermes_target_user_id="123456789",
    )
    await conn.submit_voice_event("MEMORY-KEY", VoiceEvent(text="hi"))
    assert state["headers"].get("x-hermes-session-id") == "sess-DM"


@pytest.mark.asyncio
async def test_hermes_accepts_api_server_data_envelope(gateway_capture):
    """@req ORCH-R6B: API-server sessions endpoint may return data instead of sessions."""
    port, state = gateway_capture
    state["sessions_envelope"] = "data"
    state["sessions"] = [
        {
            "id": "sess-GROUP",
            "session_key": "agent:main:telegram:group:-1001234567890:1",
            "ended_at": None,
        },
    ]
    conn = GatewayHttpConnector(
        f"http://127.0.0.1:{port}", "tok",
        gateway_provider="hermes",
        hermes_target_chat_id="-1001234567890",
        hermes_target_thread_id="1",
    )
    await conn.submit_voice_event("MEMORY-KEY", VoiceEvent(text="hi"))
    assert state["headers"].get("x-hermes-session-id") == "sess-GROUP"


@pytest.mark.asyncio
async def test_hermes_no_session_id_when_chat_not_found(gateway_capture):
    """@req ORCH-R6B: no matching active session -> no header, turn still
    proceeds (memory-only) and a reply is returned."""
    port, state = gateway_capture
    state["sessions"] = [
        {"id": "X", "session_key": "agent:main:telegram:group:999:1", "ended_at": None}
    ]
    conn = GatewayHttpConnector(
        f"http://127.0.0.1:{port}", "tok",
        gateway_provider="hermes",
        hermes_target_chat_id="-1001234567890",
        hermes_target_thread_id="1",
    )
    reply = await conn.submit_voice_event("K", VoiceEvent(text="hi"))
    assert reply.text == "hi back"
    assert "x-hermes-session-id" not in {k.lower() for k in state["headers"]}


@pytest.mark.asyncio
async def test_hermes_session_lookup_http_error_is_degraded(gateway_capture):
    """@req ORCH-R6B: a failing sessions lookup degrades to memory-only
    rather than failing the turn."""
    port, state = gateway_capture
    state["sessions_status"] = 500
    conn = GatewayHttpConnector(
        f"http://127.0.0.1:{port}", "tok",
        gateway_provider="hermes",
        hermes_target_chat_id="-1001234567890",
    )
    reply = await conn.submit_voice_event("K", VoiceEvent(text="hi"))
    assert reply.text == "hi back"
    assert "x-hermes-session-id" not in {k.lower() for k in state["headers"]}


@pytest.mark.asyncio
async def test_hermes_session_lookup_transport_error_returns_none(free_tcp_port):
    """@req ORCH-R6B: a transport error on the sessions lookup yields no
    session id (degrade to memory-only)."""
    dead_port = free_tcp_port()  # nothing listening here
    conn = GatewayHttpConnector(
        f"http://127.0.0.1:{dead_port}", "tok",
        gateway_provider="hermes",
        hermes_target_chat_id="-1001234567890",
    )
    async with aiohttp.ClientSession() as session:
        assert await conn._resolve_hermes_session_id(session) is None  # noqa: SLF001


def test_hermes_gateway_session_key_without_thread():
    """@req ORCH-R6B: a non-topic group key omits the thread suffix."""
    assert (
        hermes.gateway_session_key(
            platform="telegram", chat_type="group", chat_id="-1001234567890"
        )
        == "agent:main:telegram:group:-1001234567890"
    )


def test_hermes_find_session_id_by_chat_id_skips_ended_and_mismatches():
    """@req ORCH-R6B: ended sessions, chat_type mismatches and thread
    mismatches are all skipped (no false positive)."""
    sessions = [
        # session_key matches the target but the session has ended -> skipped.
        {
            "session_key": "agent:main:telegram:group:-1001234567890:1",
            "id": "ended",
            "ended_at": "2026-...",
        },
        # origin chat_id matches but chat_type is wrong -> skipped.
        {
            "id": "wrong-type",
            "origin": {"chat_id": "-1001234567890", "chat_type": "private", "thread_id": "1"},
            "ended_at": None,
        },
        # origin chat_id + type match but thread differs -> skipped.
        {
            "id": "wrong-thread",
            "origin": {"chat_id": "-1001234567890", "chat_type": "group", "thread_id": "9"},
            "ended_at": None,
        },
    ]
    assert (
        hermes.find_session_id_by_chat_id(
            sessions, platform="telegram", chat_id="-1001234567890", thread_id="1"
        )
        is None
    )


def test_hermes_find_session_id_by_chat_id_without_thread_matches_origin():
    """@req ORCH-R6B: a non-topic group resolves via origin fields when no
    thread id is configured."""
    sessions = [
        {
            "id": "sess-GROUP",
            "origin": {"chat_id": "-1001234567890", "chat_type": "group"},
            "ended_at": None,
        }
    ]
    assert (
        hermes.find_session_id_by_chat_id(
            sessions, platform="telegram", chat_id="-1001234567890"
        )
        == "sess-GROUP"
    )


@pytest.mark.asyncio
async def test_hermes_injects_group_session_id_without_thread(gateway_capture):
    """@req ORCH-R6B: a non-topic group target (chat id, no thread id) still
    resolves and injects x-hermes-session-id."""
    port, state = gateway_capture
    state["sessions"] = [
        {
            "id": "sess-GROUP",
            "session_key": "agent:main:telegram:group:-1001234567890",
            "ended_at": None,
        }
    ]
    conn = GatewayHttpConnector(
        f"http://127.0.0.1:{port}", "tok",
        gateway_provider="hermes",
        hermes_target_chat_id="-1001234567890",
        # no hermes_target_thread_id
    )
    await conn.submit_voice_event("MEMORY-KEY", VoiceEvent(text="hi"))
    assert state["headers"].get("x-hermes-session-id") == "sess-GROUP"


def test_hermes_summarize_sessions_extracts_identifying_fields():
    """@req ORCH-R6B: the diagnostic summary pulls id/session_key/user_id and
    chat/thread id from either `origin` or top-level fields, for the no-match
    warning."""
    sessions = [
        # origin dict: chat/thread come from origin; id present.
        {
            "id": "A",
            "session_key": "agent:main:telegram:group:-100:1",
            "user_id": "111",
            "origin": {"chat_id": "-100", "thread_id": "1"},
            "ended_at": None,
        },
        # no origin dict: chat/thread come from top level; id via session_id.
        {
            "session_id": "B",
            "chat_id": "-200",
            "thread_id": "2",
            "ended_at": "2026-...",
        },
    ]
    assert hermes.summarize_sessions(sessions) == [
        {
            "id": "A",
            "session_key": "agent:main:telegram:group:-100:1",
            "user_id": "111",
            "chat_id": "-100",
            "thread_id": "1",
            "ended_at": None,
        },
        {
            "id": "B",
            "session_key": None,
            "user_id": None,
            "chat_id": "-200",
            "thread_id": "2",
            "ended_at": "2026-...",
        },
    ]
    assert hermes.summarize_sessions([]) == []
