"""Otto Voice text inputs: test message draft.

The text entity holds a draft message; the companion *Send Test
Message* button (see `button.py`) submits it through
`POST /control/test_turn`, exercising gateway → agent → TTS → cast.
"""
from __future__ import annotations

from homeassistant.components.text import TextEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .entity import OttoVoiceEntity


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coord = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([TestMessageText(coord)])


class TestMessageText(OttoVoiceEntity, TextEntity):
    _attr_icon = "mdi:message-text"
    _attr_native_max = 255

    def __init__(self, coord) -> None:
        super().__init__(coord, key="test_message", name="Test Message")
        self._attr_native_value = ""

    async def async_set_value(self, value: str) -> None:
        self.coordinator.test_message_draft = value
        self._attr_native_value = value
        self.async_write_ha_state()
