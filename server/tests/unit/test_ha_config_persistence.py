"""Focused HA integration tests for the config-storage-on-disk path.

Scope: verify that a payload produced by the HA `otto_voice` integration
makes it into `/config/runtime.json` with the right shape and file mode,
and that a subsequent reload reads the same bytes back.

This intentionally does NOT exercise the full HA entity surface — just
the bytes-on-disk contract that is shared between the integration's
``_build_bootstrap_payload`` helper and the server's ``ConfigStore``.
"""
from __future__ import annotations

import asyncio
import json
import os
import stat
from pathlib import Path

import aiohttp
import pytest

from otto_voice.core.api import ControlApi
from otto_voice.core.config import ConfigStore, RuntimeConfig
from otto_voice.core.state import RuntimeState, StateMachine

# The HA integration's _build_bootstrap_payload is a pure function and
# can be imported directly once the HA framework stubs are installed
# (conftest.install_homeassistant_stubs runs at session import time).
from custom_components.otto_voice import _build_bootstrap_payload  # noqa: E402
from custom_components.otto_voice.const import (
    CONF_AU_BACKEND,
    CONF_BASE_URL,
    CONF_DEFAULT_OUTPUT_DEVICE,
    CONF_DEFAULT_VOLUME_PROFILE,
    CONF_ELEVENLABS_KEY,
    CONF_ELEVENLABS_VOICE,
    CONF_GEMINI_KEY,
    CONF_GATEWAY_AGENT_TARGET,
    CONF_GATEWAY_BASE_URL,
    CONF_GATEWAY_MESSAGE_CHANNEL,
    CONF_GATEWAY_MODEL_OVERRIDE,
    CONF_GATEWAY_SESSION,
    CONF_GATEWAY_TOKEN,
    CONF_ROOM_NAME,
    CONF_TTS_BACKEND,
)


# ---------------------------------------------------------------------------
# Helper: a config-entry style dict like HA's `entry.data`.
# ---------------------------------------------------------------------------


def _ha_entry_data(**over) -> dict:
    base = {
        CONF_BASE_URL: "http://otto-voice:8766",
        CONF_GATEWAY_BASE_URL: "https://openclaw.example",
        CONF_GATEWAY_TOKEN: "tok-secret",
        CONF_GATEWAY_SESSION: "sess-secret",
        CONF_GATEWAY_AGENT_TARGET: "openclaw/default",
        CONF_GATEWAY_MESSAGE_CHANNEL: "telegram",
        CONF_GATEWAY_MODEL_OVERRIDE: "",
        CONF_AU_BACKEND: "gemini",
        CONF_TTS_BACKEND: "elevenlabs",
        CONF_GEMINI_KEY: "gemini-secret",
        CONF_ELEVENLABS_KEY: "el-secret",
        CONF_ELEVENLABS_VOICE: "voice-id-1",
        CONF_DEFAULT_OUTPUT_DEVICE: "Living Room speaker",
        CONF_DEFAULT_VOLUME_PROFILE: "normal",
        CONF_ROOM_NAME: "Living Room",
    }
    base.update(over)
    return base


# ---------------------------------------------------------------------------
# Pure-function shape tests for _build_bootstrap_payload.
# ---------------------------------------------------------------------------


def test_build_payload_carries_gateway_secrets_into_correct_keys():
    payload = _build_bootstrap_payload(_ha_entry_data())
    assert payload["gateway"] == {
        "gateway_provider": "openclaw",
        "base_url": "https://openclaw.example",
        "gateway_token": "tok-secret",
        "session_key": "sess-secret",
        "agent_target": "openclaw/default",
        "message_channel": "telegram",
        "backend_model_override": None,
    }


def test_build_payload_routes_gemini_au_secret_under_audio_understanding():
    payload = _build_bootstrap_payload(_ha_entry_data())
    assert payload["audio_understanding"] == {
        "backend": "gemini",
        "gemini": {"api_key": "gemini-secret"},
    }


def test_build_payload_routes_elevenlabs_secret_and_voice_id():
    payload = _build_bootstrap_payload(_ha_entry_data())
    assert payload["tts"] == {
        "backend": "elevenlabs",
        "elevenlabs": {"api_key": "el-secret", "voice_id": "voice-id-1"},
    }


def test_build_payload_gemini_tts_branch_uses_gemini_key():
    payload = _build_bootstrap_payload(_ha_entry_data(speech_synthesis_backend="gemini"))
    assert payload["tts"]["backend"] == "gemini"
    assert payload["tts"]["gemini"]["api_key"] == "gemini-secret"


def test_build_payload_room_id_lowercased_and_underscored():
    payload = _build_bootstrap_payload(_ha_entry_data(room_name="Living Room"))
    assert payload["room"]["id"] == "living_room"
    assert payload["room"]["name"] == "Living Room"


def test_build_payload_model_override_empty_string_becomes_none():
    payload = _build_bootstrap_payload(_ha_entry_data(gateway_backend_model_override=""))
    assert payload["gateway"]["backend_model_override"] is None


def test_build_payload_model_override_nonempty_kept_verbatim():
    payload = _build_bootstrap_payload(
        _ha_entry_data(gateway_backend_model_override="anthropic/claude-sonnet-4-6")
    )
    assert payload["gateway"]["backend_model_override"] == "anthropic/claude-sonnet-4-6"


# ---------------------------------------------------------------------------
# End-to-end on-disk tests: the payload produced by the HA integration is
# accepted by the server's /bootstrap, lands on /config/runtime.json with
# mode 0600, and a /reload (no body) loads the same bytes back.
# ---------------------------------------------------------------------------


@pytest.fixture
async def server(tmp_path: Path, free_tcp_port):
    """Spin up the real ControlApi against a real ConfigStore on tmp_path."""
    state = StateMachine()
    store = ConfigStore(tmp_path / "runtime.json")

    bootstrap_calls: list[RuntimeConfig] = []

    async def on_bootstrap(cfg):
        bootstrap_calls.append(cfg)
        state.set_configured(True, degraded=False)
        if state.state == RuntimeState.UNCONFIGURED:
            state.transition(RuntimeState.IDLE)

    async def on_restart():
        return None

    async def on_test(_text):
        return None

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
    try:
        yield api, tmp_path, bootstrap_calls
    finally:
        await api.stop()


def _base_url(api: ControlApi) -> str:
    return f"http://127.0.0.1:{api._port}"  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_ha_payload_persists_to_runtime_json_with_mode_0600(server):
    api, tmp_path, _ = server
    payload = _build_bootstrap_payload(_ha_entry_data())

    async with aiohttp.ClientSession() as s:
        async with s.post(f"{_base_url(api)}/bootstrap", json=payload) as r:
            assert r.status == 200
            assert (await r.json())["accepted"] is True

    cfg_file = tmp_path / "runtime.json"
    assert cfg_file.exists(), "runtime.json should be on disk after /bootstrap"

    # Strict 0600 file mode: owner-read+write only, no group/other access.
    mode = stat.S_IMODE(os.stat(cfg_file).st_mode)
    assert mode == 0o600, f"runtime.json must be 0600; got 0o{mode:o}"

    # Persisted contents are the post-validation Pydantic dump and must
    # include every secret that the HA integration sent.
    on_disk = json.loads(cfg_file.read_text())
    assert on_disk["gateway"]["gateway_token"] == "tok-secret"
    assert on_disk["gateway"]["session_key"] == "sess-secret"
    assert on_disk["audio_understanding"]["gemini"]["api_key"] == "gemini-secret"
    assert on_disk["tts"]["elevenlabs"]["api_key"] == "el-secret"


@pytest.mark.asyncio
async def test_persisted_config_is_loaded_back_by_no_body_reload(server):
    api, tmp_path, calls = server

    # First, write a full config from HA to disk via /bootstrap.
    async with aiohttp.ClientSession() as s:
        await s.post(f"{_base_url(api)}/bootstrap", json=_build_bootstrap_payload(_ha_entry_data()))

        # Now hit /reload with NO body — server should re-read /config/runtime.json
        # from disk and re-apply the same effective config.
        async with s.post(
            f"{_base_url(api)}/reload",
            data="",
            headers={"Content-Type": "application/json"},
        ) as r:
            assert r.status == 200
            assert (await r.json())["accepted"] is True

    # Two bootstrap callbacks: one for /bootstrap, one for the disk-loaded reload.
    assert len(calls) == 2
    # Both produced the same effective openclaw fields (incl. secrets).
    assert calls[0].gateway.gateway_token == calls[1].gateway.gateway_token == "tok-secret"
    assert calls[0].gateway.session_key == calls[1].gateway.session_key == "sess-secret"


@pytest.mark.asyncio
async def test_runtime_json_survives_process_restart(server):
    """Simulate a server restart by constructing a fresh ConfigStore
    against the same file path and verifying it loads the same secrets."""
    api, tmp_path, _ = server
    payload = _build_bootstrap_payload(_ha_entry_data())

    async with aiohttp.ClientSession() as s:
        async with s.post(f"{_base_url(api)}/bootstrap", json=payload) as r:
            assert r.status == 200

    # A brand new ConfigStore (== fresh process) loads the persisted file.
    fresh = ConfigStore(tmp_path / "runtime.json")
    cfg = fresh.load()
    assert cfg is not None
    assert cfg.gateway.gateway_token == "tok-secret"
    assert cfg.tts.elevenlabs is not None and cfg.tts.elevenlabs.api_key == "el-secret"
    assert cfg.audio_understanding.gemini is not None
    assert cfg.audio_understanding.gemini.api_key == "gemini-secret"


@pytest.mark.asyncio
async def test_secrets_never_appear_in_state_endpoint(server):
    """The /state snapshot is what the HA coordinator polls; it must not
    leak any secret value. Spec §16.2."""
    api, _, _ = server
    payload = _build_bootstrap_payload(_ha_entry_data())

    async with aiohttp.ClientSession() as s:
        await s.post(f"{_base_url(api)}/bootstrap", json=payload)
        async with s.get(f"{_base_url(api)}/state") as r:
            snap_text = await r.text()

    for secret in ("tok-secret", "sess-secret", "gemini-secret", "el-secret"):
        assert secret not in snap_text, f"{secret!r} leaked into /state response"


def test_build_payload_sends_post_voice_switch_only_once_set():
    """The post-to-chat switch's entry option becomes
    gateway.hermes_post_voice; without it the key is not sent, so a
    console choice is not overridden (ORCH-R6E)."""
    assert "hermes_post_voice" not in _build_bootstrap_payload(_ha_entry_data())["gateway"]
    on = _build_bootstrap_payload(_ha_entry_data(), {"post_voice_to_chat": True})
    off = _build_bootstrap_payload(_ha_entry_data(), {"post_voice_to_chat": False})
    assert on["gateway"]["hermes_post_voice"] is True
    assert off["gateway"]["hermes_post_voice"] is False
    RuntimeConfig.model_validate(on)


def test_snapshot_reports_post_voice_to_chat():
    """/state carries post_voice_to_chat for the HA switch (ORCH-R6E)."""
    sm = StateMachine()
    assert sm.snapshot().as_json()["post_voice_to_chat"] is False
    sm.set_post_voice_to_chat(True)
    assert sm.snapshot().as_json()["post_voice_to_chat"] is True
