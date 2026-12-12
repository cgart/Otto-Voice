"""Otto Voice integration."""
from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api_client import OttoVoiceClient
from .const import (
    CONF_AU_BACKEND,
    CONF_BASE_URL,
    CONF_DEFAULT_OUTPUT_DEVICE,
    CONF_DEFAULT_VOLUME_PROFILE,
    CONF_ELEVENLABS_KEY,
    CONF_ELEVENLABS_VOICE,
    CONF_GATEWAY_AGENT_TARGET,
    CONF_GATEWAY_BASE_URL,
    CONF_GATEWAY_MESSAGE_CHANNEL,
    CONF_GATEWAY_MODEL_OVERRIDE,
    CONF_GATEWAY_PROVIDER,
    CONF_GATEWAY_SESSION,
    CONF_GATEWAY_TOKEN,
    CONF_GEMINI_KEY,
    CONF_ROOM_NAME,
    CONF_TTS_BACKEND,
    DOMAIN,
    OPT_POST_VOICE_TO_CHAT,
)
from .coordinator import OttoVoiceCoordinator

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [
    Platform.SWITCH,
    Platform.SELECT,
    Platform.NUMBER,
    Platform.BUTTON,
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.TEXT,
]


def _build_bootstrap_payload(data: dict, options: dict | None = None) -> dict:
    """Translate HA config-entry data (and entity-set options) into the
    server bootstrap shape."""
    options = options or {}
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

    gateway: dict = {
        "gateway_provider": data.get(CONF_GATEWAY_PROVIDER, "openclaw"),
        "base_url": data[CONF_GATEWAY_BASE_URL],
        "gateway_token": data[CONF_GATEWAY_TOKEN],
        "session_key": data[CONF_GATEWAY_SESSION],
        "agent_target": data.get(CONF_GATEWAY_AGENT_TARGET, "openclaw/default"),
        "message_channel": data.get(CONF_GATEWAY_MESSAGE_CHANNEL, "telegram"),
        "backend_model_override": data.get(CONF_GATEWAY_MODEL_OVERRIDE) or None,
    }
    # Set by switch.otto_voice_post_voice_to_chat; only sent once the
    # switch has been used, so a console choice is not overridden before.
    if OPT_POST_VOICE_TO_CHAT in options:
        gateway["hermes_post_voice"] = bool(options[OPT_POST_VOICE_TO_CHAT])

    return {
        "gateway": gateway,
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


async def _async_entry_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reconfigure (options flow) saved: reload so the new settings are
    pushed to the server immediately. A change of only the entity-set
    options (the post-to-chat switch, which already applied itself) does
    not reload the entry."""
    pushed = hass.data.get(DOMAIN, {}).get(f"{entry.entry_id}_data")
    if pushed is not None and pushed == dict(entry.data):
        return
    await hass.config_entries.async_reload(entry.entry_id)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    session = async_get_clientsession(hass)
    client = OttoVoiceClient(entry.data[CONF_BASE_URL], session)

    if not await client.healthz():
        _LOGGER.warning("Otto Voice server not reachable at %s", client.base_url)

    payload = _build_bootstrap_payload(dict(entry.data), dict(entry.options))
    try:
        # Merged onto the server's current config (POST /reload, which
        # falls back to a full apply on a fresh server), so settings that
        # only the Control Web Console manages — e.g. the Hermes webhook
        # url/secret for voice posting — survive an HA restart.
        await client.reload(payload)
    except Exception as e:
        _LOGGER.warning("bootstrap push failed: %s", e)

    coord = OttoVoiceCoordinator(hass, client)
    await coord.async_config_entry_first_refresh()
    await coord.start_event_stream()

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coord
    hass.data[DOMAIN][f"{entry.entry_id}_data"] = dict(entry.data)
    entry.async_on_unload(entry.add_update_listener(_async_entry_updated))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    hass.data.get(DOMAIN, {}).pop(f"{entry.entry_id}_data", None)
    coord: OttoVoiceCoordinator | None = hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
    if coord:
        await coord.stop_event_stream()
    return unloaded
