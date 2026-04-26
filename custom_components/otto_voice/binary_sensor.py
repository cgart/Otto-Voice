"""Otto Voice binary sensors: connected, listening, speaking."""
from __future__ import annotations

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .entity import OttoVoiceEntity


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coord = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        [ConnectedBinarySensor(coord), ListeningBinarySensor(coord), SpeakingBinarySensor(coord)]
    )


class _BS(OttoVoiceEntity, BinarySensorEntity):
    pass


class ConnectedBinarySensor(_BS):
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY

    def __init__(self, coord) -> None:
        super().__init__(coord, key="connected", name="Connected")

    @property
    def is_on(self) -> bool:
        return bool(self.coordinator.last_update_success and self.snapshot.get("satellite_connected"))


class ListeningBinarySensor(_BS):
    def __init__(self, coord) -> None:
        super().__init__(coord, key="listening", name="Listening")

    @property
    def is_on(self) -> bool:
        s = (self.snapshot.get("state") or "").upper()
        return (
            self.snapshot.get("satellite_connected", False)
            and s in {"IDLE", "WAKE_HIT", "CAPTURING"}
            and not self.snapshot.get("muted", False)
        )


class SpeakingBinarySensor(_BS):
    def __init__(self, coord) -> None:
        super().__init__(coord, key="speaking", name="Speaking")

    @property
    def is_on(self) -> bool:
        return (self.snapshot.get("state") or "").upper() == "RESPONDING"
