"""Unit tests tracing the gateway-provider requirements (OpenClaw + Hermes).

Each test covers exactly one normative "shall" from the connector
contract section in
``server/otto_voice/orchestration/README.md`` (ORCH-R60..R69),
the OpenClaw-config requirements in
``server/otto_voice/core/README.md`` (CORE-R14, CORE-R19), and the
contract document at ``docs/contracts/openclaw-connector.md``.

Doxygen link format: ``@req ORCH-Rn`` or ``@req CORE-Rn``.
"""
from __future__ import annotations

import asyncio
from typing import Any

import aiohttp
import pytest
from aiohttp import web
from pydantic import ValidationError

from otto_voice.core.config import OpenClawConfig, RuntimeConfig
from otto_voice.orchestration.backends.openclaw import (
    OpenClawHttpConnector,
    OpenClawReply,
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
    }

    async def handler(request: web.Request) -> web.Response:
        state["headers"] = dict(request.headers)
        state["body"] = await request.json()
        return web.json_response(
            {"choices": [{"message": {"content": state["reply_text"]}}]}
        )

    app = web.Application()
    app.router.add_post("/v1/chat/completions", handler)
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
        "openclaw": {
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
    cfg = OpenClawConfig(base_url="http://x", gateway_token="t", session_key="s")
    assert cfg.gateway_provider == "openclaw"


def test_gateway_provider_accepts_hermes():
    """@req CORE-R19: gateway_provider accepts 'hermes'."""
    cfg = OpenClawConfig(
        base_url="http://x", gateway_token="t", session_key="s",
        gateway_provider="hermes",
    )
    assert cfg.gateway_provider == "hermes"


def test_gateway_provider_unknown_value_fails_validation():
    """@req CORE-R19: unknown gateway_provider values fail Pydantic validation."""
    with pytest.raises(ValidationError):
        OpenClawConfig(
            base_url="http://x", gateway_token="t", session_key="s",
            gateway_provider="bogus_provider",
        )


def test_message_channel_accepts_null():
    """@req CORE-R19: message_channel accepts null (Hermes use case)."""
    cfg = OpenClawConfig(
        base_url="http://x", gateway_token="t", session_key="s",
        gateway_provider="hermes", message_channel=None,
    )
    assert cfg.message_channel is None


# ---------------------------------------------------------------------------
# CORE-R14 — required_secrets adds backend_model_override under Hermes
# ---------------------------------------------------------------------------


def test_hermes_missing_model_override_appears_in_required_secrets():
    """@req CORE-R14: Hermes without backend_model_override is reported missing."""
    cfg = RuntimeConfig.model_validate(_min_payload(
        openclaw={
            "gateway_provider": "hermes",
            "base_url": "http://x", "gateway_token": "t", "session_key": "s",
            # backend_model_override deliberately omitted.
        }
    ))
    assert "openclaw.backend_model_override" in cfg.required_secrets()


def test_hermes_with_model_override_does_not_report_missing():
    """@req CORE-R14: Hermes with a configured override is not reported missing."""
    cfg = RuntimeConfig.model_validate(_min_payload(
        openclaw={
            "gateway_provider": "hermes",
            "base_url": "http://x", "gateway_token": "t", "session_key": "s",
            "backend_model_override": "google/gemini-2.5-pro",
        }
    ))
    assert "openclaw.backend_model_override" not in cfg.required_secrets()


def test_openclaw_provider_does_not_require_model_override():
    """@req CORE-R14: OpenClaw provider does NOT require backend_model_override."""
    cfg = RuntimeConfig.model_validate(_min_payload(
        openclaw={
            "gateway_provider": "openclaw",
            "base_url": "http://x", "gateway_token": "t", "session_key": "s",
            # backend_model_override omitted — fine for OpenClaw.
        }
    ))
    assert "openclaw.backend_model_override" not in cfg.required_secrets()


# ---------------------------------------------------------------------------
# ORCH-R62 — both providers POST to /v1/chat/completions
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_openclaw_provider_posts_to_chat_completions(gateway_capture):
    """@req ORCH-R62: OpenClaw provider posts to /v1/chat/completions."""
    port, state = gateway_capture
    conn = OpenClawHttpConnector(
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
    conn = OpenClawHttpConnector(
        f"http://127.0.0.1:{port}", "tok",
        gateway_provider="hermes", backend_model_override="google/gemini-2.5-pro",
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
    conn = OpenClawHttpConnector(
        f"http://127.0.0.1:{port}", "tok", gateway_provider="openclaw",
    )
    await conn.submit_voice_event("MY-SESSION", VoiceEvent(text="hi"))
    assert state["headers"].get("x-openclaw-session-key") == "MY-SESSION"


@pytest.mark.asyncio
async def test_openclaw_provider_sends_message_channel_header(gateway_capture):
    """@req ORCH-R63: OpenClaw provider sends x-openclaw-message-channel header."""
    port, state = gateway_capture
    conn = OpenClawHttpConnector(
        f"http://127.0.0.1:{port}", "tok",
        gateway_provider="openclaw", message_channel="telegram",
    )
    await conn.submit_voice_event("S", VoiceEvent(text="hi"))
    assert state["headers"].get("x-openclaw-message-channel") == "telegram"


@pytest.mark.asyncio
async def test_openclaw_provider_sends_model_override_header_when_configured(gateway_capture):
    """@req ORCH-R63: OpenClaw provider sends x-openclaw-model when overridden."""
    port, state = gateway_capture
    conn = OpenClawHttpConnector(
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
    conn = OpenClawHttpConnector(
        f"http://127.0.0.1:{port}", "tok", gateway_provider="openclaw",
    )
    await conn.submit_voice_event("S", VoiceEvent(text="hi"))
    assert "x-openclaw-model" not in state["headers"]


@pytest.mark.asyncio
async def test_openclaw_body_uses_agent_target_as_model(gateway_capture):
    """@req ORCH-R63: OpenClaw body's `model` field is `agent_target`."""
    port, state = gateway_capture
    conn = OpenClawHttpConnector(
        f"http://127.0.0.1:{port}", "tok",
        gateway_provider="openclaw", agent_target="openclaw/custom",
    )
    await conn.submit_voice_event("S", VoiceEvent(text="hi"))
    assert state["body"]["model"] == "openclaw/custom"


@pytest.mark.asyncio
async def test_openclaw_body_wraps_text_in_voice_intercom_envelope(gateway_capture):
    """@req ORCH-R63: OpenClaw body wraps text in [VOICE_INTERCOM_API] envelope."""
    port, state = gateway_capture
    conn = OpenClawHttpConnector(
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
    conn = OpenClawHttpConnector(
        f"http://127.0.0.1:{port}", "tok",
        gateway_provider="hermes", backend_model_override="google/gemini-2.5-pro",
    )
    await conn.submit_voice_event("HERMES-SESS", VoiceEvent(text="hi"))
    assert state["headers"].get("x-hermes-session-key") == "HERMES-SESS"


@pytest.mark.asyncio
async def test_hermes_does_not_send_x_openclaw_headers(gateway_capture):
    """@req ORCH-R67: Hermes provider sends NO x-openclaw-* headers."""
    port, state = gateway_capture
    conn = OpenClawHttpConnector(
        f"http://127.0.0.1:{port}", "tok",
        gateway_provider="hermes", backend_model_override="google/gemini-2.5-pro",
        message_channel="telegram",  # would set x-openclaw-message-channel for OpenClaw
    )
    await conn.submit_voice_event("S", VoiceEvent(text="hi"))
    for key in state["headers"]:
        assert not key.lower().startswith("x-openclaw-"), f"unexpected header {key}"


@pytest.mark.asyncio
async def test_hermes_sends_bearer_authorization(gateway_capture):
    """@req ORCH-R67: Hermes provider sends Authorization: Bearer <token>."""
    port, state = gateway_capture
    conn = OpenClawHttpConnector(
        f"http://127.0.0.1:{port}", "my-hermes-token",
        gateway_provider="hermes", backend_model_override="google/gemini-2.5-pro",
    )
    await conn.submit_voice_event("S", VoiceEvent(text="hi"))
    assert state["headers"].get("Authorization") == "Bearer my-hermes-token"


# ---------------------------------------------------------------------------
# ORCH-R68 — Hermes body shape
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_hermes_body_uses_backend_model_override_as_model(gateway_capture):
    """@req ORCH-R68: Hermes body's `model` is `backend_model_override`."""
    port, state = gateway_capture
    conn = OpenClawHttpConnector(
        f"http://127.0.0.1:{port}", "tok",
        gateway_provider="hermes", backend_model_override="google/gemini-2.5-pro",
    )
    await conn.submit_voice_event("S", VoiceEvent(text="hi"))
    assert state["body"]["model"] == "google/gemini-2.5-pro"


@pytest.mark.asyncio
async def test_hermes_body_starts_with_voice_event_text(gateway_capture):
    """@req ORCH-R68: Hermes body's content starts with the raw voice_event.text."""
    port, state = gateway_capture
    conn = OpenClawHttpConnector(
        f"http://127.0.0.1:{port}", "tok",
        gateway_provider="hermes", backend_model_override="google/gemini-2.5-pro",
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
    conn = OpenClawHttpConnector(
        f"http://127.0.0.1:{port}", "tok",
        gateway_provider="hermes", backend_model_override="google/gemini-2.5-pro",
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
    conn = OpenClawHttpConnector(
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
    conn = OpenClawHttpConnector(
        f"http://127.0.0.1:{port}", "tok",
        gateway_provider="hermes", backend_model_override="google/gemini-2.5-pro",
    )
    reply = await conn.submit_voice_event("S", VoiceEvent(text="hi"))
    assert reply.text == "sure thing"
    assert reply.conversation_continue is True


@pytest.mark.asyncio
async def test_openclaw_response_marker_detection_works(gateway_capture):
    """@req ORCH-R69: [VOICE_CONTINUE] in OpenClaw reply also triggers it."""
    port, state = gateway_capture
    state["reply_text"] = "sure [VOICE_CONTINUE]"
    conn = OpenClawHttpConnector(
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
    """@req ORCH-R64: Hermes provider 401 raises OpenClawAuthError."""
    from otto_voice.orchestration.backends.openclaw import OpenClawAuthError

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
        conn = OpenClawHttpConnector(
            f"http://127.0.0.1:{port}", "tok",
            gateway_provider="hermes", backend_model_override="x",
        )
        with pytest.raises(OpenClawAuthError):
            await conn.submit_voice_event("S", VoiceEvent(text="hi"))
    finally:
        await runner.cleanup()


# ---------------------------------------------------------------------------
# Provider readback property
# ---------------------------------------------------------------------------


def test_connector_exposes_gateway_provider():
    """@req ORCH-R61: connector exposes gateway_provider for inspection."""
    conn = OpenClawHttpConnector("http://x", "t", gateway_provider="hermes")
    assert conn.gateway_provider == "hermes"


def test_connector_default_provider_is_openclaw():
    """@req ORCH-R61: connector default provider is 'openclaw'."""
    conn = OpenClawHttpConnector("http://x", "t")
    assert conn.gateway_provider == "openclaw"
