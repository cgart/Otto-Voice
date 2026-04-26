"""Otto Voice mute switch."""
from __future__ import annotations

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .entity import OttoVoiceEntity


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coord = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([OttoVoiceMuteSwitch(coord)])


class OttoVoiceMuteSwitch(OttoVoiceEntity, SwitchEntity):
    _attr_icon = "mdi:microphone-off"

    def __init__(self, coord) -> None:
        super().__init__(coord, key="mute", name="Mute")

    @property
    def is_on(self) -> bool:
        return bool(self.snapshot.get("muted", False))

    async def async_turn_on(self, **kwargs) -> None:
        await self.coordinator.client.control("mute", {"muted": True})
        await self.coordinator.async_request_refresh()

    async def async_turn_off(self, **kwargs) -> None:
        await self.coordinator.client.control("mute", {"muted": False})
        await self.coordinator.async_request_refresh()
