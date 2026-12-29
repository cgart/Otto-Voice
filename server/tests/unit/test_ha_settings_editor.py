"""Tests for the server-backed Home Assistant settings editor."""
from __future__ import annotations

import importlib.util
import json
import logging
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from otto_voice.core.api import ControlApi
from otto_voice.core.config import (
    ConfigStore,
    RuntimeConfig,
    changed_paths,
    deep_merge,
)
from otto_voice.core.state import RuntimeState, StateMachine
from otto_voice.webadmin.logbuffer import LogRingBuffer
from otto_voice.webadmin.server import WebAdminServer

# Load the pure integration helpers by path. Importing them must not import
# Home Assistant or execute the integration package's __init__.py.
_HELPER_PATH = (
    Path(__file__).parents[3]
    / "custom_components"
    / "otto_voice"
    / "payloads.py"
)
_SPEC = importlib.util.spec_from_file_location("otto_voice_test_payloads", _HELPER_PATH)
assert _SPEC is not None and _SPEC.loader is not None
payloads = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = payloads
_SPEC.loader.exec_module(payloads)


def _entry_data(**overrides) -> dict:
    data = {
        "voice_server_base_url": "",
        "gateway_provider": "openclaw",
        "gateway_base_url": "",
        "gateway_token": "gateway-secret",
        "gateway_session_key": "entry-session",
        "gateway_agent_target": "openclaw/default",
        "gateway_message_channel": "telegram",
        "gateway_backend_model_override": "",
        "audio_understanding_backend": "gemini",
        "speech_synthesis_backend": "elevenlabs",
        "gemini_api_key": "gemini-secret",
        "elevenlabs_api_key": "elevenlabs-secret",
        "elevenlabs_voice_id": "voice",
        "default_output_device": "",
        "default_volume_profile": "normal",
        "room_name": "Room",
    }
    data.update(overrides)
    return data


def _full_payload() -> dict:
    payload = payloads._build_bootstrap_payload(_entry_data())
    payload["esphome"] = {"password": "password-secret", "noise_psk": ""}
    payload["tts"]["gemini"] = {"api_key": ""}
    return payload


class _Request:
    remote = None
    can_read_body = True

    def __init__(self, payload: dict) -> None:
        self._payload = payload

    async def json(self) -> dict:
        return self._payload


def _control_api(store: ConfigStore) -> ControlApi:
    state = StateMachine()

    async def on_bootstrap(cfg: RuntimeConfig) -> None:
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


def _response_json(response) -> dict:
    return json.loads(response.text)


def _get_path(config: dict, path: str):
    value = config
    for part in path.split("."):
        value = value[part]
    return value


# ---- GET /config ---------------------------------------------------------


@pytest.mark.asyncio
async def test_get_config_without_config_returns_no_config(tmp_path: Path):
    api = _control_api(ConfigStore(tmp_path / "runtime.json"))
    response = await api._config(SimpleNamespace())
    assert response.status == 404
    assert _response_json(response)["error"]["code"] == "NO_CONFIG"


@pytest.mark.asyncio
async def test_get_config_redacts_every_secret_and_reports_set_state(tmp_path: Path):
    store = ConfigStore(tmp_path / "runtime.json")
    payload = _full_payload()
    payload["audio_understanding"]["gemini"]["api_key"] = ""
    store.apply(payload)
    api = _control_api(store)

    response = await api._config(SimpleNamespace())
    assert response.status == 200
    data = _response_json(response)
    secret_paths = {
        "gateway.gateway_token": True,
        "audio_understanding.gemini.api_key": False,
        "tts.elevenlabs.api_key": True,
        "tts.gemini.api_key": False,
        "esphome.password": True,
        "esphome.noise_psk": False,
    }
    assert data["secrets_set"] == secret_paths
    for path in secret_paths:
        assert _get_path(data, path) is None
    assert "gateway-secret" not in response.text
    assert "password-secret" not in response.text
    assert data["gateway"]["session_key"] == "entry-session"


# ---- changed_paths and accepted-change logging --------------------------


def test_changed_paths_nested_added_removed_and_unchanged():
    old = {
        "nested": {"changed": 1, "same": True},
        "removed": {"leaf": "old"},
        "same": [1, 2],
    }
    new = {
        "nested": {"changed": 2, "same": True, "added": 3},
        "added": {"leaf": "new"},
        "same": [1, 2],
    }
    assert changed_paths(old, new) == [
        "added.leaf",
        "nested.added",
        "nested.changed",
        "removed.leaf",
    ]
    assert changed_paths(new, new) == []
    assert changed_paths(None, {"a": {"b": 1}}) == ["a.b"]
    assert changed_paths({"a": {}}, {}) == ["a"]


@pytest.mark.asyncio
async def test_control_api_logs_one_path_only_line_per_accepted_change(
    tmp_path: Path, caplog
):
    store = ConfigStore(tmp_path / "runtime.json")
    api = _control_api(store)
    with caplog.at_level(logging.INFO, logger="otto_voice.core.api"):
        response = await api._bootstrap(_Request(_full_payload()))
    assert response.status == 200
    messages = [
        record.message
        for record in caplog.records
        if record.name == "otto_voice.core.api"
    ]
    assert len(messages) == 1
    assert "config bootstrap from unknown: changed=[" in messages[0]
    assert "gateway.gateway_token" in messages[0]
    assert "gateway-secret" not in messages[0]

    caplog.clear()
    with caplog.at_level(logging.INFO, logger="otto_voice.core.api"):
        response = await api._reload(
            _Request({"gateway": {"timeout_ms": 23456}})
        )
    assert response.status == 200
    messages = [
        record.message
        for record in caplog.records
        if record.name == "otto_voice.core.api"
    ]
    assert len(messages) == 1
    assert "changed=['gateway.timeout_ms']" in messages[0]


@pytest.mark.asyncio
async def test_web_console_config_logs_changed_paths_only(tmp_path: Path, caplog):
    store = ConfigStore(tmp_path / "runtime.json")
    store.apply(_full_payload())
    state = StateMachine()

    async def on_reload(cfg: RuntimeConfig) -> None:
        state.set_configured(True, degraded=False)

    async def noop(*_args) -> None:
        return None

    server = WebAdminServer(
        host="",
        port=0,
        state=state,
        config_store=store,
        log_buffer=LogRingBuffer(),
        on_reload=on_reload,
        on_restart=noop,
        on_test_announcement=noop,
    )
    with caplog.at_level(logging.INFO, logger="otto_voice.webadmin.server"):
        response = await server._set_config(
            _Request({"path": "gateway.timeout_ms", "value": 34567})
        )
    assert response.status == 200
    messages = [
        record.message
        for record in caplog.records
        if record.name == "otto_voice.webadmin.server"
    ]
    assert len(messages) == 1
    assert "changed=['gateway.timeout_ms']" in messages[0]
    assert "gateway-secret" not in messages[0]


# ---- Startup payload and regression -------------------------------------


def test_build_startup_payload_unconfigured_uses_full_bootstrap():
    data = _entry_data()
    action, payload = payloads.build_startup_payload(data, False)
    assert action == "bootstrap"
    assert payload == payloads._build_bootstrap_payload(data)


def test_build_startup_payload_configured_sends_only_nonempty_credentials():
    action, payload = payloads.build_startup_payload(_entry_data(), True)
    assert action == "reload"
    assert payload == {
        "gateway": {"gateway_token": "gateway-secret"},
        "audio_understanding": {"gemini": {"api_key": "gemini-secret"}},
        "tts": {"elevenlabs": {"api_key": "elevenlabs-secret"}},
    }

    action, gemini_payload = payloads.build_startup_payload(
        _entry_data(speech_synthesis_backend="gemini"), True
    )
    assert action == "reload"
    assert gemini_payload["tts"]["gemini"] == {"api_key": "gemini-secret"}


def test_build_startup_payload_configured_without_credentials_skips_post():
    data = _entry_data(
        gateway_token="",
        gemini_api_key="",
        elevenlabs_api_key="",
        esphome_host="satellite.local",
        esphome_port=6054,
        esphome_satellite_id="sat",
        esphome_password="",
        esphome_noise_psk="",
    )
    assert payloads.build_startup_payload(data, True) == ("reload", {})


def test_bootstrap_esphome_section_is_optional():
    data = _entry_data(
        esphome_host="satellite.local",
        esphome_port=6054,
        esphome_password="pw",
        esphome_noise_psk="psk",
        esphome_satellite_id="sat",
    )
    payload = payloads._build_bootstrap_payload(data)
    assert payload["esphome"] == {
        "host": "satellite.local",
        "port": 6054,
        "udp_port": 0,
        "mdns_timeout_s": 3.0,
        "password": "pw",
        "noise_psk": "psk",
        "satellite_id": "sat",
    }
    assert "esphome" not in payloads._build_bootstrap_payload(
        _entry_data(esphome_host="", esphome_password="pw")
    )


def test_bootstrap_esphome_maps_connection_fields_and_omits_empty_secrets():
    payload = payloads._build_bootstrap_payload(
        _entry_data(
            esphome_host="voice-satellite.local",
            esphome_udp_port=6055,
            esphome_mdns_timeout_s=1.5,
            esphome_password="",
            esphome_noise_psk="",
        )
    )
    assert payload["esphome"] == {
        "host": "voice-satellite.local",
        "port": 6053,
        "udp_port": 6055,
        "mdns_timeout_s": 1.5,
        "satellite_id": "otto_ai_assistant",
    }
    assert "password" not in payload["esphome"]
    assert "noise_psk" not in payload["esphome"]


def test_startup_payload_merges_only_esphome_credentials():
    data = _entry_data(
        gateway_token="",
        gemini_api_key="",
        elevenlabs_api_key="",
        esphome_host="satellite.local",
        esphome_port=6054,
        esphome_satellite_id="sat",
        esphome_password="pw",
        esphome_noise_psk="psk",
    )
    assert payloads.build_startup_payload(data, True) == (
        "reload",
        {"esphome": {"password": "pw", "noise_psk": "psk"}},
    )


@pytest.mark.asyncio
async def test_startup_push_preserves_server_only_settings(tmp_path: Path):
    store = ConfigStore(tmp_path / "runtime.json")
    custom = deep_merge(
        _full_payload(),
        {
            "gateway": {
                "session_key": "server-session",
                "timeout_ms": 23456,
            },
            "audio_understanding": {
                "gemini": {
                    "model": "custom-au-model",
                    "timeout_ms": 34567,
                    "prompt": "Custom prompt",
                }
            },
            "home_routing": {
                "enabled": True,
                "model": "custom-home-model",
                "timeout_ms": 45678,
                "persona": "Custom persona",
            },
            "esphome": {
                "host": "satellite.local",
                "port": 6054,
                "satellite_id": "server-sat",
                "mdns_timeout_s": 4.0,
                "password": "old-password",
            },
        },
    )
    store.apply(custom)
    before = store.config.model_dump()
    api = _control_api(store)

    action, payload = payloads.build_startup_payload(
        _entry_data(
            esphome_host="other.local",
            esphome_port=6055,
            esphome_satellite_id="entry-sat",
            esphome_password="new-password",
        ),
        True,
    )
    assert action == "reload"
    response = await api._reload(_Request(payload))
    assert response.status == 200
    after = store.config.model_dump()

    assert after["gateway"]["session_key"] == "server-session"
    assert after["gateway"]["timeout_ms"] == 23456
    assert after["audio_understanding"]["gemini"]["model"] == "custom-au-model"
    assert after["audio_understanding"]["gemini"]["timeout_ms"] == 34567
    assert after["audio_understanding"]["gemini"]["prompt"] == "Custom prompt"
    assert after["home_routing"] == before["home_routing"]
    assert after["esphome"]["host"] == "satellite.local"
    assert after["esphome"]["port"] == 6054
    assert after["esphome"]["satellite_id"] == "server-sat"
    assert after["esphome"]["mdns_timeout_s"] == 4.0
    assert after["esphome"]["password"] == "new-password"


# ---- Options payload round trips ----------------------------------------


@pytest.mark.parametrize("step", list(payloads.SECTION_FIELDS))
def test_options_payload_and_form_defaults_round_trip(step: str):
    server_config = RuntimeConfig.model_validate(_full_payload()).model_dump()
    defaults = payloads.form_defaults(step, server_config)
    assert set(defaults) == set(payloads.SECTION_FIELDS[step])

    payload = payloads.options_payload(step, defaults)
    assert payloads.form_defaults(step, payload) == defaults
    for field, path in payloads.SECTION_FIELDS[step].items():
        assert _get_path(payload, path) == defaults[field]


def test_connection_payload_omits_empty_credentials_and_session_key():
    payload = payloads.connection_reload_payload(_entry_data())
    assert payload["gateway"]["base_url"] == ""
    assert payload["gateway"]["gateway_provider"] == "openclaw"
    assert payload["tts"]["elevenlabs"]["voice_id"] == "voice"
    assert payload["playback"]["default_profile"] == "normal"
    assert payload["room"] == {"id": "room", "name": "Room"}
    assert "gateway_token" not in payload["gateway"]
    assert "session_key" not in payload["gateway"]
    assert "api_key" not in payload["tts"]["elevenlabs"]
    assert "api_key" not in payload["audio_understanding"]
    assert payload["esphome"] == {
        "host": "",
        "port": 6053,
        "udp_port": 0,
        "mdns_timeout_s": 3.0,
        "satellite_id": "otto_ai_assistant",
    }


def test_connection_payload_includes_esphome_values_and_nonempty_secrets():
    payload = payloads.connection_reload_payload(
        _entry_data(
            esphome_host="satellite.local",
            esphome_port=6054,
            esphome_udp_port=6055,
            esphome_mdns_timeout_s=2.5,
            esphome_satellite_id="sat",
            esphome_password="pw",
            esphome_noise_psk="",
        )
    )
    assert payload["esphome"] == {
        "host": "satellite.local",
        "port": 6054,
        "udp_port": 6055,
        "mdns_timeout_s": 2.5,
        "satellite_id": "sat",
        "password": "pw",
    }


def test_esphome_form_defaults_come_from_live_server_config():
    server_config = RuntimeConfig.model_validate(_full_payload()).model_dump()
    server_config["esphome"].update(
        {
            "host": "satellite.local",
            "port": 6054,
            "udp_port": 6055,
            "mdns_timeout_s": 2.5,
            "satellite_id": "live-sat",
        }
    )
    assert payloads.esphome_form_defaults(server_config) == {
        "esphome_host": "satellite.local",
        "esphome_port": 6054,
        "esphome_udp_port": 6055,
        "esphome_mdns_timeout_s": 2.5,
        "esphome_satellite_id": "live-sat",
    }
    server_config["esphome"]["satellite_id"] = ""
    assert payloads.esphome_form_defaults(server_config)["esphome_satellite_id"] == ""
