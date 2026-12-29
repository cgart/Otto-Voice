"""Otto Voice config flow."""
from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    BooleanSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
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
    CONF_ESPHOME_HOST,
    CONF_ESPHOME_MDNS_TIMEOUT_S,
    CONF_ESPHOME_NOISE_PSK,
    CONF_ESPHOME_PASSWORD,
    CONF_ESPHOME_PORT,
    CONF_ESPHOME_SATELLITE_ID,
    CONF_ESPHOME_UDP_PORT,
    CONF_GATEWAY_AGENT_TARGET,
    CONF_GATEWAY_BASE_URL,
    CONF_GATEWAY_MESSAGE_CHANNEL,
    CONF_GATEWAY_MODEL_OVERRIDE,
    CONF_GATEWAY_PROVIDER,
    CONF_GATEWAY_SESSION,
    CONF_GATEWAY_TOKEN,
    CONF_GEMINI_KEY,
    CONF_ROOM_NAME,
    CONF_TTS_BACKEND,
    DOMAIN,
    GATEWAY_PROVIDERS,
    TTS_BACKENDS,
    VOLUME_PROFILES,
)
from .payloads import (
    SECTION_FIELDS,
    connection_reload_payload,
    esphome_form_defaults,
    form_defaults,
    options_payload,
)

_MENU_OPTIONS = [
    "connection",
    "conversation",
    "audio_understanding",
    "home_routing",
    "playback",
    "wakeword",
]

_NUMBER_RANGES: dict[str, tuple[float, float, float]] = {
    "gateway.timeout_ms": (1000, 120000, 1),
    "gateway.hermes_context_messages": (0, 500, 1),
    "conversation.max_consecutive_turns": (1, 50, 1),
    "audio_understanding.gemini.timeout_ms": (1000, 120000, 1),
    "home_routing.timeout_ms": (1000, 60000, 1),
    "home_routing.session_idle_s": (0, 86400, 1),
    "home_routing.history_turns": (0, 10, 1),
    "home_routing.followup_window_s": (0, 86400, 1),
    "playback.min_clip_ms": (0, 30000, 1),
    "playback.cooldown_seconds": (0, 3600, 0.1),
    "playback.profile_volumes.silent": (0, 100, 1),
    "playback.profile_volumes.quiet": (0, 100, 1),
    "playback.profile_volumes.normal": (0, 100, 1),
    "playback.profile_volumes.loud": (0, 100, 1),
    "wakeword.confidence_threshold": (0, 1, 0.01),
    "wakeword.cooldown_seconds": (0, 3600, 0.1),
}
_BOOLEAN_FIELDS = {
    "conversation.enabled",
    "home_routing.enabled",
    "playback.auto_volume.enabled",
}
_MULTILINE_FIELDS = {
    "audio_understanding.gemini.prompt",
    "home_routing.persona",
}


def _password() -> TextSelector:
    return TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))


def _number(minimum: float, maximum: float, step: float) -> NumberSelector:
    return NumberSelector(
        NumberSelectorConfig(
            min=minimum,
            max=maximum,
            step=step,
            mode=NumberSelectorMode.BOX,
        )
    )


def _section_schema(step: str) -> vol.Schema:
    fields: dict[Any, Any] = {}
    for field, path in SECTION_FIELDS[step].items():
        if path in _NUMBER_RANGES:
            selector = _number(*_NUMBER_RANGES[path])
        elif path in _BOOLEAN_FIELDS:
            selector = BooleanSelector()
        elif path in _MULTILINE_FIELDS:
            selector = TextSelector(TextSelectorConfig(multiline=True))
        else:
            selector = TextSelector()
        fields[vol.Required(field)] = selector
    return vol.Schema(fields)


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


def _provider_schema(default: str = "hermes") -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(CONF_GATEWAY_PROVIDER, default=default): SelectSelector(
                SelectSelectorConfig(options=GATEWAY_PROVIDERS, mode=SelectSelectorMode.DROPDOWN)
            ),
        }
    )


def _details_schema(
    provider: str,
    devices: list[str] | None = None,
    *,
    include_session: bool = True,
    include_server_url: bool = False,
) -> vol.Schema:
    devices_options = devices or []
    fields: dict[Any, Any] = {}
    if include_server_url:
        fields[vol.Required(CONF_BASE_URL)] = str
    fields.update(
        {
            vol.Required(CONF_GATEWAY_BASE_URL): str,
            vol.Required(CONF_GATEWAY_TOKEN): _password(),
        }
    )
    if include_session:
        fields[vol.Required(CONF_GATEWAY_SESSION)] = _password()
    if provider == "openclaw":
        fields[vol.Required(CONF_GATEWAY_AGENT_TARGET, default="openclaw/default")] = str
        fields[vol.Required(CONF_GATEWAY_MESSAGE_CHANNEL, default="telegram")] = str
        # Optional x-openclaw-model override. Hermes has no model
        # field at all: its API server selects the LLM server-side.
        fields[vol.Optional(CONF_GATEWAY_MODEL_OVERRIDE, default="")] = str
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
    fields.update(
        {
            vol.Optional(CONF_ESPHOME_HOST, default=""): str,
            vol.Optional(CONF_ESPHOME_PORT, default=6053): _number(1, 65535, 1),
            vol.Optional(CONF_ESPHOME_UDP_PORT, default=0): _number(0, 65535, 1),
            vol.Optional(
                CONF_ESPHOME_MDNS_TIMEOUT_S, default=3.0
            ): _number(0.1, 60, 0.1),
            vol.Optional(CONF_ESPHOME_PASSWORD, default=""): _password(),
            vol.Optional(CONF_ESPHOME_NOISE_PSK, default=""): _password(),
            vol.Optional(
                CONF_ESPHOME_SATELLITE_ID, default="otto_ai_assistant"
            ): str,
        }
    )
    return vol.Schema(fields)


def _connection_defaults(data: dict) -> dict:
    return {
        CONF_BASE_URL: data.get(CONF_BASE_URL, ""),
        CONF_GATEWAY_BASE_URL: data.get(CONF_GATEWAY_BASE_URL, ""),
        CONF_GATEWAY_TOKEN: data.get(CONF_GATEWAY_TOKEN, ""),
        CONF_GATEWAY_SESSION: data.get(CONF_GATEWAY_SESSION, ""),
        CONF_GATEWAY_AGENT_TARGET: data.get(CONF_GATEWAY_AGENT_TARGET, "openclaw/default"),
        CONF_GATEWAY_MESSAGE_CHANNEL: data.get(CONF_GATEWAY_MESSAGE_CHANNEL, "telegram"),
        CONF_GATEWAY_MODEL_OVERRIDE: data.get(CONF_GATEWAY_MODEL_OVERRIDE, ""),
        CONF_AU_BACKEND: data.get(CONF_AU_BACKEND, "gemini"),
        CONF_TTS_BACKEND: data.get(CONF_TTS_BACKEND, "elevenlabs"),
        CONF_GEMINI_KEY: data.get(CONF_GEMINI_KEY, ""),
        CONF_ELEVENLABS_KEY: data.get(CONF_ELEVENLABS_KEY, ""),
        CONF_ELEVENLABS_VOICE: data.get(CONF_ELEVENLABS_VOICE, ""),
        CONF_DEFAULT_OUTPUT_DEVICE: data.get(CONF_DEFAULT_OUTPUT_DEVICE, ""),
        CONF_DEFAULT_VOLUME_PROFILE: data.get(CONF_DEFAULT_VOLUME_PROFILE, "normal"),
        CONF_ROOM_NAME: data.get(CONF_ROOM_NAME, "Living Room"),
        CONF_ESPHOME_HOST: data.get(CONF_ESPHOME_HOST, ""),
        CONF_ESPHOME_PORT: data.get(CONF_ESPHOME_PORT, 6053),
        CONF_ESPHOME_UDP_PORT: data.get(CONF_ESPHOME_UDP_PORT, 0),
        CONF_ESPHOME_MDNS_TIMEOUT_S: data.get(CONF_ESPHOME_MDNS_TIMEOUT_S, 3.0),
        CONF_ESPHOME_PASSWORD: data.get(CONF_ESPHOME_PASSWORD, ""),
        CONF_ESPHOME_NOISE_PSK: data.get(CONF_ESPHOME_NOISE_PSK, ""),
        CONF_ESPHOME_SATELLITE_ID: data.get(
            CONF_ESPHOME_SATELLITE_ID, "otto_ai_assistant"
        ),
    }


class OttoVoiceConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self) -> None:
        self._server_url: str | None = None
        self._provider: str = "hermes"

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
        if user_input is not None:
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
        )

    @staticmethod
    def async_get_options_flow(config_entry):
        return OttoVoiceOptionsFlow(config_entry)


class OttoVoiceOptionsFlow(config_entries.OptionsFlow):
    def __init__(self, entry: config_entries.ConfigEntry) -> None:
        self._entry = entry
        self._provider: str = entry.data.get(CONF_GATEWAY_PROVIDER, "openclaw")

    def _client(self, base_url: str | None = None) -> OttoVoiceClient:
        return OttoVoiceClient(
            base_url or self._entry.data.get(CONF_BASE_URL, ""),
            async_get_clientsession(self.hass),
        )

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        return self.async_show_menu(step_id="init", menu_options=_MENU_OPTIONS)

    async def async_step_connection(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        if user_input is not None:
            self._provider = user_input[CONF_GATEWAY_PROVIDER]
            return await self.async_step_details()
        return self.async_show_form(
            step_id="connection",
            data_schema=_provider_schema(self._provider),
        )

    async def _show_connection_details(
        self, defaults: dict, errors: dict[str, str] | None = None
    ) -> config_entries.ConfigFlowResult:
        base_url = defaults.get(CONF_BASE_URL, "")
        devices = await _fetch_devices(self.hass, base_url) if base_url else []
        schema = _details_schema(
            self._provider,
            devices,
            include_session=False,
            include_server_url=True,
        )
        return self.async_show_form(
            step_id="details",
            data_schema=self.add_suggested_values_to_schema(schema, defaults),
            errors=errors or {},
        )

    async def async_step_details(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        if user_input is None:
            defaults = _connection_defaults(self._entry.data)
            try:
                server_config = await self._client().get_config()
            except Exception:
                return await self._show_connection_details(
                    defaults, {"base": "cannot_connect"}
                )
            defaults.update(esphome_form_defaults(server_config))
            return await self._show_connection_details(defaults)

        new_data = {
            **self._entry.data,
            CONF_GATEWAY_PROVIDER: self._provider,
            **user_input,
        }
        client = self._client(new_data[CONF_BASE_URL])
        try:
            healthy = await client.healthz()
        except Exception:
            healthy = False
        if not healthy:
            return await self._show_connection_details(
                new_data, {"base": "cannot_connect"}
            )

        self.hass.config_entries.async_update_entry(self._entry, data=new_data)
        await self.hass.config_entries.async_reload(self._entry.entry_id)
        try:
            await client.reload(connection_reload_payload(new_data))
        except Exception:
            return await self._show_connection_details(new_data, {"base": "cannot_connect"})
        return self.async_create_entry(title="", data={})

    async def _async_section_step(
        self, step: str, user_input: dict[str, Any] | None
    ) -> config_entries.ConfigFlowResult:
        client = self._client()
        if user_input is not None:
            try:
                await client.reload(options_payload(step, user_input))
            except Exception:
                return self.async_show_form(
                    step_id=step,
                    data_schema=self.add_suggested_values_to_schema(
                        _section_schema(step), user_input
                    ),
                    errors={"base": "cannot_connect"},
                )
            # Section values live only on the server. No entry update or
            # entry reload is performed for these steps.
            return self.async_create_entry(title="", data={})

        try:
            server_config = await client.get_config()
        except Exception:
            return self.async_show_form(
                step_id=step,
                data_schema=_section_schema(step),
                errors={"base": "cannot_connect"},
            )
        defaults = form_defaults(step, server_config)
        return self.async_show_form(
            step_id=step,
            data_schema=self.add_suggested_values_to_schema(
                _section_schema(step), defaults
            ),
        )

    async def async_step_conversation(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        return await self._async_section_step("conversation", user_input)

    async def async_step_audio_understanding(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        return await self._async_section_step("audio_understanding", user_input)

    async def async_step_home_routing(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        return await self._async_section_step("home_routing", user_input)

    async def async_step_playback(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        return await self._async_section_step("playback", user_input)

    async def async_step_wakeword(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        return await self._async_section_step("wakeword", user_input)
