"""Otto Voice selects: AU backend, TTS backend, output device, volume profile."""
from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import AU_BACKENDS, DOMAIN, TTS_BACKENDS, VOLUME_PROFILES
from .entity import OttoVoiceEntity


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coord = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        [
            AuBackendSelect(coord),
            TtsBackendSelect(coord),
            OutputDeviceSelect(coord),
            VolumeProfileSelect(coord),
        ]
    )


class _BaseSelect(OttoVoiceEntity, SelectEntity):
    pass


class AuBackendSelect(_BaseSelect):
    _attr_options = AU_BACKENDS

    def __init__(self, coord) -> None:
        super().__init__(coord, key="au_backend", name="Audio Understanding Backend")

    @property
    def current_option(self) -> str | None:
        return (self.snapshot.get("selected_backends") or {}).get("audio_understanding")

    async def async_select_option(self, option: str) -> None:
        await self.coordinator.client.reload(
            {"audio_understanding": {"backend": option}}
        )
        await self.coordinator.async_request_refresh()


class TtsBackendSelect(_BaseSelect):
    _attr_options = TTS_BACKENDS

    def __init__(self, coord) -> None:
        super().__init__(coord, key="tts_backend", name="Speech Synthesis Backend")

    @property
    def current_option(self) -> str | None:
        return (self.snapshot.get("selected_backends") or {}).get("tts")

    async def async_select_option(self, option: str) -> None:
        await self.coordinator.client.reload({"tts": {"backend": option}})
        await self.coordinator.async_request_refresh()


class OutputDeviceSelect(_BaseSelect):
    def __init__(self, coord) -> None:
        super().__init__(coord, key="output_device", name="Output Device")

    @property
    def options(self) -> list[str]:
        opts = list(self.snapshot.get("discovered_devices") or [])
        cur = self.snapshot.get("output_device")
        if cur and cur not in opts:
            opts.append(cur)
        return opts or [""]

    @property
    def current_option(self) -> str | None:
        return self.snapshot.get("output_device")

    async def async_select_option(self, option: str) -> None:
        await self.coordinator.client.control("output_device", {"device": option})
        await self.coordinator.async_request_refresh()


class VolumeProfileSelect(_BaseSelect):
    _attr_options = VOLUME_PROFILES

    def __init__(self, coord) -> None:
        super().__init__(coord, key="volume_profile", name="Volume Profile")

    @property
    def current_option(self) -> str | None:
        return self.snapshot.get("volume_profile")

    async def async_select_option(self, option: str) -> None:
        await self.coordinator.client.control("profile", {"profile": option})
        await self.coordinator.async_request_refresh()
