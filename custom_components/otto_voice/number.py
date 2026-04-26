"""Otto Voice volume number."""
from __future__ import annotations

from homeassistant.components.number import NumberEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .entity import OttoVoiceEntity


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coord = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([OttoVoiceVolume(coord)])


class OttoVoiceVolume(OttoVoiceEntity, NumberEntity):
    _attr_native_min_value = 0
    _attr_native_max_value = 100
    _attr_native_step = 1
    _attr_icon = "mdi:volume-high"

    def __init__(self, coord) -> None:
        super().__init__(coord, key="volume", name="Volume")

    @property
    def native_value(self) -> float | None:
        return self.snapshot.get("volume")

    async def async_set_native_value(self, value: float) -> None:
        await self.coordinator.client.control("volume", {"volume": int(value)})
        await self.coordinator.async_request_refresh()
