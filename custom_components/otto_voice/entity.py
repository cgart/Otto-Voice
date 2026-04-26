"""Common base for Otto Voice entities."""
from __future__ import annotations

from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import OttoVoiceCoordinator


class OttoVoiceEntity(CoordinatorEntity[OttoVoiceCoordinator]):
    _attr_has_entity_name = True

    def __init__(self, coordinator: OttoVoiceCoordinator, key: str, name: str) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{DOMAIN}_{coordinator.client.base_url}_{key}"
        self._attr_name = name
        self._attr_device_info = {
            "identifiers": {(DOMAIN, coordinator.client.base_url)},
            "name": "Otto Voice",
            "manufacturer": "Otto Voice",
        }

    @property
    def snapshot(self) -> dict:
        return self.coordinator.data or {}
