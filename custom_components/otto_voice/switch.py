"""Otto Voice switches: mute, and posting voice exchanges to the chat."""
from __future__ import annotations

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, OPT_POST_VOICE_TO_CHAT
from .entity import OttoVoiceEntity


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coord = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([OttoVoiceMuteSwitch(coord), OttoVoicePostToChatSwitch(coord, entry)])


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


class OttoVoicePostToChatSwitch(OttoVoiceEntity, SwitchEntity):
    """Post each voice exchange (request + Otto's answer) into the chat
    (server setting `gateway.hermes_post_voice`, ORCH-R6E).

    The state shown is the server's (`/state.post_voice_to_chat`), so a
    change made in the Control Web Console shows up here too. A toggle is
    applied at once via a partial `POST /reload` and kept in the entry
    options, so HA re-sends it on its next config push.
    """

    _attr_icon = "mdi:message-text-outline"

    def __init__(self, coord, entry: ConfigEntry) -> None:
        super().__init__(coord, key="post_voice_to_chat", name="Post voice to chat")
        self._entry = entry

    @property
    def is_on(self) -> bool:
        return bool(self.snapshot.get("post_voice_to_chat", False))

    async def _set(self, on: bool) -> None:
        await self.coordinator.client.reload({"gateway": {"hermes_post_voice": on}})
        self.hass.config_entries.async_update_entry(
            self._entry, options={**self._entry.options, OPT_POST_VOICE_TO_CHAT: on}
        )
        await self.coordinator.async_request_refresh()

    async def async_turn_on(self, **kwargs) -> None:
        await self._set(True)

    async def async_turn_off(self, **kwargs) -> None:
        await self._set(False)
