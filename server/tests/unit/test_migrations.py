"""Regression tests for automatic Hermes-only upgrade migrations."""
from __future__ import annotations

import json
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from custom_components.otto_voice import async_migrate_entry
from custom_components.otto_voice.const import CONFIG_ENTRY_VERSION

from otto_voice.core.api import ControlApi
from otto_voice.core.config import ConfigStore, RuntimeConfig
from otto_voice.core.state import RuntimeState, StateMachine


def _payload() -> dict:
    return {
        "gateway": {
            "base_url": "https://hermes.example.com",
            "gateway_token": "test-token",
            "session_key": "test-session",
        },
        "esphome": {
            "host": "voice-satellite.local",
            "udp_port": 6055,
            "mdns_timeout_s": 1.5,
        },
        "audio_understanding": {
            "backend": "gemini",
            "gemini": {"api_key": "test-key"},
        },
        "tts": {
            "backend": "elevenlabs",
            "elevenlabs": {"api_key": "test-key", "voice_id": "test-voice"},
        },
    }


def _obsolete_gateway(provider: str) -> dict:
    return {
        "gateway_provider": provider,
        "agent_target": "openclaw/default",
        "message_channel": "telegram",
        "backend_model_override": "test-model",
        "model_override": "older-test-model",
    }


def _assert_clean_gateway(raw: dict) -> None:
    gateway = raw["gateway"]
    assert gateway["base_url"] == "https://hermes.example.com"
    assert gateway["gateway_token"] == "test-token"
    assert gateway["session_key"] == "test-session"
    assert not {
        "gateway_provider",
        "agent_target",
        "message_channel",
        "backend_model_override",
        "model_override",
    } & gateway.keys()
    assert raw["esphome"]["udp_port"] == 6055
    assert raw["esphome"]["mdns_timeout_s"] == 1.5


def _log_records(caplog, level: int) -> list[logging.LogRecord]:
    return [
        record
        for record in caplog.records
        if record.name == "otto_voice.core.config" and record.levelno == level
    ]


def test_load_migrates_old_runtime_json_and_logs_key_names_only(
    tmp_path: Path, caplog
):
    """@req CORE-R19: old runtime files load, are cleaned, and log safely."""
    path = tmp_path / "runtime.json"
    payload = _payload()
    payload["gateway"].update(_obsolete_gateway("openclaw"))
    path.write_text(json.dumps(payload))
    store = ConfigStore(path)

    with caplog.at_level(logging.INFO, logger="otto_voice.core.config"):
        config = store.load()

    assert isinstance(config, RuntimeConfig)
    _assert_clean_gateway(json.loads(path.read_text()))
    infos = _log_records(caplog, logging.INFO)
    warnings = _log_records(caplog, logging.WARNING)
    assert len(infos) == 1
    assert len(warnings) == 1
    message = infos[0].getMessage()
    assert "gateway.agent_target" in message
    assert "gateway.backend_model_override" in message
    assert "gateway.gateway_provider" in message
    assert "gateway.message_channel" in message
    assert "gateway.model_override" in message
    assert "openclaw/default" not in message
    assert "test-model" not in message
    assert "OpenClaw" in warnings[0].getMessage()
    assert "Hermes" in warnings[0].getMessage()

    caplog.clear()
    assert ConfigStore(path).load() is not None
    assert _log_records(caplog, logging.INFO) == []
    assert _log_records(caplog, logging.WARNING) == []


class _Request:
    remote = None
    can_read_body = True

    def __init__(self, payload: dict) -> None:
        self._payload = payload

    async def json(self) -> dict:
        return self._payload


def _control_api(store: ConfigStore) -> ControlApi:
    state = StateMachine()

    async def on_bootstrap(config: RuntimeConfig) -> None:
        state.set_configured(True, degraded=False)
        if state.state == RuntimeState.UNCONFIGURED:
            state.transition(RuntimeState.IDLE)

    async def noop(*_args) -> None:
        return None

    return ControlApi(
        host="",
        port=0,
        state=state,
        config_store=store,
        on_bootstrap=on_bootstrap,
        on_restart=noop,
        on_test_announcement=noop,
    )


@pytest.mark.asyncio
async def test_bootstrap_accepts_and_cleans_old_full_payload(
    tmp_path: Path, caplog
):
    """@req CORE-R19: old bootstrap payloads remain valid."""
    store = ConfigStore(tmp_path / "runtime.json")
    api = _control_api(store)
    payload = _payload()
    payload["gateway"].update(_obsolete_gateway("openclaw"))

    with caplog.at_level(logging.INFO, logger="otto_voice.core.config"):
        response = await api._bootstrap(_Request(payload))

    assert response.status == 200
    _assert_clean_gateway(json.loads((tmp_path / "runtime.json").read_text()))
    assert len(_log_records(caplog, logging.INFO)) == 1
    assert len(_log_records(caplog, logging.WARNING)) == 1


@pytest.mark.asyncio
async def test_partial_reload_accepts_and_cleans_old_gateway_fields(
    tmp_path: Path, caplog
):
    """@req CORE-R19: old partial reloads merge without obsolete fields."""
    store = ConfigStore(tmp_path / "runtime.json")
    store.apply(_payload())
    api = _control_api(store)

    with caplog.at_level(logging.INFO, logger="otto_voice.core.config"):
        response = await api._reload(
            _Request({"gateway": _obsolete_gateway("hermes")})
        )

    assert response.status == 200
    _assert_clean_gateway(json.loads((tmp_path / "runtime.json").read_text()))
    assert len(_log_records(caplog, logging.INFO)) == 1
    assert _log_records(caplog, logging.WARNING) == []


@pytest.mark.asyncio
async def test_ha_migration_cleans_data_and_options_and_preserves_new_fields():
    update_entry = MagicMock()
    hass = SimpleNamespace(
        config_entries=SimpleNamespace(async_update_entry=update_entry)
    )
    obsolete = {
        "gateway_provider": "openclaw",
        "gateway_agent_target": "openclaw/default",
        "gateway_message_channel": "telegram",
        "gateway_backend_model_override": "test-model",
        "gateway_model_override": "older-test-model",
    }
    entry = SimpleNamespace(
        version=1,
        data={
            "voice_server_base_url": "http://homeassistant.local:8766",
            "gateway_base_url": "https://hermes.example.com",
            "esphome_udp_port": 6055,
            "esphome_mdns_timeout_s": 1.5,
            **obsolete,
        },
        options={
            "esphome_udp_port": 6055,
            "esphome_mdns_timeout_s": 1.5,
            **obsolete,
        },
    )

    assert await async_migrate_entry(hass, entry) is True
    update_entry.assert_called_once_with(
        entry,
        data={
            "voice_server_base_url": "http://homeassistant.local:8766",
            "gateway_base_url": "https://hermes.example.com",
            "esphome_udp_port": 6055,
            "esphome_mdns_timeout_s": 1.5,
        },
        options={"esphome_udp_port": 6055, "esphome_mdns_timeout_s": 1.5},
        version=CONFIG_ENTRY_VERSION,
    )
    assert CONFIG_ENTRY_VERSION == 2


@pytest.mark.asyncio
async def test_ha_migration_leaves_current_entries_untouched():
    update_entry = MagicMock()
    hass = SimpleNamespace(
        config_entries=SimpleNamespace(async_update_entry=update_entry)
    )
    entry = SimpleNamespace(
        version=CONFIG_ENTRY_VERSION,
        data={"gateway_base_url": "https://hermes.example.com"},
        options={},
    )

    assert await async_migrate_entry(hass, entry) is True
    update_entry.assert_not_called()
