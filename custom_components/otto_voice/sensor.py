"""Otto Voice sensors."""
from __future__ import annotations

from datetime import datetime

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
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
            ServerStatusSensor(coord),
            ActiveSessionStateSensor(coord),
            CurrentOutputDeviceSensor(coord),
            CurrentVolumeProfileSensor(coord),
            LastTranscriptSensor(coord),
            LastSpeakerSensor(coord),
            LastSceneSummarySensor(coord),
            LastWakeTimestampSensor(coord),
        ]
    )


class _S(OttoVoiceEntity, SensorEntity):
    pass


class ServerStatusSensor(_S):
    def __init__(self, coord) -> None:
        super().__init__(coord, key="server_status", name="Server Status")

    @property
    def native_value(self) -> str | None:
        snap = self.snapshot
        if not snap:
            return None
        if snap.get("degraded"):
            return f"{snap.get('state', 'unknown').lower()} (degraded)"
        return (snap.get("state") or "").lower() or None


class ActiveSessionStateSensor(_S):
    def __init__(self, coord) -> None:
        super().__init__(coord, key="session_state", name="Active Session State")

    @property
    def native_value(self) -> str | None:
        s = (self.snapshot.get("state") or "").lower()
        if s in ("idle", "unconfigured", "cooldown", "error"):
            return "idle"
        return "in_turn"


class CurrentOutputDeviceSensor(_S):
    def __init__(self, coord) -> None:
        super().__init__(coord, key="current_output_device", name="Current Output Device")

    @property
    def native_value(self) -> str | None:
        return self.snapshot.get("output_device")


class CurrentVolumeProfileSensor(_S):
    def __init__(self, coord) -> None:
        super().__init__(coord, key="current_volume_profile", name="Current Volume Profile")

    @property
    def native_value(self) -> str | None:
        return self.snapshot.get("volume_profile")


class LastTranscriptSensor(_S):
    def __init__(self, coord) -> None:
        super().__init__(coord, key="last_transcript", name="Last Transcript")

    @property
    def native_value(self) -> str | None:
        return self.snapshot.get("last_transcript")


class LastSpeakerSensor(_S):
    def __init__(self, coord) -> None:
        super().__init__(coord, key="last_speaker", name="Last Speaker")

    @property
    def native_value(self) -> str | None:
        return self.snapshot.get("last_speaker")


class LastSceneSummarySensor(_S):
    def __init__(self, coord) -> None:
        super().__init__(coord, key="last_scene_summary", name="Last Scene Summary")

    @property
    def native_value(self) -> str | None:
        return self.snapshot.get("last_scene_summary")


class LastWakeTimestampSensor(_S):
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(self, coord) -> None:
        super().__init__(coord, key="last_wake_timestamp", name="Last Wake Timestamp")

    @property
    def native_value(self) -> datetime | None:
        ts = self.snapshot.get("last_wake_timestamp")
        if not ts:
            return None
        try:
            return datetime.fromisoformat(ts)
        except ValueError:
            return None
