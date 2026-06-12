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
    CONF_GATEWAY_AGENT_TARGET,
    CONF_GATEWAY_BASE_URL,
    CONF_GATEWAY_MESSAGE_CHANNEL,
    CONF_GATEWAY_MODEL_OVERRIDE,
    CONF_GATEWAY_PROVIDER,
    CONF_GATEWAY_SESSION,
    CONF_GATEWAY_TOKEN,
    CONF_ROOM_NAME,
    CONF_TTS_BACKEND,
    DOMAIN,
    GATEWAY_PROVIDERS,
    TTS_BACKENDS,
    VOLUME_PROFILES,
)


def _password() -> TextSelector:
    return TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))


SERVER_SCHEMA = vol.Schema({vol.Required(CONF_BASE_URL): str})


async def _fetch_devices(hass, base_url: str) -> list[str]:
    """Fetch the server's current cast-device list; discovery rescans
    continuously, so this is re-queried each time a form is shown."""
    client = OttoVoiceClient(base_url, async_get_clientsession(hass))
    try:
        snap = await client.get_state()
        return snap.get("discovered_devices", []) or []
    except Exception:
        return []


def _provider_schema(default: str = "openclaw") -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(CONF_GATEWAY_PROVIDER, default=default): SelectSelector(
                SelectSelectorConfig(options=GATEWAY_PROVIDERS, mode=SelectSelectorMode.DROPDOWN)
            ),
        }
    )


def _hermes_missing_model(provider: str, data: dict[str, Any]) -> bool:
    """Hermes requires `backend_model_override` (used as the body `model`)."""
    return provider == "hermes" and not (data.get(CONF_GATEWAY_MODEL_OVERRIDE) or "").strip()


def _details_schema(provider: str, devices: list[str] | None = None) -> vol.Schema:
    devices_options = devices or []
    fields: dict[Any, Any] = {
        vol.Required(CONF_GATEWAY_BASE_URL): str,
        vol.Required(CONF_GATEWAY_TOKEN): _password(),
        vol.Required(CONF_GATEWAY_SESSION): _password(),
    }
    if provider == "openclaw":
        fields[vol.Required(CONF_GATEWAY_AGENT_TARGET, default="openclaw/default")] = str
        fields[vol.Required(CONF_GATEWAY_MESSAGE_CHANNEL, default="telegram")] = str
        # Optional x-openclaw-model override.
        fields[vol.Optional(CONF_GATEWAY_MODEL_OVERRIDE, default="")] = str
    else:
        # Required for the Hermes provider (sent as the body `model`).
        fields[vol.Required(CONF_GATEWAY_MODEL_OVERRIDE)] = str
    fields.update(
        {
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
    return vol.Schema(fields)


class OttoVoiceConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self) -> None:
        self._server_url: str | None = None
        self._provider: str = "openclaw"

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
                return await self.async_step_settings()
        return self.async_show_form(
            step_id="user", data_schema=SERVER_SCHEMA, errors=errors
        )

    async def async_step_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        if user_input is not None:
            self._provider = user_input[CONF_GATEWAY_PROVIDER]
            return await self.async_step_details()
        return self.async_show_form(step_id="settings", data_schema=_provider_schema())

    async def async_step_details(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            if _hermes_missing_model(self._provider, user_input):
                errors[CONF_GATEWAY_MODEL_OVERRIDE] = "hermes_model_required"
            else:
                data = {
                    CONF_BASE_URL: self._server_url,
                    CONF_GATEWAY_PROVIDER: self._provider,
                    **user_input,
                }
                return self.async_create_entry(title="Otto Voice", data=data)
        devices = await _fetch_devices(self.hass, self._server_url) if self._server_url else []
        return self.async_show_form(
            step_id="details",
            data_schema=_details_schema(self._provider, devices),
            errors=errors,
        )

    @staticmethod
    def async_get_options_flow(config_entry):
        return OttoVoiceOptionsFlow(config_entry)


class OttoVoiceOptionsFlow(config_entries.OptionsFlow):
    def __init__(self, entry: config_entries.ConfigEntry) -> None:
        self._entry = entry
        self._provider: str = entry.data.get(CONF_GATEWAY_PROVIDER, "openclaw")

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        if user_input is not None:
            self._provider = user_input[CONF_GATEWAY_PROVIDER]
            return await self.async_step_details()
        return self.async_show_form(
            step_id="init", data_schema=_provider_schema(self._provider)
        )

    async def async_step_details(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            if _hermes_missing_model(self._provider, user_input):
                errors[CONF_GATEWAY_MODEL_OVERRIDE] = "hermes_model_required"
            else:
                new_data = {
                    **self._entry.data,
                    CONF_GATEWAY_PROVIDER: self._provider,
                    **user_input,
                }
                self.hass.config_entries.async_update_entry(self._entry, data=new_data)
                return self.async_create_entry(title="", data={})
        # Pre-fill with current values where possible.
        defaults = {
            CONF_GATEWAY_BASE_URL: self._entry.data.get(CONF_GATEWAY_BASE_URL, ""),
            CONF_GATEWAY_TOKEN: self._entry.data.get(CONF_GATEWAY_TOKEN, ""),
            CONF_GATEWAY_SESSION: self._entry.data.get(CONF_GATEWAY_SESSION, ""),
            CONF_GATEWAY_AGENT_TARGET: self._entry.data.get(CONF_GATEWAY_AGENT_TARGET, "openclaw/default"),
            CONF_GATEWAY_MESSAGE_CHANNEL: self._entry.data.get(CONF_GATEWAY_MESSAGE_CHANNEL, "telegram"),
            CONF_GATEWAY_MODEL_OVERRIDE: self._entry.data.get(CONF_GATEWAY_MODEL_OVERRIDE, ""),
            CONF_AU_BACKEND: self._entry.data.get(CONF_AU_BACKEND, "gemini"),
            CONF_TTS_BACKEND: self._entry.data.get(CONF_TTS_BACKEND, "elevenlabs"),
            CONF_GEMINI_KEY: self._entry.data.get(CONF_GEMINI_KEY, ""),
            CONF_ELEVENLABS_KEY: self._entry.data.get(CONF_ELEVENLABS_KEY, ""),
            CONF_ELEVENLABS_VOICE: self._entry.data.get(CONF_ELEVENLABS_VOICE, ""),
            CONF_DEFAULT_OUTPUT_DEVICE: self._entry.data.get(CONF_DEFAULT_OUTPUT_DEVICE, ""),
            CONF_DEFAULT_VOLUME_PROFILE: self._entry.data.get(CONF_DEFAULT_VOLUME_PROFILE, "normal"),
            CONF_ROOM_NAME: self._entry.data.get(CONF_ROOM_NAME, "Living Room"),
        }
        base_url = self._entry.data.get(CONF_BASE_URL, "")
        devices = await _fetch_devices(self.hass, base_url) if base_url else []
        schema = _details_schema(self._provider, devices)
        return self.async_show_form(
            step_id="details",
            data_schema=self.add_suggested_values_to_schema(schema, defaults),
            errors=errors,
        )
