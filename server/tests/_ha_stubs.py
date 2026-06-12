"""Lightweight stubs for the Home Assistant framework.

The Otto Voice custom integration uses a small subset of HA's APIs.
Bundling all of HA's runtime deps just to import the integration would
balloon the test environment, so we install just-enough fakes into
``sys.modules`` and let the integration code exercise itself.

The fakes are intentionally permissive — most attribute accesses return
MagicMocks. Tests assert on observable behavior (which methods on the
coordinator's API client got called, what entity properties return),
not on framework internals.
"""
from __future__ import annotations

import asyncio
import sys
from types import ModuleType, SimpleNamespace
from typing import Any
from unittest.mock import MagicMock


def _new_module(name: str) -> ModuleType:
    m = ModuleType(name)
    sys.modules[name] = m
    return m


def install_homeassistant_stubs() -> None:
    """Install a tree of fake homeassistant.* modules. Idempotent."""
    if "homeassistant" in sys.modules and getattr(sys.modules["homeassistant"], "__otto_stub__", False):
        return

    ha = _new_module("homeassistant")
    ha.__otto_stub__ = True  # type: ignore[attr-defined]

    # ----- homeassistant.const --------------------------------------------
    const = _new_module("homeassistant.const")

    class _Platform:
        SWITCH = "switch"
        SELECT = "select"
        NUMBER = "number"
        BUTTON = "button"
        SENSOR = "sensor"
        BINARY_SENSOR = "binary_sensor"
        TEXT = "text"

    const.Platform = _Platform  # type: ignore[attr-defined]
    ha.const = const  # type: ignore[attr-defined]

    # ----- homeassistant.core ---------------------------------------------
    core = _new_module("homeassistant.core")

    class _HomeAssistant:
        def __init__(self):
            self.data: dict = {}
            self.config_entries = SimpleNamespace(
                async_forward_entry_setups=_async_noop,
                async_unload_platforms=_async_true,
                async_update_entry=lambda *_a, **_k: None,
            )
            self._tasks: list[asyncio.Task] = []

        def async_create_background_task(self, coro, name=None):
            task = asyncio.create_task(coro)
            self._tasks.append(task)
            return task

    async def _async_noop(*_a, **_k):
        return None

    async def _async_true(*_a, **_k):
        return True

    core.HomeAssistant = _HomeAssistant  # type: ignore[attr-defined]
    ha.core = core  # type: ignore[attr-defined]

    # ----- homeassistant.config_entries ----------------------------------
    cfg_entries = _new_module("homeassistant.config_entries")

    class _ConfigEntry:
        def __init__(self, *, data=None, options=None, entry_id="entry-1"):
            self.data = data or {}
            self.options = options or {}
            self.entry_id = entry_id

    class _ConfigFlowResult(dict):
        pass

    class _ConfigFlow:
        def __init_subclass__(cls, *, domain=None, **kwargs):
            cls.domain = domain
            super().__init_subclass__(**kwargs)

        VERSION = 1

        def __init__(self):
            self.hass = None

        def async_show_form(self, *, step_id, data_schema=None, errors=None, **_kw):
            return _ConfigFlowResult(type="form", step_id=step_id, errors=errors or {})

        def async_create_entry(self, *, title, data):
            return _ConfigFlowResult(type="create_entry", title=title, data=data)

        def add_suggested_values_to_schema(self, schema, _defaults):
            return schema

    class _OptionsFlow(_ConfigFlow):
        pass

    cfg_entries.ConfigEntry = _ConfigEntry  # type: ignore[attr-defined]
    cfg_entries.ConfigFlow = _ConfigFlow  # type: ignore[attr-defined]
    cfg_entries.ConfigFlowResult = _ConfigFlowResult  # type: ignore[attr-defined]
    cfg_entries.OptionsFlow = _OptionsFlow  # type: ignore[attr-defined]
    ha.config_entries = cfg_entries  # type: ignore[attr-defined]

    # ----- homeassistant.helpers.* ---------------------------------------
    helpers = _new_module("homeassistant.helpers")
    ha.helpers = helpers  # type: ignore[attr-defined]

    aiohttp_client = _new_module("homeassistant.helpers.aiohttp_client")

    def _async_get_clientsession(_hass):
        import aiohttp as _aiohttp
        return _aiohttp.ClientSession()

    aiohttp_client.async_get_clientsession = _async_get_clientsession  # type: ignore[attr-defined]
    helpers.aiohttp_client = aiohttp_client  # type: ignore[attr-defined]

    entity_platform = _new_module("homeassistant.helpers.entity_platform")
    entity_platform.AddEntitiesCallback = MagicMock(name="AddEntitiesCallback")  # type: ignore[attr-defined]
    helpers.entity_platform = entity_platform  # type: ignore[attr-defined]

    update_coordinator = _new_module("homeassistant.helpers.update_coordinator")

    class _DataUpdateCoordinator:
        def __class_getitem__(cls, _item):
            return cls

        def __init__(self, hass, _logger, *, name, update_interval):
            self.hass = hass
            self.name = name
            self.update_interval = update_interval
            self.data = None
            self.last_update_success = True

        async def _async_update_data(self):
            return None

        async def async_config_entry_first_refresh(self):
            self.data = await self._async_update_data()

        def async_set_updated_data(self, data):
            self.data = data
            self.last_update_success = True

        async def async_request_refresh(self):
            try:
                self.data = await self._async_update_data()
                self.last_update_success = True
            except Exception:
                self.last_update_success = False

    class _CoordinatorEntity:
        def __class_getitem__(cls, _item):
            return cls

        def __init__(self, coordinator):
            self.coordinator = coordinator

    class _UpdateFailed(Exception):
        pass

    update_coordinator.DataUpdateCoordinator = _DataUpdateCoordinator  # type: ignore[attr-defined]
    update_coordinator.CoordinatorEntity = _CoordinatorEntity  # type: ignore[attr-defined]
    update_coordinator.UpdateFailed = _UpdateFailed  # type: ignore[attr-defined]
    helpers.update_coordinator = update_coordinator  # type: ignore[attr-defined]

    selector = _new_module("homeassistant.helpers.selector")

    class _Selector:
        def __init__(self, *_a, **_k):
            pass

    class _SelectSelectorMode:
        DROPDOWN = "dropdown"

    class _TextSelectorType:
        PASSWORD = "password"

    selector.SelectSelector = _Selector  # type: ignore[attr-defined]
    selector.SelectSelectorConfig = _Selector  # type: ignore[attr-defined]
    selector.SelectSelectorMode = _SelectSelectorMode  # type: ignore[attr-defined]
    selector.TextSelector = _Selector  # type: ignore[attr-defined]
    selector.TextSelectorConfig = _Selector  # type: ignore[attr-defined]
    selector.TextSelectorType = _TextSelectorType  # type: ignore[attr-defined]
    helpers.selector = selector  # type: ignore[attr-defined]

    # ----- homeassistant.components.* ------------------------------------
    components = _new_module("homeassistant.components")
    ha.components = components  # type: ignore[attr-defined]

    def _entity_pkg(name: str, classes: dict[str, type]) -> ModuleType:
        m = _new_module(f"homeassistant.components.{name}")
        for cn, ct in classes.items():
            setattr(m, cn, ct)
        setattr(components, name, m)
        return m

    class _EntityBase:
        _attr_has_entity_name = False
        _attr_unique_id = None
        _attr_name = None
        _attr_device_info = None
        _attr_icon = None

    class _SwitchEntity(_EntityBase):
        async def async_turn_on(self, **kwargs):  # noqa: D401
            pass

        async def async_turn_off(self, **kwargs):
            pass

    _entity_pkg("switch", {"SwitchEntity": _SwitchEntity})

    class _SelectEntity(_EntityBase):
        _attr_options: list[str] = []

        async def async_select_option(self, option):
            pass

    _entity_pkg("select", {"SelectEntity": _SelectEntity})

    class _NumberEntity(_EntityBase):
        _attr_native_min_value = 0
        _attr_native_max_value = 100
        _attr_native_step = 1

        async def async_set_native_value(self, value):
            pass

    _entity_pkg("number", {"NumberEntity": _NumberEntity})

    class _ButtonEntity(_EntityBase):
        async def async_press(self):
            pass

    _entity_pkg("button", {"ButtonEntity": _ButtonEntity})

    class _SensorEntity(_EntityBase):
        _attr_device_class = None

    class _SensorDeviceClass:
        TIMESTAMP = "timestamp"

    _entity_pkg("sensor", {"SensorEntity": _SensorEntity, "SensorDeviceClass": _SensorDeviceClass})

    class _BinarySensorEntity(_EntityBase):
        pass

    class _BinarySensorDeviceClass:
        CONNECTIVITY = "connectivity"

    _entity_pkg(
        "binary_sensor",
        {"BinarySensorEntity": _BinarySensorEntity, "BinarySensorDeviceClass": _BinarySensorDeviceClass},
    )
