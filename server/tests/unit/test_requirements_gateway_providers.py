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
        # Hermes context read (GET /api/sessions/{id}/messages) controls.
        "messages": [],
        "messages_status": 200,
        "messages_error": {"error": {"code": "session_not_found", "message": "gone"}},
        "messages_session": None,
        "messages_query": None,
        "messages_auth": None,
        # Chat-completions failure controls.
        "status": 200,
        "error_body": None,
        "calls": [],
        # Hermes webhook route (ORCH-R6E) controls.
        "posts": [],
        "post_status": 200,
    }

    async def handler(request: web.Request) -> web.Response:
        state["headers"] = dict(request.headers)
        state["body"] = await request.json()
        state["calls"].append(state["body"])
        if state["status"] != 200:
            return web.Response(
                status=state["status"], text=state["error_body"] or "",
                content_type="application/json",
            )
        return web.json_response(
            {"choices": [{"message": {"content": state["reply_text"]}}]}
        )

    async def sessions_handler(request: web.Request) -> web.Response:
        state["sessions_query"] = dict(request.query)
        state["sessions_auth"] = request.headers.get("Authorization")
        envelope = state.get("sessions_envelope", "sessions")
        return web.json_response({envelope: state["sessions"]}, status=state["sessions_status"])

    async def messages_handler(request: web.Request) -> web.Response:
        state["messages_session"] = request.match_info["session_id"]
        state["messages_query"] = dict(request.query)
        state["messages_auth"] = request.headers.get("Authorization")
        if state["messages_status"] != 200:
            return web.json_response(state["messages_error"], status=state["messages_status"])
        return web.json_response({"object": "list", "data": state["messages"]})

    async def webhook_handler(request: web.Request) -> web.Response:
        state["posts"].append({"headers": dict(request.headers), "raw": await request.read()})
        if state["post_status"] != 200:
            return web.json_response({"status": "error", "error": "Delivery failed"},
                                     status=state["post_status"])
        return web.json_response({"status": "delivered"})

    app = web.Application()
    app.router.add_post("/v1/chat/completions", handler)
    app.router.add_post("/webhooks/otto-voice", webhook_handler)
    app.router.add_get("/api/sessions", sessions_handler)
    app.router.add_get("/api/sessions/{session_id}/messages", messages_handler)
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
async def test_hermes_no_session_id_when_nothing_matches(gateway_capture):
    """@req ORCH-R6B: when the memory session_key matches no live session
    and nothing is picked, no x-hermes-session-id is sent (memory-only).

    The connector still lists sessions (the memory key is always passed and
    is the primary resolution input), but finds no match here, so it
    degrades to memory-only rather than injecting."""
    port, state = gateway_capture
    conn = GatewayHttpConnector(
        f"http://127.0.0.1:{port}", "tok", gateway_provider="hermes",
    )
    await conn.submit_voice_event("memory-only-key", VoiceEvent(text="hi"))
    assert "x-hermes-session-id" not in {k.lower() for k in state["headers"]}


@pytest.mark.asyncio
async def test_hermes_no_lookup_when_nothing_to_match_on(gateway_capture):
    """@req ORCH-R6B: with no session_key, no picked id and no title, the
    connector returns None without even listing sessions."""
    port, state = gateway_capture
    conn = GatewayHttpConnector(
        f"http://127.0.0.1:{port}", "tok", gateway_provider="hermes",
    )
    async with aiohttp.ClientSession() as session:
        assert await conn._resolve_hermes_session_id(session, None) is None  # noqa: SLF001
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
# ORCH-R6B — Hermes context-session resolution (pick a session; resolve its id)
# ---------------------------------------------------------------------------


from otto_voice.orchestration.backends.gateway import hermes  # noqa: E402


def test_hermes_sessions_url():
    """@req ORCH-R6B: list-sessions URL shape (limit defaults to 50)."""
    assert (
        hermes.sessions_url("http://h", "telegram")
        == "http://h/api/sessions?source=telegram&limit=50"
    )


def test_hermes_parse_sessions_accepts_data_and_sessions_envelopes():
    """@req ORCH-R6B: the API server returns {data:[...]}, other surfaces
    {sessions:[...]}; both are accepted, missing/empty -> []."""
    assert hermes.parse_sessions({"data": [{"id": "A"}]}) == [{"id": "A"}]
    assert hermes.parse_sessions({"sessions": [{"id": "B"}]}) == [{"id": "B"}]
    assert hermes.parse_sessions({}) == []


def test_hermes_find_session_id_by_id():
    """@req ORCH-R6B: the picked id resolves iff it names a live session."""
    sessions = [
        {"id": "A", "ended_at": None},
        {"id": "B", "ended_at": "2026-06-14T00:00"},  # ended
    ]
    assert hermes.find_session_id_by_id(sessions, "A") == "A"
    assert hermes.find_session_id_by_id(sessions, "B") is None   # ended
    assert hermes.find_session_id_by_id(sessions, "Z") is None   # absent


def test_hermes_find_session_id_by_title_picks_most_recent_active():
    """@req ORCH-R6B: title fallback returns the newest live session of that
    title (id rotation), skipping ended ones; no match -> None."""
    sessions = [
        {"id": "old", "title": "Familie + AI", "ended_at": None, "last_active": "2026-06-14T10:00"},
        {"id": "new", "title": "Familie + AI", "ended_at": None, "last_active": "2026-06-14T12:00"},
        {"id": "ended", "title": "Familie + AI", "ended_at": "x", "last_active": "2026-06-14T13:00"},
        {"id": "other", "title": "Alex", "ended_at": None, "last_active": "2026-06-14T11:00"},
    ]
    assert hermes.find_session_id_by_title(sessions, "Familie + AI") == "new"
    assert hermes.find_session_id_by_title(sessions, "Nope") is None


def test_hermes_find_session_id_by_session_key_matches_on_suffix():
    """@req ORCH-R6B: the Otto-Voice session_key resolves the live Hermes
    session whose session_key shares the chat_id:thread_id suffix, robust to
    chat_type/prefix differences; newest wins when several share it."""
    sessions = [
        # Hermes prefixes/chat_type differ; suffix '-1001234567890:1' matches.
        {"id": "old", "session_key": "agent:main:telegram:group:-1001234567890:1",
         "ended_at": None, "last_active": "2026-06-14T10:00"},
        {"id": "new", "session_key": "agent:main:telegram:supergroup:-1001234567890:1",
         "ended_at": None, "last_active": "2026-06-14T12:00"},
        {"id": "other", "session_key": "agent:main:telegram:group:-9999999999:1",
         "ended_at": None, "last_active": "2026-06-14T13:00"},
    ]
    assert (
        hermes.find_session_id_by_session_key(sessions, "telegram:-1001234567890:1")
        == "new"
    )


def test_hermes_find_session_id_by_session_key_no_match_returns_none():
    """@req ORCH-R6B: no session sharing the suffix -> None (no false match
    when session_key is absent or the suffix differs)."""
    sessions = [
        {"id": "a", "session_key": "agent:main:telegram:group:-1:1", "ended_at": None},
        {"id": "b", "ended_at": None},  # no session_key field at all
    ]
    assert (
        hermes.find_session_id_by_session_key(sessions, "telegram:-1001234567890:1")
        is None
    )


def test_hermes_find_session_id_by_session_key_skips_ended():
    """@req ORCH-R6B: an ended session matching the suffix is not selected."""
    sessions = [
        {"id": "dead", "session_key": "agent:main:telegram:group:-1001234567890:1",
         "ended_at": "2026-06-14T00:00", "last_active": "2026-06-14T13:00"},
    ]
    assert (
        hermes.find_session_id_by_session_key(sessions, "telegram:-1001234567890:1")
        is None
    )


def test_hermes_session_options_lists_live_sessions_with_label_fallbacks():
    """@req ORCH-R6B: dropdown options skip ended/id-less sessions and derive
    a label from title -> preview -> user_id -> id."""
    sessions = [
        {"id": "A", "title": "Familie + AI", "ended_at": None, "last_active": "t1", "user_id": "u"},
        {"id": "B", "title": "", "preview": "hi there", "ended_at": None},   # label <- preview
        {"id": "C", "ended_at": None, "user_id": "999"},                     # label <- user_id
        {"id": "D", "ended_at": None},                                       # label <- id
        {"id": "E", "title": "X", "ended_at": "2026-06-14T00:00"},           # ended -> skipped
        {"ended_at": None},                                                  # no id -> skipped
    ]
    opts = hermes.session_options(sessions)
    assert {o["id"] for o in opts} == {"A", "B", "C", "D"}
    labels = {o["id"]: o["label"] for o in opts}
    assert labels == {"A": "Familie + AI", "B": "hi there", "C": "999", "D": "D"}
    # session_key is surfaced for the console (None when the row omits it).
    assert all("session_key" in o for o in opts)


def test_hermes_session_options_sorted_most_recent_first():
    """@req ORCH-R6B: the picker lists live sessions newest-first so the
    current conversation is at the top (the API exposes no channel id)."""
    sessions = [
        {"id": "old", "title": "Old", "ended_at": None, "last_active": "2026-06-14T09:00"},
        {"id": "new", "title": "New", "ended_at": None, "last_active": "2026-06-14T18:00"},
        {"id": "mid", "title": "Mid", "ended_at": None, "last_active": "2026-06-14T12:00"},
    ]
    assert [o["id"] for o in hermes.session_options(sessions)] == ["new", "mid", "old"]


def test_hermes_summarize_sessions():
    """@req ORCH-R6B: diagnostic summary surfaces the real fields, empty -> []."""
    assert hermes.summarize_sessions(
        [{"id": "A", "title": "T", "session_key": "k", "user_id": "u",
          "last_active": "t", "ended_at": None}]
    ) == [{"id": "A", "title": "T", "session_key": "k", "user_id": "u",
           "last_active": "t", "ended_at": None}]
    assert hermes.summarize_sessions([]) == []


@pytest.mark.asyncio
async def test_hermes_fetch_sessions(gateway_capture):
    """@req ORCH-R6B: fetch_sessions GETs /api/sessions (Bearer, source+limit)
    and returns the parsed list."""
    port, state = gateway_capture
    state["sessions"] = [{"id": "A", "title": "T", "ended_at": None}]
    async with aiohttp.ClientSession() as http:
        got = await hermes.fetch_sessions(http, f"http://127.0.0.1:{port}", "tok", "telegram")
    assert got == [{"id": "A", "title": "T", "ended_at": None}]
    assert state["sessions_auth"] == "Bearer tok"
    assert state["sessions_query"] == {"source": "telegram", "limit": "50"}


@pytest.mark.asyncio
async def test_hermes_fetch_sessions_http_error_raises(gateway_capture):
    """@req ORCH-R6B: a non-2xx list response raises SessionLookupError."""
    port, state = gateway_capture
    state["sessions_status"] = 500
    async with aiohttp.ClientSession() as http:
        with pytest.raises(hermes.SessionLookupError):
            await hermes.fetch_sessions(http, f"http://127.0.0.1:{port}", "tok", "telegram")


@pytest.mark.asyncio
async def test_hermes_injects_picked_session_by_id(gateway_capture):
    """@req ORCH-R6B: the picked id (still live) is the session whose
    transcript is read as context; x-hermes-session-id is never sent and the
    memory key is unaffected."""
    port, state = gateway_capture
    state["sessions"] = [
        {"id": "sess-1", "title": "Familie + AI", "ended_at": None, "last_active": "t"},
    ]
    conn = GatewayHttpConnector(
        f"http://127.0.0.1:{port}", "tok", gateway_provider="hermes",
        hermes_session_id="sess-1", hermes_session_title="Familie + AI",
    )
    await conn.submit_voice_event("MEMORY-KEY", VoiceEvent(text="hi"))
    assert state["messages_session"] == "sess-1"
    assert "x-hermes-session-id" not in {k.lower() for k in state["headers"]}
    assert state["headers"].get("x-hermes-session-key") == "MEMORY-KEY"
    assert state["sessions_query"] == {"source": "telegram", "limit": "50"}


@pytest.mark.asyncio
async def test_hermes_injects_by_session_key_suffix(gateway_capture):
    """@req ORCH-R6B: the Otto-Voice session_key auto-resolves the live group
    session by chat_id:thread_id suffix, ahead of id/title — no manual pick."""
    port, state = gateway_capture
    state["sessions"] = [
        {"id": "grp", "session_key": "agent:main:telegram:group:-1001234567890:1",
         "ended_at": None, "last_active": "t"},
    ]
    conn = GatewayHttpConnector(
        f"http://127.0.0.1:{port}", "tok", gateway_provider="hermes",
        # No id/title configured: resolution comes from the session_key alone.
    )
    await conn.submit_voice_event("telegram:-1001234567890:1", VoiceEvent(text="hi"))
    assert state["messages_session"] == "grp"
    assert "x-hermes-session-id" not in {k.lower() for k in state["headers"]}
    assert state["headers"].get("x-hermes-session-key") == "telegram:-1001234567890:1"


@pytest.mark.asyncio
async def test_hermes_refetches_by_title_when_id_rotated(gateway_capture):
    """@req ORCH-R6B: when the persisted id is gone, fall back to the live
    session with the same title."""
    port, state = gateway_capture
    state["sessions"] = [
        {"id": "sess-NEW", "title": "Familie + AI", "ended_at": None, "last_active": "t2"},
    ]
    conn = GatewayHttpConnector(
        f"http://127.0.0.1:{port}", "tok", gateway_provider="hermes",
        hermes_session_id="sess-OLD", hermes_session_title="Familie + AI",
    )
    await conn.submit_voice_event("K", VoiceEvent(text="hi"))
    assert state["messages_session"] == "sess-NEW"
    assert "x-hermes-session-id" not in {k.lower() for k in state["headers"]}


@pytest.mark.asyncio
async def test_hermes_injects_by_title_only(gateway_capture):
    """@req ORCH-R6B: a session picked by title with no id still resolves."""
    port, state = gateway_capture
    state["sessions"] = [{"id": "sess-T", "title": "Alex", "ended_at": None, "last_active": "t"}]
    conn = GatewayHttpConnector(
        f"http://127.0.0.1:{port}", "tok", gateway_provider="hermes",
        hermes_session_title="Alex",  # no id persisted
    )
    await conn.submit_voice_event("K", VoiceEvent(text="hi"))
    assert state["messages_session"] == "sess-T"
    assert "x-hermes-session-id" not in {k.lower() for k in state["headers"]}


@pytest.mark.asyncio
async def test_hermes_no_session_id_when_no_match(gateway_capture):
    """@req ORCH-R6B: neither id nor title matches -> no header, turn still
    proceeds (memory-only) with a reply."""
    port, state = gateway_capture
    state["sessions"] = [{"id": "other", "title": "Other", "ended_at": None}]
    conn = GatewayHttpConnector(
        f"http://127.0.0.1:{port}", "tok", gateway_provider="hermes",
        hermes_session_id="sess-OLD", hermes_session_title="Familie + AI",
    )
    reply = await conn.submit_voice_event("K", VoiceEvent(text="hi"))
    assert reply.text == "hi back"
    assert "x-hermes-session-id" not in {k.lower() for k in state["headers"]}


@pytest.mark.asyncio
async def test_hermes_session_lookup_http_error_is_degraded(gateway_capture):
    """@req ORCH-R6B: a failing sessions lookup degrades to memory-only."""
    port, state = gateway_capture
    state["sessions_status"] = 500
    conn = GatewayHttpConnector(
        f"http://127.0.0.1:{port}", "tok", gateway_provider="hermes",
        hermes_session_id="sess-1",
    )
    reply = await conn.submit_voice_event("K", VoiceEvent(text="hi"))
    assert reply.text == "hi back"
    assert "x-hermes-session-id" not in {k.lower() for k in state["headers"]}


@pytest.mark.asyncio
async def test_hermes_session_lookup_transport_error_returns_none(free_tcp_port):
    """@req ORCH-R6B: a transport error on the lookup yields no session id."""
    dead_port = free_tcp_port()  # nothing listening here
    conn = GatewayHttpConnector(
        f"http://127.0.0.1:{dead_port}", "tok", gateway_provider="hermes",
        hermes_session_id="sess-1",
    )
    async with aiohttp.ClientSession() as session:
        assert await conn._resolve_hermes_session_id(session) is None  # noqa: SLF001


def test_hermes_find_session_id_by_session_key_empty_suffix_returns_none():
    """@req ORCH-R6B: a session_key with no usable chat suffix (e.g. ':')
    matches nothing rather than matching every session."""
    sessions = [
        {"id": "a", "session_key": "agent:main:telegram:group:-1:1", "ended_at": None},
    ]
    assert hermes.find_session_id_by_session_key(sessions, ":") is None


@pytest.mark.asyncio
async def test_hermes_resolves_by_id_when_no_session_key(gateway_capture):
    """@req ORCH-R6B: with no session_key passed, resolution falls through to
    the operator-picked id."""
    port, state = gateway_capture
    state["sessions"] = [
        {"id": "sess-1", "title": "T", "ended_at": None, "last_active": "t"},
    ]
    conn = GatewayHttpConnector(
        f"http://127.0.0.1:{port}", "tok", gateway_provider="hermes",
        hermes_session_id="sess-1",
    )
    async with aiohttp.ClientSession() as session:
        assert (
            await conn._resolve_hermes_session_id(session, None) == "sess-1"  # noqa: SLF001
        )


# ---------------------------------------------------------------------------
# ORCH-R6C — the selected chat session is read-only context
# ---------------------------------------------------------------------------

_GROUP = [{"id": "grp", "session_key": "agent:main:telegram:group:-100:1",
           "ended_at": None, "last_active": "t"}]


def _hermes_conn(port, **kw):
    return GatewayHttpConnector(
        f"http://127.0.0.1:{port}", "tok", gateway_provider="hermes", **kw
    )


def test_hermes_session_messages_url():
    """@req ORCH-R6C: newest-N transcript URL; the id is path-escaped."""
    assert (
        hermes.session_messages_url("http://h", "a/b c", limit=7)
        == "http://h/api/sessions/a%2Fb%20c/messages?limit=7&order=latest&inline_images=false"
    )


def test_hermes_build_history_keeps_visible_chat_turns_only():
    """@req ORCH-R6C: only user/assistant rows with visible text survive;
    tool rows, hidden rows, empty rows and non-dict junk are dropped, rows
    are ordered by timestamp and same-role neighbours are merged."""
    rows = [
        {"role": "assistant", "content": "Sure, 7pm.", "timestamp": 30},
        {"role": "user", "content": "Mum: dinner at 7?", "timestamp": 10},
        {"role": "user", "content": [{"type": "text", "text": "Dad: ok"},
                                     {"type": "image_url", "image_url": {}},
                                     "junk"], "timestamp": 20},
        {"role": "tool", "content": "{...}", "timestamp": 21},
        {"role": "assistant", "content": "", "tool_calls": [{}], "timestamp": 22},
        {"role": "user", "content": "internal", "display_kind": "hidden", "timestamp": 23},
        {"role": "user", "content": None, "timestamp": 24},
    ]
    assert hermes.build_history(rows) == [
        {"role": "user", "content": "Mum: dinner at 7?\nDad: ok"},
        {"role": "assistant", "content": "Sure, 7pm."},
    ]


def test_hermes_build_history_keeps_wire_order_without_timestamps():
    """@req ORCH-R6C: rows lacking numeric timestamps keep their wire order;
    non-dict rows are ignored; empty input -> []."""
    rows = [
        "junk",
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "second", "timestamp": 1},
    ]
    assert hermes.build_history(rows) == [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "second"},
    ]
    assert hermes.build_history([]) == []


def test_hermes_build_body_alternates_and_ends_with_the_voice_turn():
    """@req ORCH-R68 / ORCH-R6C: history precedes the voice turn; a leading
    assistant turn is dropped and a trailing user turn is folded into the
    voice turn, so roles strictly alternate and the voice text stays last."""
    body = hermes.build_body(
        voice_event=VoiceEvent(text="VOICE"), instruction="INSTR",
        history=[
            {"role": "assistant", "content": "orphan"},
            {"role": "user", "content": "u1"},
            {"role": "assistant", "content": "a1"},
            {"role": "user", "content": "u2"},
        ],
    )
    assert body["messages"] == [
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "u2\n\nVOICE\n\nINSTR"},
    ]
    # No history: exactly the single voice turn (ORCH-R68).
    assert hermes.build_body(voice_event=VoiceEvent(text="V"), instruction="I") == {
        "model": "hermes-agent",
        "messages": [{"role": "user", "content": "V\n\nI"}],
    }


@pytest.mark.asyncio
async def test_hermes_chat_context_is_sent_as_history_not_injected(gateway_capture):
    """@req ORCH-R6C: the resolved session's recent transcript is read with
    the bearer token and sent as body history; the turn is NOT bound to that
    session (no x-hermes-session-id), so nothing is posted into the chat."""
    port, state = gateway_capture
    state["sessions"] = _GROUP
    state["messages"] = [
        {"role": "user", "content": "Mum: dinner at 7?", "timestamp": 1},
        {"role": "assistant", "content": "Noted.", "timestamp": 2},
    ]
    conn = _hermes_conn(port, hermes_context_messages=12)
    reply = await conn.submit_voice_event("telegram:-100:1", VoiceEvent(text="when is dinner?"))
    assert reply.text == "hi back"
    assert state["messages_session"] == "grp"
    assert state["messages_auth"] == "Bearer tok"
    assert state["messages_query"] == {
        "limit": "12", "order": "latest", "inline_images": "false"}
    msgs = state["body"]["messages"]
    assert msgs[:2] == [
        {"role": "user", "content": "Mum: dinner at 7?"},
        {"role": "assistant", "content": "Noted."},
    ]
    assert msgs[-1]["role"] == "user"
    assert msgs[-1]["content"].startswith("when is dinner?\n\n[VOICE_INTERCOM_INSTRUCTION:")
    assert "x-hermes-session-id" not in {k.lower() for k in state["headers"]}


@pytest.mark.asyncio
async def test_hermes_context_disabled_skips_the_transcript_read(gateway_capture):
    """@req ORCH-R6C: hermes_context_messages=0 disables chat context."""
    port, state = gateway_capture
    state["sessions"] = _GROUP
    conn = _hermes_conn(port, hermes_context_messages=0)
    await conn.submit_voice_event("telegram:-100:1", VoiceEvent(text="hi"))
    assert state["messages_session"] is None
    assert len(state["body"]["messages"]) == 1


@pytest.mark.asyncio
async def test_hermes_context_read_failure_degrades_and_logs_error_body(
    gateway_capture, caplog
):
    """@req ORCH-R6C: a refused transcript read degrades to a context-free
    turn, and the upstream status + error code + message are logged."""
    port, state = gateway_capture
    state["sessions"] = _GROUP
    state["messages_status"] = 404
    conn = _hermes_conn(port)
    with caplog.at_level("WARNING"):
        reply = await conn.submit_voice_event("telegram:-100:1", VoiceEvent(text="hi"))
    assert reply.text == "hi back"
    assert len(state["body"]["messages"]) == 1
    assert any(
        "context read failed" in r.getMessage()
        and "http 404 code=session_not_found message=gone" in r.getMessage()
        for r in caplog.records
    )


@pytest.mark.asyncio
async def test_hermes_context_read_transport_error_returns_empty(free_tcp_port):
    """@req ORCH-R6C: a transport error on the transcript read yields no
    history rather than failing the turn."""
    conn = _hermes_conn(free_tcp_port())  # nothing listening
    async with aiohttp.ClientSession() as session:
        assert await conn._hermes_context_history(session, "sess") == ([], set())  # noqa: SLF001


@pytest.mark.asyncio
async def test_hermes_voice_turns_are_replayed_for_follow_ups(gateway_capture, monkeypatch):
    """@req ORCH-R6C: the voice turn runs outside the chat session, so recent
    voice exchanges are kept in memory per session_key and replayed as
    history (conversation-mode follow-ups); stale ones and empty replies are
    not, and another session_key sees none."""
    from otto_voice.orchestration.backends.gateway import connector as connector_mod

    port, state = gateway_capture
    conn = _hermes_conn(port)
    now = [1000.0]
    monkeypatch.setattr(connector_mod.time, "monotonic", lambda: now[0])

    state["reply_text"] = "At seven."
    await conn.submit_voice_event("K", VoiceEvent(text="when is dinner?"))
    state["reply_text"] = ""          # empty reply: not remembered
    await conn.submit_voice_event("K", VoiceEvent(text="mumble"))
    state["reply_text"] = "Pasta."
    await conn.submit_voice_event("K", VoiceEvent(text="and what?"))
    assert state["body"]["messages"][:2] == [
        {"role": "user", "content": "when is dinner?"},
        {"role": "assistant", "content": "At seven."},
    ]
    assert state["body"]["messages"][-1]["content"].startswith("and what?")

    await conn.submit_voice_event("OTHER", VoiceEvent(text="hello"))
    assert len(state["body"]["messages"]) == 1

    now[0] += connector_mod.VOICE_MEMORY_TTL_S + 1   # everything went stale
    await conn.submit_voice_event("K", VoiceEvent(text="later"))
    assert len(state["body"]["messages"]) == 1


@pytest.mark.asyncio
async def test_openclaw_does_not_keep_voice_memory(gateway_capture):
    """@req ORCH-R6C: the voice-turn memory is Hermes-only."""
    port, state = gateway_capture
    conn = GatewayHttpConnector(
        f"http://127.0.0.1:{port}", "tok", backend_model_override="m")
    await conn.submit_voice_event("K", VoiceEvent(text="hi"))
    assert len(conn._voice_memory) == 0  # noqa: SLF001


@pytest.mark.asyncio
async def test_hermes_voice_memory_survives_a_rebuilt_connector(gateway_capture):
    """@req ORCH-R6D: a reload builds a new connector; handed the same
    VoiceMemory it still replays the exchanges heard by its predecessor."""
    from otto_voice.orchestration.backends.gateway import VoiceMemory

    port, state = gateway_capture
    memory = VoiceMemory()
    state["reply_text"] = "A red-gold bauble."
    await _hermes_conn(port, voice_memory=memory).submit_voice_event(
        "K", VoiceEvent(text="what is on the tree?"))

    rebuilt = _hermes_conn(port, voice_memory=memory)   # e.g. after /api/config
    state["reply_text"] = "Found it."
    await rebuilt.submit_voice_event("K", VoiceEvent(text="find it"))
    assert state["body"]["messages"][:2] == [
        {"role": "user", "content": "what is on the tree?"},
        {"role": "assistant", "content": "A red-gold bauble."},
    ]
    assert len(memory) == 2

    # Without a shared memory a fresh connector starts empty.
    await _hermes_conn(port).submit_voice_event("K", VoiceEvent(text="again"))
    assert len(state["body"]["messages"]) == 1


# ---------------------------------------------------------------------------
# ORCH-R64 — error bodies are logged, never discarded
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_409_permission_denied_body_is_logged_and_raised(gateway_capture, caplog):
    """@req ORCH-R64: Hermes' 409 permission_denied raises GatewaySessionError
    carrying status, error code and message, and logs them — without the
    bearer token."""
    from otto_voice.orchestration.backends.gateway import GatewaySessionError

    port, state = gateway_capture
    state["status"] = 409
    state["error_body"] = (
        '{"error":{"message":"permission_denied","type":"invalid_request_error",'
        '"code":"permission_denied"}}'
    )
    conn = _hermes_conn(port)
    conn._token = "SECRET-TOKEN"  # noqa: SLF001
    with caplog.at_level("WARNING"), pytest.raises(GatewaySessionError) as exc:
        await conn.submit_voice_event("K", VoiceEvent(text="hi"))
    assert exc.value.detail == "http 409 code=permission_denied message=permission_denied"
    logged = [r.getMessage() for r in caplog.records]
    assert any("http 409 code=permission_denied message=permission_denied" in m for m in logged)
    assert not any("SECRET-TOKEN" in m for m in logged)


def test_http_error_detail_shapes():
    """@req ORCH-R64: error detail from a JSON error object, a JSON body
    without one, a plain-text body, and an empty body."""
    from otto_voice.orchestration.backends.gateway.connector import http_error_detail

    assert http_error_detail(500, '{"error":{"message":"boom"}}') == "http 500 message=boom"
    assert http_error_detail(500, '{"error":{"code":"x"}}') == "http 500 code=x"
    assert http_error_detail(502, '{"error":"flat"}') == 'http 502 body={"error":"flat"}'
    assert http_error_detail(502, "[1]") == "http 502 body=[1]"
    assert http_error_detail(503, "Bad Gateway") == "http 503 body=Bad Gateway"
    assert http_error_detail(504, "  ") == "http 504"


@pytest.mark.asyncio
async def test_5xx_error_carries_detail(gateway_capture):
    """@req ORCH-R64: other HTTP errors raise GatewayError(HTTP_<status>)
    with the body detail."""
    from otto_voice.orchestration.backends.gateway import GatewayError

    port, state = gateway_capture
    state["status"] = 500
    state["error_body"] = "kaput"
    with pytest.raises(GatewayError) as exc:
        await _hermes_conn(port).submit_voice_event("K", VoiceEvent(text="hi"))
    assert exc.value.code == "HTTP_500"
    assert exc.value.detail == "http 500 body=kaput"


# ---------------------------------------------------------------------------
# ORCH-R6E — each voice exchange is posted into the chat
# ---------------------------------------------------------------------------

_SECRET = "s3cret"


def _posting_conn(port, **kw):
    return _hermes_conn(
        port,
        hermes_post_voice=True,
        hermes_webhook_url=f"http://127.0.0.1:{port}/webhooks/otto-voice",
        hermes_webhook_secret=_SECRET,
        **kw,
    )


def _art_event(heard="what time is dinner?"):
    return VoiceEvent(
        text=f"[Alex via voice, tone: casual, scene: kitchen]: {heard}",
        metadata={"speaker": "Alex", "transcript": heard},
    )


def test_voice_post_format_round_trips():
    """@req ORCH-R6E: one message, request line then answer line; an unknown
    speaker reads 'Someone'; the parser accepts Hermes' mirror header."""
    text = hermes.format_voice_post(
        speaker="Alex", request=" what time is dinner? ", answer="At seven.\nBring wine.",
        assistant_name="Otto")
    assert text == "\U0001F399 Alex (voice): what time is dinner?\n\U0001F50A Otto: At seven.\nBring wine."
    mirrored = f"[Webhook delivery: otto-voice]\n{text}"
    assert hermes.parse_voice_post(mirrored) == ("Alex", "what time is dinner?", "At seven.\nBring wine.")
    assert hermes.strip_mirror_header(mirrored) == text
    anon = hermes.format_voice_post(speaker="unknown", request="hi", answer="Hello.", assistant_name=" ")
    assert anon == "\U0001F399 Someone (voice): hi\n\U0001F50A Otto: Hello."
    assert hermes.format_voice_post(speaker=None, request="a", answer="b", assistant_name="Bot") \
        .startswith("\U0001F399 Someone (voice): a")
    assert hermes.parse_voice_post("Mum: dinner at 7?") is None


def test_telegram_target_from_session_key():
    """@req ORCH-R6E: chat and thread come from a telegram session key; the
    General topic (1) and non-telegram keys name no thread / no chat."""
    assert hermes.telegram_target("telegram:-100:7") == ("-100", "7")
    assert hermes.telegram_target("telegram:-100:1") == ("-100", "")
    assert hermes.telegram_target("telegram:-100") == ("-100", "")
    assert hermes.telegram_target("telegram:") == ("", "")
    assert hermes.telegram_target("K") == ("", "")


def test_build_history_splits_posted_exchanges_and_lists_them():
    """@req ORCH-R6E: a mirrored voice post becomes a user request plus an
    assistant answer; posted_voice_texts reports it (header stripped)."""
    post = hermes.format_voice_post(speaker="Alex", request="dinner?", answer="At seven.",
                                    assistant_name="Otto")
    rows = [
        {"role": "user", "content": "Mum: who cooks?", "timestamp": 1},
        {"role": "user", "content": f"[Webhook delivery: otto-voice]\n{post}", "timestamp": 2},
        {"role": "assistant", "content": post, "timestamp": 3},   # not a mirror row
        "junk",
    ]
    assert hermes.build_history(rows) == [
        {"role": "user", "content": "Mum: who cooks?\n[Alex via voice]: dinner?"},
        {"role": "assistant", "content": f"At seven.\n{post}"},
    ]
    assert hermes.posted_voice_texts(rows) == {post}


def test_sign_webhook_is_hermes_generic_v2():
    """@req ORCH-R6E: hex HMAC-SHA256 over '<timestamp>.<body>'."""
    import hashlib
    import hmac as hmac_mod

    expected = hmac_mod.new(b"k", b"123.{}", hashlib.sha256).hexdigest()
    assert hermes.sign_webhook("k", "123", b"{}") == expected


@pytest.mark.asyncio
async def test_voice_exchange_is_posted_once_signed_with_target(gateway_capture):
    """@req ORCH-R6E: a voice turn produces one signed webhook post carrying
    the formatted request + answer and the chat target from session_key."""
    import json as json_mod

    port, state = gateway_capture
    state["reply_text"] = "At seven. [VOICE_CONTINUE]"
    conn = _posting_conn(port)
    reply = await conn.submit_voice_event("telegram:-100:7", _art_event())
    await conn.wait_voice_posts()
    assert len(state["posts"]) == 1
    post = state["posts"][0]
    payload = json_mod.loads(post["raw"])
    assert payload == {
        "event_type": "otto_voice",
        "text": f"\U0001F399 Alex (voice): what time is dinner?\n\U0001F50A Otto: {reply.text}",
        "chat_id": "-100",
        "thread_id": "7",
        "speaker": "Alex",
        "request": "what time is dinner?",
        "answer": "At seven.",
    }
    ts = post["headers"]["X-Webhook-Timestamp"]
    assert post["headers"]["X-Webhook-Signature-V2"] == hermes.sign_webhook(_SECRET, ts, post["raw"])
    await conn.wait_voice_posts()   # nothing in flight: no-op


@pytest.mark.asyncio
async def test_voice_post_falls_back_to_event_text_without_metadata(gateway_capture):
    """@req ORCH-R6E: without a transcript in metadata the event text is posted."""
    import json as json_mod

    port, state = gateway_capture
    conn = _posting_conn(port, assistant_name="Jarvis")
    await conn.submit_voice_event("K", VoiceEvent(text="hello"))
    await conn.wait_voice_posts()
    payload = json_mod.loads(state["posts"][0]["raw"])
    assert payload["text"] == "\U0001F399 Someone (voice): hello\n\U0001F50A Jarvis: hi back"
    assert payload["chat_id"] == "" and payload["thread_id"] == ""


@pytest.mark.asyncio
async def test_voice_post_off_by_default_and_skips_empty_or_unconfigured(gateway_capture, caplog):
    """@req ORCH-R6E: nothing is posted when posting is off, the reply is
    empty, or the webhook url/secret is missing (a warning is logged)."""
    port, state = gateway_capture
    conn = _hermes_conn(port)
    await conn.submit_voice_event("K", _art_event())
    state["reply_text"] = ""
    await _posting_conn(port).submit_voice_event("K", _art_event())
    state["reply_text"] = "ok"
    unconfigured = _hermes_conn(port, hermes_post_voice=True, hermes_webhook_url="u")
    with caplog.at_level("WARNING"):
        await unconfigured.submit_voice_event("K", _art_event())
    await conn.wait_voice_posts()
    assert state["posts"] == []
    assert any("webhook url or secret is not set" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_voice_post_failure_is_logged_not_raised(gateway_capture, free_tcp_port, caplog):
    """@req ORCH-R6E: a refused or unreachable post never fails the turn."""
    port, state = gateway_capture
    state["post_status"] = 502
    conn = _posting_conn(port)
    with caplog.at_level("WARNING"):
        reply = await conn.submit_voice_event("K", _art_event())
        await conn.wait_voice_posts()
    assert reply.text == "hi back"
    assert any("posting the voice exchange to the chat failed: http 502" in r.getMessage()
               for r in caplog.records)

    dead = _hermes_conn(port, hermes_post_voice=True, hermes_webhook_secret="x",
                        hermes_webhook_url=f"http://127.0.0.1:{free_tcp_port()}/webhooks/x")
    await dead.submit_voice_event("K", _art_event())
    await dead.wait_voice_posts()
    assert sum("posting the voice exchange" in r.getMessage() for r in caplog.records) == 2


@pytest.mark.asyncio
async def test_posted_exchange_is_not_replayed_twice(gateway_capture):
    """@req ORCH-R6E / ORCH-R6C: once the chat transcript carries a posted
    exchange it is used from there, and the in-memory copy is skipped; until
    then (post not mirrored yet) the memory copy is replayed."""
    port, state = gateway_capture
    state["sessions"] = _GROUP
    conn = _posting_conn(port)
    state["reply_text"] = "At seven."
    await conn.submit_voice_event("telegram:-100:1", _art_event())
    await conn.wait_voice_posts()
    posted = state["posts"][0]
    import json as json_mod
    text = json_mod.loads(posted["raw"])["text"]

    # Not mirrored yet: the memory copy is replayed.
    state["reply_text"] = "Pasta."
    await conn.submit_voice_event("telegram:-100:1", _art_event("and what?"))
    assert state["body"]["messages"][0]["content"].startswith("[Alex via voice, tone: casual")

    # Mirrored now: the chat carries both exchanges; the first comes from
    # the chat once, not again from memory.
    await conn.wait_voice_posts()
    second = json_mod.loads(state["posts"][1]["raw"])["text"]
    state["messages"] = [
        {"role": "user", "content": f"[Webhook delivery: otto-voice]\n{text}", "timestamp": 1},
        {"role": "user", "content": f"[Webhook delivery: otto-voice]\n{second}", "timestamp": 2},
    ]
    state["reply_text"] = "Yes."
    await conn.submit_voice_event("telegram:-100:1", _art_event("sure?"))
    msgs = state["body"]["messages"]
    assert msgs[:4] == [
        {"role": "user", "content": "[Alex via voice]: what time is dinner?"},
        {"role": "assistant", "content": "At seven."},
        {"role": "user", "content": "[Alex via voice]: and what?"},
        {"role": "assistant", "content": "Pasta."},
    ]
    assert len(msgs) == 5
    assert msgs[-1]["content"].startswith("[Alex via voice, tone: casual, scene: kitchen]: sure?")
