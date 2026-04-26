"""Otto Voice config flow."""
from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .api_client import OttoVoiceClient
from .const import (
    AU_BACKENDS,
    CONF_AU_BACKEND,
    CONF_BASE_URL,
    CONF_DEFAULT_OUTPUT_DEVICE,
    CONF_DEFAULT_VOLUME_PROFILE,
    CONF_ELEVENLABS_KEY,
    CONF_ELEVENLABS_VOICE,
    CONF_GEMINI_KEY,
    CONF_OPENCLAW_AGENT_TARGET,
    CONF_OPENCLAW_BASE_URL,
    CONF_OPENCLAW_MESSAGE_CHANNEL,
    CONF_OPENCLAW_MODEL_OVERRIDE,
    CONF_OPENCLAW_SESSION,
    CONF_OPENCLAW_TOKEN,
    CONF_ROOM_NAME,
    CONF_TTS_BACKEND,
    DOMAIN,
    TTS_BACKENDS,
    VOLUME_PROFILES,
)


def _password() -> TextSelector:
    return TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))


SERVER_SCHEMA = vol.Schema({vol.Required(CONF_BASE_URL): str})


def _settings_schema(devices: list[str] | None = None) -> vol.Schema:
    devices_options = devices or []
    return vol.Schema(
        {
            vol.Required(CONF_OPENCLAW_BASE_URL): str,
            vol.Required(CONF_OPENCLAW_TOKEN): _password(),
            vol.Required(CONF_OPENCLAW_SESSION): _password(),
            vol.Required(CONF_OPENCLAW_AGENT_TARGET, default="openclaw/default"): str,
            vol.Required(CONF_OPENCLAW_MESSAGE_CHANNEL, default="telegram"): str,
            vol.Optional(CONF_OPENCLAW_MODEL_OVERRIDE, default=""): str,
            vol.Required(CONF_AU_BACKEND, default="gemini"): SelectSelector(
                SelectSelectorConfig(options=AU_BACKENDS, mode=SelectSelectorMode.DROPDOWN)
            ),
            vol.Required(CONF_TTS_BACKEND, default="elevenlabs"): SelectSelector(
                SelectSelectorConfig(options=TTS_BACKENDS, mode=SelectSelectorMode.DROPDOWN)
            ),
            vol.Optional(CONF_GEMINI_KEY, default=""): _password(),
            vol.Optional(CONF_ELEVENLABS_KEY, default=""): _password(),
            vol.Optional(CONF_ELEVENLABS_VOICE, default=""): str,
            vol.Optional(CONF_DEFAULT_OUTPUT_DEVICE, default=""): SelectSelector(
                SelectSelectorConfig(
                    options=devices_options or [""],
                    mode=SelectSelectorMode.DROPDOWN,
                    custom_value=True,
                )
            ),
            vol.Required(CONF_DEFAULT_VOLUME_PROFILE, default="normal"): SelectSelector(
                SelectSelectorConfig(options=VOLUME_PROFILES, mode=SelectSelectorMode.DROPDOWN)
            ),
            vol.Optional(CONF_ROOM_NAME, default="Living Room"): str,
        }
    )


class OttoVoiceConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self) -> None:
        self._server_url: str | None = None
        self._discovered_devices: list[str] = []

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            session = async_get_clientsession(self.hass)
            client = OttoVoiceClient(user_input[CONF_BASE_URL], session)
            if not await client.healthz():
                errors["base"] = "cannot_connect"
            else:
                self._server_url = user_input[CONF_BASE_URL]
                try:
                    snap = await client.get_state()
                    self._discovered_devices = snap.get("discovered_devices", []) or []
                except Exception:
                    self._discovered_devices = []
                return await self.async_step_settings()
        return self.async_show_form(
            step_id="user", data_schema=SERVER_SCHEMA, errors=errors
        )

    async def async_step_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        if user_input is not None:
            data = {CONF_BASE_URL: self._server_url, **user_input}
            return self.async_create_entry(title="Otto Voice", data=data)
        return self.async_show_form(
            step_id="settings",
            data_schema=_settings_schema(self._discovered_devices),
        )

    @staticmethod
    def async_get_options_flow(config_entry):
        return OttoVoiceOptionsFlow(config_entry)


class OttoVoiceOptionsFlow(config_entries.OptionsFlow):
    def __init__(self, entry: config_entries.ConfigEntry) -> None:
        self._entry = entry

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        if user_input is not None:
            new_data = {**self._entry.data, **user_input}
            self.hass.config_entries.async_update_entry(self._entry, data=new_data)
            return self.async_create_entry(title="", data={})
        # Pre-fill with current values where possible.
        defaults = {
            CONF_OPENCLAW_BASE_URL: self._entry.data.get(CONF_OPENCLAW_BASE_URL, ""),
            CONF_OPENCLAW_TOKEN: self._entry.data.get(CONF_OPENCLAW_TOKEN, ""),
            CONF_OPENCLAW_SESSION: self._entry.data.get(CONF_OPENCLAW_SESSION, ""),
            CONF_OPENCLAW_AGENT_TARGET: self._entry.data.get(CONF_OPENCLAW_AGENT_TARGET, "openclaw/default"),
            CONF_OPENCLAW_MESSAGE_CHANNEL: self._entry.data.get(CONF_OPENCLAW_MESSAGE_CHANNEL, "telegram"),
            CONF_OPENCLAW_MODEL_OVERRIDE: self._entry.data.get(CONF_OPENCLAW_MODEL_OVERRIDE, ""),
            CONF_AU_BACKEND: self._entry.data.get(CONF_AU_BACKEND, "gemini"),
            CONF_TTS_BACKEND: self._entry.data.get(CONF_TTS_BACKEND, "elevenlabs"),
            CONF_GEMINI_KEY: self._entry.data.get(CONF_GEMINI_KEY, ""),
            CONF_ELEVENLABS_KEY: self._entry.data.get(CONF_ELEVENLABS_KEY, ""),
            CONF_ELEVENLABS_VOICE: self._entry.data.get(CONF_ELEVENLABS_VOICE, ""),
            CONF_DEFAULT_OUTPUT_DEVICE: self._entry.data.get(CONF_DEFAULT_OUTPUT_DEVICE, ""),
            CONF_DEFAULT_VOLUME_PROFILE: self._entry.data.get(CONF_DEFAULT_VOLUME_PROFILE, "normal"),
            CONF_ROOM_NAME: self._entry.data.get(CONF_ROOM_NAME, "Living Room"),
        }
        schema = _settings_schema()
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(schema, defaults),
        )
