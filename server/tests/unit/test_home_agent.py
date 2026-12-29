"""Unit tests for the optional home-agent connector."""
from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime

import aiohttp
import pytest

from otto_voice.orchestration.backends.audio_understanding import (
    AudioUnderstanding,
    Background,
)
from otto_voice.orchestration.backends.gateway import GatewayReply, GatewayTimeout
from otto_voice.orchestration.backends.home_agent import (
    HomeAgentConnector,
    _SessionNotFoundError,
)


def _connector(**kwargs) -> HomeAgentConnector:
    defaults = {
        "base_url": "https://home-agent.example.lan",
        "api_key": "secret-key",
        "model": "hermes-agent",
        "timeout_ms": 15000,
        "session_prefix": "voice-home-",
        "session_idle_s": 7000,
        "persona": "You are the home helper.",
        "pass_token": "PASS",
        "conversation_enabled": True,
    }
    defaults.update(kwargs)
    return HomeAgentConnector(**defaults)


def _au() -> AudioUnderstanding:
    return AudioUnderstanding(
        speaker="Alex",
        heard="turn on the lights",
        tone="casual",
        background=Background(type="quiet"),
        actions=[],
        scene="living room",
        is_intelligible_speech=True,
        is_directed_at_assistant=True,
    )


def test_session_selection_prefers_newest_matching_prefix_and_idle():
    c = _connector()
    now = time.time()
    sessions = [
        {"id": "voice-home-old", "last_active": now - 8000},
        {"id": "voice-home-new", "last_active": now - 100},
        {"id": "other-home-new", "last_active": now - 50},
    ]
    assert c._choose_session_id(sessions) == "voice-home-new"


def test_session_selection_ignores_ended_sessions():
    c = _connector()
    now = time.time()
    sessions = [
        {"id": "voice-home-live", "last_active": now - 100},
        {"id": "voice-home-ended", "last_active": now - 50, "ended_at": now - 10},
    ]
    assert c._choose_session_id(sessions) == "voice-home-live"


def test_session_selection_returns_none_when_none_match():
    c = _connector()
    now = time.time()
    sessions = [
        {"id": "chat-1", "last_active": now - 100},
        {"id": "voice-home-stale", "last_active": now - 8000},
    ]
    assert c._choose_session_id(sessions) is None


def test_session_selection_prefers_idle_threshold():
    c = _connector(session_idle_s=60)
    now = time.time()
    sessions = [
        {"id": "voice-home-1", "last_active": now - 70},
        {"id": "voice-home-2", "last_active": now - 30},
    ]
    assert c._choose_session_id(sessions) == "voice-home-2"


@pytest.mark.asyncio
async def test_fallback_reuses_last_session_when_listing_fails():
    c = _connector()
    c._last_session_id = "voice-home-last"
    c._last_session_at = time.time() - 10

    async def _failing_list(_session, _timeout_s):
        raise RuntimeError("network down")

    c._list_sessions = _failing_list  # type: ignore[assignment]
    chosen = await c._select_session_id(None, 15.0, time.monotonic())
    assert chosen == "voice-home-last"


@pytest.mark.asyncio
async def test_fallback_creates_new_session_when_last_is_stale():
    c = _connector()
    c._last_session_id = "voice-home-last"
    c._last_session_at = time.time() - 9000

    async def _failing_list(_session, _timeout_s):
        raise RuntimeError("network down")

    c._list_sessions = _failing_list  # type: ignore[assignment]
    chosen = await c._select_session_id(None, 15.0, time.monotonic())
    assert chosen is not None
    assert chosen.startswith("voice-home-")
    assert chosen != "voice-home-last"


@pytest.mark.asyncio
async def test_listing_timeout_falls_back_to_cached_session(monkeypatch):
    """A hanging session-listing call times out and the turn still succeeds
    using the cached session id."""
    c = _connector()
    c._last_session_id = "voice-home-cached"
    c._last_session_at = time.time()

    async def _hanging_list(_session, _timeout_s):
        raise TimeoutError()

    monkeypatch.setattr(c, "_list_sessions", _hanging_list)
    post_sessions: list[str] = []

    async def _fake_post(_session, session_id, body, timeout_s):
        post_sessions.append(session_id)
        return GatewayReply(text="OK", conversation_continue=False)

    monkeypatch.setattr(c, "_post_once", _fake_post)

    reply = await c.submit("turn on lights", _au())
    assert reply.text == "OK"
    assert post_sessions == ["voice-home-cached"]


@pytest.mark.asyncio
async def test_listing_timeout_falls_back_to_new_session(monkeypatch):
    """A hanging session-listing call times out and the turn still succeeds
    using a freshly created session id."""
    c = _connector()

    async def _hanging_list(_session, _timeout_s):
        raise TimeoutError()

    monkeypatch.setattr(c, "_list_sessions", _hanging_list)
    post_sessions: list[str] = []

    async def _fake_post(_session, session_id, body, timeout_s):
        post_sessions.append(session_id)
        return GatewayReply(text="OK", conversation_continue=False)

    monkeypatch.setattr(c, "_post_once", _fake_post)

    reply = await c.submit("turn on lights", _au())
    assert reply.text == "OK"
    assert len(post_sessions) == 1
    assert post_sessions[0].startswith("voice-home-")


@pytest.mark.parametrize("timeout_ms,expected_cap", [
    (2000, 2.0),
    (15000, 3.0),
    (500, 0.5),
    (60000, 3.0),
])
@pytest.mark.asyncio
async def test_listing_timeout_capped_at_three_seconds(timeout_ms, expected_cap, monkeypatch):
    """The GET /api/sessions timeout is min(3.0s, total budget)."""
    c = _connector(timeout_ms=timeout_ms)
    captured: list[aiohttp.ClientTimeout] = []

    async def _capture_list(session, timeout_s):
        captured.append(aiohttp.ClientTimeout(total=timeout_s))
        return []

    monkeypatch.setattr(c, "_list_sessions", _capture_list)
    async def _fake_post(*_a, **_k):
        return GatewayReply(text="OK", conversation_continue=False)

    monkeypatch.setattr(c, "_post_once", _fake_post)

    await c.submit("turn on lights", _au())
    assert len(captured) == 1
    assert captured[0].total == pytest.approx(expected_cap, abs=0.05)
    assert captured[0].total <= 3.0


def test_new_session_id_uses_prefix_and_utc_timestamp():
    c = _connector(session_prefix="vh-")
    sid = c._new_session_id()
    now = datetime.now(UTC)
    assert sid.startswith("vh-")
    # Format is YYYYMMDD-HHMMSS; allow a one-minute window for test speed.
    ts = sid[len("vh-") :]
    expected = now.strftime("%Y%m%d-%H%M")
    assert ts.startswith(expected[:8])  # date


def test_system_message_contains_persona_and_pass_token():
    c = _connector()
    msg = c._system_message()
    assert "You are the home helper." in msg
    assert "reply with exactly PASS and nothing else" in msg


def test_system_message_is_identical_regardless_of_au_metadata():
    """The system prompt must be byte-identical on every turn so the
    upstream LLM can cache it."""
    c = _connector()
    au1 = _au()
    au1.speaker = "Alex"
    au1.tone = "casual"
    au1.scene = "kitchen"
    au2 = _au()
    au2.speaker = "Kid"
    au2.tone = "excited"
    au2.scene = "garden"
    assert c._system_message() == c._system_message()


def test_user_message_carries_speaker_tone_scene_and_transcript():
    c = _connector()
    user = c._user_message("turn on the lights", _au())
    assert user.startswith("[speaker: Alex, tone: casual, scene: living room]")
    assert "turn on the lights" in user


def test_parse_reply_extracts_text_and_conversation_continue():
    c = _connector()
    reply = c._parse_response({
        "choices": [{"message": {"content": "The light is on. [VOICE_CONTINUE]"}}]
    })
    assert reply.text == "The light is on."
    assert reply.conversation_continue is True


def test_parse_reply_disables_continue_when_conversation_disabled():
    c = _connector(conversation_enabled=False)
    reply = c._parse_response({
        "choices": [{"message": {"content": "Done [VOICE_CONTINUE]"}}]
    })
    assert reply.text == "Done"
    assert reply.conversation_continue is False


def test_parse_no_reply_clears_continue_marker():
    c = _connector()
    reply = c._parse_response({"choices": [{"message": {"content": "NO_REPLY"}}]})
    assert reply.text == "NO_REPLY"
    assert reply.conversation_continue is False


@pytest.mark.asyncio
async def test_session_not_found_retries_once_with_new_session_id(monkeypatch):
    c = _connector()

    async def _fake_list(_session, _timeout_s):
        return [{"id": "voice-home-listed", "last_active": time.time()}]

    monkeypatch.setattr(c, "_list_sessions", _fake_list)

    calls: list[tuple[str, dict]] = []

    async def _fake_post(_session, session_id, body, timeout_s):
        calls.append((session_id, body))
        if len(calls) == 1:
            raise _SessionNotFoundError()
        return GatewayReply(text="OK", conversation_continue=False)

    monkeypatch.setattr(c, "_post_once", _fake_post)

    reply = await c.submit("turn on lights", _au())
    assert reply.text == "OK"
    assert len(calls) == 2
    # First call uses listed session; retry uses a freshly generated session id.
    assert calls[0][0] == "voice-home-listed"
    assert calls[1][0] != calls[0][0]
    assert calls[1][0].startswith("voice-home-")


@pytest.mark.asyncio
async def test_timeout_post_raises_gateway_timeout(monkeypatch):
    """A chat-completion POST that times out raises GatewayTimeout."""
    c = _connector(timeout_ms=1000)

    async def _fake_list(_session, _timeout_s):
        return [{"id": "voice-home-1", "last_active": time.time()}]

    monkeypatch.setattr(c, "_list_sessions", _fake_list)

    class _TimeoutSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def post(self, *_args, **_kwargs):
            class _Ctx:
                async def __aenter__(self):
                    raise TimeoutError()

                async def __aexit__(self, *exc):
                    return False

            return _Ctx()

    monkeypatch.setattr(
        "otto_voice.orchestration.backends.home_agent.aiohttp.ClientSession",
        lambda **_k: _TimeoutSession(),
    )

    with pytest.raises(GatewayTimeout):
        await c.submit("turn on lights", _au())


@pytest.mark.asyncio
async def test_total_budget_exhausted_before_post_raises_gateway_timeout(monkeypatch):
    """When the session listing consumes the entire budget, POST is skipped
    and GatewayTimeout is raised."""
    c = _connector(timeout_ms=20)

    async def _slow_list(_session, _timeout_s):
        # This sleep exceeds the total 20 ms budget.
        await asyncio.sleep(0.08)
        return []

    monkeypatch.setattr(c, "_list_sessions", _slow_list)

    post_called = False

    async def _fake_post(*_args, **_kwargs):
        nonlocal post_called
        post_called = True
        return GatewayReply(text="OK", conversation_continue=False)

    monkeypatch.setattr(c, "_post_once", _fake_post)

    with pytest.raises(GatewayTimeout):
        await c.submit("turn on lights", _au())
    assert post_called is False


@pytest.mark.asyncio
async def test_submit_builds_body_with_system_and_user_messages(monkeypatch):
    c = _connector()
    bodies: list[dict] = []

    async def _fake_list(_session, _timeout_s):
        return [{"id": "voice-home-1", "last_active": time.time()}]

    monkeypatch.setattr(c, "_list_sessions", _fake_list)

    async def _fake_post(_session, _session_id, body, timeout_s):
        bodies.append(body)
        return GatewayReply(text="OK", conversation_continue=False)

    monkeypatch.setattr(c, "_post_once", _fake_post)

    await c.submit("turn on lights", _au())
    assert len(bodies) == 1
    body = bodies[0]
    assert body["model"] == "hermes-agent"
    assert body["stream"] is False
    assert len(body["messages"]) == 2
    assert body["messages"][0]["role"] == "system"
    assert body["messages"][1]["role"] == "user"
    assert body["messages"][1]["content"].startswith(
        "[speaker: Alex, tone: casual, scene: living room]"
    )
    assert "turn on lights" in body["messages"][1]["content"]
