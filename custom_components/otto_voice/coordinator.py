"""Data update coordinator for Otto Voice.

Holds the long-lived event websocket and the latest server snapshot.
HA entities consume this snapshot.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api_client import OttoVoiceClient

_LOGGER = logging.getLogger(__name__)


class OttoVoiceCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    def __init__(self, hass: HomeAssistant, client: OttoVoiceClient) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name="otto_voice",
            update_interval=timedelta(seconds=30),
        )
        self.client = client
        self._ws_task: asyncio.Task | None = None
        # Draft shared between text.test_message and the send button.
        self.test_message_draft: str = ""

    async def _async_update_data(self) -> dict[str, Any]:
        try:
            return await self.client.get_state()
        except Exception as e:
            raise UpdateFailed(str(e)) from e

    async def start_event_stream(self) -> None:
        if self._ws_task and not self._ws_task.done():
            return
        self._ws_task = self.hass.async_create_background_task(
            self._consume_events(), name="otto_voice_events"
        )

    async def _consume_events(self) -> None:
        try:
            async for event in self.client.events():
                if event.get("type") == "state":
                    self.async_set_updated_data(event["payload"])
        except asyncio.CancelledError:
            pass
        except Exception as e:
            _LOGGER.warning("event stream stopped: %s", e)

    async def stop_event_stream(self) -> None:
        if self._ws_task:
            self._ws_task.cancel()
            self._ws_task = None
