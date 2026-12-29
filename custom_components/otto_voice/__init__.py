"""Otto Voice integration."""
from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api_client import OttoVoiceApiError, OttoVoiceClient
from .const import (
    CONF_BASE_URL,
    CONFIG_ENTRY_VERSION,
    DOMAIN,
    OBSOLETE_GATEWAY_ENTRY_KEYS,
)
from .coordinator import OttoVoiceCoordinator
from .payloads import _build_bootstrap_payload as _build_bootstrap_payload
from .payloads import (
    build_startup_payload,
    payload_leaf_paths,
)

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


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate version-1 entries by removing obsolete gateway fields."""
    if getattr(entry, "version", 1) >= CONFIG_ENTRY_VERSION:
        return True
    data = {
        key: value
        for key, value in entry.data.items()
        if key not in OBSOLETE_GATEWAY_ENTRY_KEYS
    }
    options = {
        key: value
        for key, value in entry.options.items()
        if key not in OBSOLETE_GATEWAY_ENTRY_KEYS
    }
    hass.config_entries.async_update_entry(
        entry,
        data=data,
        options=options,
        version=CONFIG_ENTRY_VERSION,
    )
    return True


async def _async_push_startup_config(client: OttoVoiceClient, data: dict) -> None:
    """Bootstrap a new server or merge only HA-owned credentials."""
    try:
        state = await client.get_state()
        server_configured = bool(state.get("configured", False))
        if server_configured:
            try:
                await client.get_config()
            except OttoVoiceApiError as err:
                if err.status != 404:
                    raise
                server_configured = False
    except Exception as err:
        # An unknown state must never trigger a replacing bootstrap: the
        # server may already hold the only copy of newer settings.
        _LOGGER.warning("Otto Voice startup config check failed; push skipped: %s", err)
        return

    action, payload = build_startup_payload(data, server_configured)
    if action == "reload" and not payload:
        _LOGGER.info("Otto Voice startup reload skipped; no credentials to push")
        return

    try:
        if action == "bootstrap":
            await client.bootstrap(payload)
        else:
            await client.reload(payload)
    except Exception:
        # Validation errors can contain submitted values; do not copy them
        # into the HA log. The server logs accepted dotted paths instead.
        _LOGGER.warning("Otto Voice startup %s push failed", action)
        return
    _LOGGER.info(
        "Otto Voice startup %s pushed paths=%s",
        action,
        payload_leaf_paths(payload),
    )


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    session = async_get_clientsession(hass)
    client = OttoVoiceClient(entry.data[CONF_BASE_URL], session)
    await _async_push_startup_config(client, dict(entry.data))

    coord = OttoVoiceCoordinator(hass, client)
    await coord.async_config_entry_first_refresh()
    await coord.start_event_stream()

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coord
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    coord: OttoVoiceCoordinator | None = hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
    if coord:
        await coord.stop_event_stream()
    return unloaded
