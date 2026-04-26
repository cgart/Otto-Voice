"""Otto Voice buttons: reload, restart, test announcement."""
from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .entity import OttoVoiceEntity


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coord = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        [
            ReloadButton(coord),
            RestartButton(coord),
            TestAnnouncementButton(coord),
        ]
    )


class _BaseButton(OttoVoiceEntity, ButtonEntity):
    pass


class ReloadButton(_BaseButton):
    _attr_icon = "mdi:reload"

    def __init__(self, coord) -> None:
        super().__init__(coord, key="reload", name="Reload Configuration")

    async def async_press(self) -> None:
        await self.coordinator.client.reload({})


class RestartButton(_BaseButton):
    _attr_icon = "mdi:restart"

    def __init__(self, coord) -> None:
        super().__init__(coord, key="restart", name="Restart Voice Server")

    async def async_press(self) -> None:
        await self.coordinator.client.restart()


class TestAnnouncementButton(_BaseButton):
    _attr_icon = "mdi:bullhorn"

    def __init__(self, coord) -> None:
        super().__init__(coord, key="test_announcement", name="Test Announcement")

    async def async_press(self) -> None:
        await self.coordinator.client.test_announcement("Otto announcement test.")
