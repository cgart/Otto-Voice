"""Pure config-payload helpers for the Otto Voice integration.

This module intentionally has no Home Assistant imports so the wire-format
behaviour can be tested with plain Python.
"""
from __future__ import annotations

from typing import Any

CONF_AU_BACKEND = "audio_understanding_backend"
CONF_DEFAULT_OUTPUT_DEVICE = "default_output_device"
CONF_DEFAULT_VOLUME_PROFILE = "default_volume_profile"
CONF_ELEVENLABS_KEY = "elevenlabs_api_key"
CONF_ELEVENLABS_VOICE = "elevenlabs_voice_id"
CONF_ESPHOME_HOST = "esphome_host"
CONF_ESPHOME_PORT = "esphome_port"
CONF_ESPHOME_UDP_PORT = "esphome_udp_port"
CONF_ESPHOME_MDNS_TIMEOUT_S = "esphome_mdns_timeout_s"
CONF_ESPHOME_PASSWORD = "esphome_password"
CONF_ESPHOME_NOISE_PSK = "esphome_noise_psk"
CONF_ESPHOME_SATELLITE_ID = "esphome_satellite_id"
CONF_GEMINI_KEY = "gemini_api_key"
CONF_GATEWAY_AGENT_TARGET = "gateway_agent_target"
CONF_GATEWAY_BASE_URL = "gateway_base_url"
CONF_GATEWAY_MESSAGE_CHANNEL = "gateway_message_channel"
CONF_GATEWAY_MODEL_OVERRIDE = "gateway_backend_model_override"
CONF_GATEWAY_PROVIDER = "gateway_provider"
CONF_GATEWAY_SESSION = "gateway_session_key"
CONF_GATEWAY_TOKEN = "gateway_token"
CONF_ROOM_NAME = "room_name"
CONF_TTS_BACKEND = "speech_synthesis_backend"

# Flat form field name -> dotted RuntimeConfig path. Flat names keep HA
# translation lookups unambiguous; the explicit mapping preserves the exact
# server wire format.
SECTION_FIELDS: dict[str, dict[str, str]] = {
    "conversation": {
        "session_key": "gateway.session_key",
        "timeout_ms": "gateway.timeout_ms",
        "hermes_context_messages": "gateway.hermes_context_messages",
        "enabled": "conversation.enabled",
        "max_consecutive_turns": "conversation.max_consecutive_turns",
    },
    "audio_understanding": {
        "model": "audio_understanding.gemini.model",
        "timeout_ms": "audio_understanding.gemini.timeout_ms",
        "prompt": "audio_understanding.gemini.prompt",
    },
    "home_routing": {
        "enabled": "home_routing.enabled",
        "base_url": "home_routing.base_url",
        "model": "home_routing.model",
        "timeout_ms": "home_routing.timeout_ms",
        "session_prefix": "home_routing.session_prefix",
        "session_idle_s": "home_routing.session_idle_s",
        "history_turns": "home_routing.history_turns",
        "followup_window_s": "home_routing.followup_window_s",
        "persona": "home_routing.persona",
        "pass_token": "home_routing.pass_token",
    },
    "playback": {
        "min_clip_ms": "playback.min_clip_ms",
        "cooldown_seconds": "playback.cooldown_seconds",
        "silent": "playback.profile_volumes.silent",
        "quiet": "playback.profile_volumes.quiet",
        "normal": "playback.profile_volumes.normal",
        "loud": "playback.profile_volumes.loud",
        "enabled": "playback.auto_volume.enabled",
    },
    "wakeword": {
        "confidence_threshold": "wakeword.confidence_threshold",
        "cooldown_seconds": "wakeword.cooldown_seconds",
    },
}


def _build_bootstrap_payload(data: dict) -> dict:
    """Translate HA config-entry data into the server bootstrap shape."""
    au_backend = data[CONF_AU_BACKEND]
    tts_backend = data[CONF_TTS_BACKEND]

    au_section = {"backend": au_backend}
    if au_backend == "gemini":
        au_section["gemini"] = {"api_key": data.get(CONF_GEMINI_KEY, "")}

    tts_section = {"backend": tts_backend}
    if tts_backend == "elevenlabs":
        tts_section["elevenlabs"] = {
            "api_key": data.get(CONF_ELEVENLABS_KEY, ""),
            "voice_id": data.get(CONF_ELEVENLABS_VOICE, ""),
        }
    elif tts_backend == "gemini":
        tts_section["gemini"] = {"api_key": data.get(CONF_GEMINI_KEY, "")}

    payload = {
        "gateway": {
            "gateway_provider": data.get(CONF_GATEWAY_PROVIDER, "openclaw"),
            "base_url": data[CONF_GATEWAY_BASE_URL],
            "gateway_token": data[CONF_GATEWAY_TOKEN],
            "session_key": data[CONF_GATEWAY_SESSION],
            "agent_target": data.get(CONF_GATEWAY_AGENT_TARGET, "openclaw/default"),
            "message_channel": data.get(CONF_GATEWAY_MESSAGE_CHANNEL, "telegram"),
            "backend_model_override": data.get(CONF_GATEWAY_MODEL_OVERRIDE) or None,
        },
        "audio_understanding": au_section,
        "tts": tts_section,
        "playback": {
            "default_device": data.get(CONF_DEFAULT_OUTPUT_DEVICE, ""),
            "default_profile": data.get(CONF_DEFAULT_VOLUME_PROFILE, "normal"),
        },
        "room": {
            "id": (data.get(CONF_ROOM_NAME) or "default").lower().replace(" ", "_"),
            "name": data.get(CONF_ROOM_NAME, "Default Room"),
        },
    }
    esphome_host = (data.get(CONF_ESPHOME_HOST) or "").strip()
    if esphome_host:
        esphome: dict[str, Any] = {
            "host": esphome_host,
            "port": data.get(CONF_ESPHOME_PORT, 6053),
            "udp_port": data.get(CONF_ESPHOME_UDP_PORT, 0),
            "mdns_timeout_s": data.get(CONF_ESPHOME_MDNS_TIMEOUT_S, 3.0),
            "satellite_id": data.get(
                CONF_ESPHOME_SATELLITE_ID, "otto_ai_assistant"
            ),
        }
        # Empty secrets are sentinels for the server's current/environment
        # value, not instructions to erase that value.
        if data.get(CONF_ESPHOME_PASSWORD):
            esphome["password"] = data[CONF_ESPHOME_PASSWORD]
        if data.get(CONF_ESPHOME_NOISE_PSK):
            esphome["noise_psk"] = data[CONF_ESPHOME_NOISE_PSK]
        payload["esphome"] = esphome
    return payload


def build_startup_payload(data: dict, server_configured: bool) -> tuple[str, dict]:
    """Build the safe startup request for an unconfigured or live server.

    A configured server is only sent non-empty HA-owned credentials. In
    particular, session keys and all non-credential settings remain under
    the server's control instead of being reset from stale entry data.
    """
    if not server_configured:
        return "bootstrap", _build_bootstrap_payload(data)

    payload: dict[str, Any] = {}
    gateway_token = data.get(CONF_GATEWAY_TOKEN)
    if gateway_token:
        payload["gateway"] = {"gateway_token": gateway_token}

    gemini_key = data.get(CONF_GEMINI_KEY)
    if gemini_key:
        payload["audio_understanding"] = {
            "gemini": {"api_key": gemini_key}
        }

    tts: dict[str, Any] = {}
    elevenlabs_key = data.get(CONF_ELEVENLABS_KEY)
    if elevenlabs_key:
        tts["elevenlabs"] = {"api_key": elevenlabs_key}
    if data.get(CONF_TTS_BACKEND) == "gemini" and gemini_key:
        tts["gemini"] = {"api_key": gemini_key}
    if tts:
        payload["tts"] = tts

    esphome: dict[str, Any] = {}
    if data.get(CONF_ESPHOME_PASSWORD):
        esphome["password"] = data[CONF_ESPHOME_PASSWORD]
    if data.get(CONF_ESPHOME_NOISE_PSK):
        esphome["noise_psk"] = data[CONF_ESPHOME_NOISE_PSK]
    if esphome:
        payload["esphome"] = esphome

    return "reload", payload


def connection_reload_payload(data: dict) -> dict:
    """Build a connection save, omitting empty slots to keep secrets."""
    room_name = data.get(CONF_ROOM_NAME, "Default Room")
    tts: dict[str, Any] = {"backend": data.get(CONF_TTS_BACKEND, "elevenlabs")}
    if CONF_ELEVENLABS_VOICE in data:
        tts["elevenlabs"] = {"voice_id": data.get(CONF_ELEVENLABS_VOICE, "")}

    payload = {
        "gateway": {
            "gateway_provider": data.get(CONF_GATEWAY_PROVIDER, "openclaw"),
            "base_url": data.get(CONF_GATEWAY_BASE_URL, ""),
            "agent_target": data.get(CONF_GATEWAY_AGENT_TARGET, "openclaw/default"),
            "message_channel": data.get(CONF_GATEWAY_MESSAGE_CHANNEL, "telegram"),
            "backend_model_override": data.get(CONF_GATEWAY_MODEL_OVERRIDE) or None,
        },
        "audio_understanding": {
            "backend": data.get(CONF_AU_BACKEND, "gemini")
        },
        "tts": tts,
        "playback": {
            "default_device": data.get(CONF_DEFAULT_OUTPUT_DEVICE, ""),
            "default_profile": data.get(CONF_DEFAULT_VOLUME_PROFILE, "normal"),
        },
        "room": {
            "id": (room_name or "default").lower().replace(" ", "_"),
            "name": room_name,
        },
    }
    esphome: dict[str, Any] = {
        "host": (data.get(CONF_ESPHOME_HOST) or "").strip(),
        "port": data.get(CONF_ESPHOME_PORT, 6053),
        "udp_port": data.get(CONF_ESPHOME_UDP_PORT, 0),
        "mdns_timeout_s": data.get(CONF_ESPHOME_MDNS_TIMEOUT_S, 3.0),
        "satellite_id": data.get(
            CONF_ESPHOME_SATELLITE_ID, "otto_ai_assistant"
        ),
    }
    if data.get(CONF_ESPHOME_PASSWORD):
        esphome["password"] = data[CONF_ESPHOME_PASSWORD]
    if data.get(CONF_ESPHOME_NOISE_PSK):
        esphome["noise_psk"] = data[CONF_ESPHOME_NOISE_PSK]
    payload["esphome"] = esphome
    return payload


def _get_path(config: dict, path: str) -> Any:
    value: Any = config
    for part in path.split("."):
        if not isinstance(value, dict) or part not in value:
            return None
        value = value[part]
    return value


def _set_path(payload: dict, path: str, value: Any) -> None:
    parts = path.split(".")
    cursor = payload
    for part in parts[:-1]:
        cursor = cursor.setdefault(part, {})
    cursor[parts[-1]] = value


def options_payload(step: str, user_input: dict) -> dict:
    """Map one options form's flat fields to a partial reload payload."""
    if step not in SECTION_FIELDS:
        raise ValueError(f"unknown options step: {step}")
    payload: dict[str, Any] = {}
    for field, path in SECTION_FIELDS[step].items():
        if field in user_input:
            _set_path(payload, path, user_input[field])
    return payload


def form_defaults(step: str, server_config: dict) -> dict:
    """Read one options form's defaults from the live server config."""
    if step not in SECTION_FIELDS:
        raise ValueError(f"unknown options step: {step}")
    defaults: dict[str, Any] = {}
    for field, path in SECTION_FIELDS[step].items():
        value = _get_path(server_config, path)
        if value is not None or _path_exists(server_config, path):
            defaults[field] = "" if value is None else value
    return defaults


def esphome_form_defaults(server_config: dict) -> dict:
    """Read non-secret satellite defaults from the live server config."""
    host = _get_path(server_config, "esphome.host")
    port = _get_path(server_config, "esphome.port")
    udp_port = _get_path(server_config, "esphome.udp_port")
    mdns_timeout_s = _get_path(server_config, "esphome.mdns_timeout_s")
    satellite_id = _get_path(server_config, "esphome.satellite_id")
    return {
        CONF_ESPHOME_HOST: "" if host is None else host,
        CONF_ESPHOME_PORT: 6053 if port is None else port,
        CONF_ESPHOME_UDP_PORT: 0 if udp_port is None else udp_port,
        CONF_ESPHOME_MDNS_TIMEOUT_S: (
            3.0 if mdns_timeout_s is None else mdns_timeout_s
        ),
        CONF_ESPHOME_SATELLITE_ID: (
            "otto_ai_assistant" if satellite_id is None else satellite_id
        ),
    }


def _path_exists(config: dict, path: str) -> bool:
    value: Any = config
    for part in path.split("."):
        if not isinstance(value, dict) or part not in value:
            return False
        value = value[part]
    return True


def payload_leaf_paths(payload: dict) -> list[str]:
    """Return dotted leaf paths for logging without logging any values."""
    paths: list[str] = []

    def walk(value: Any, prefix: str = "") -> None:
        if isinstance(value, dict) and value:
            for key in sorted(value):
                path = f"{prefix}.{key}" if prefix else key
                walk(value[key], path)
        elif prefix:
            paths.append(prefix)

    walk(payload)
    return paths
