"""Fake-client tests for ESPHome satellite address resolution."""
from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import otto_voice.orchestration.esphome_bridge as bridge_mod


def _addr(address: str) -> SimpleNamespace:
    return SimpleNamespace(sockaddr=SimpleNamespace(address=address))


class _FakeClient:
    instances: list[_FakeClient] = []

    def __init__(
        self,
        host: str,
        port: int,
        password: str | None = None,
        *,
        noise_psk: str | None = None,
    ) -> None:
        self._params = SimpleNamespace(addresses=[host])
        self.aiozc = object()
        self.zeroconf_manager = SimpleNamespace(
            get_async_zeroconf=lambda: self.aiozc
        )
        self.connected_address: str | None = None
        self.start_resolve_host = AsyncMock()
        self.list_entities_services = AsyncMock(return_value=([], None))
        self.subscribe_voice_assistant = MagicMock()
        self.__class__.instances.append(self)


class _FakeReconnect:
    instances: list[_FakeReconnect] = []

    def __init__(self, **kwargs) -> None:
        self.kwargs = kwargs
        self.client = kwargs["client"]
        self.start = AsyncMock()
        self.stop = AsyncMock()
        self.__class__.instances.append(self)


@pytest.fixture
def fake_resolution(monkeypatch):
    _FakeClient.instances = []
    _FakeReconnect.instances = []
    resolver = SimpleNamespace(
        _async_resolve_short_host_zeroconf=AsyncMock()
    )
    monkeypatch.setattr(bridge_mod, "APIClient", _FakeClient)
    monkeypatch.setattr(bridge_mod, "ReconnectLogic", _FakeReconnect)
    monkeypatch.setattr(bridge_mod, "host_resolver", resolver)
    monkeypatch.setattr(
        bridge_mod.ESPHomeVoiceBridge,
        "_ensure_udp_listener",
        AsyncMock(),
    )
    return resolver


def _bridge(host: str, *, timeout: float = 3.0) -> bridge_mod.ESPHomeVoiceBridge:
    return bridge_mod.ESPHomeVoiceBridge(
        host=host,
        port=6053,
        password="",
        noise_psk="",
        satellite_id="sat",
        mdns_timeout_s=timeout,
        on_connection=AsyncMock(),
        on_frame=AsyncMock(),
    )


async def _attempt(bridge: bridge_mod.ESPHomeVoiceBridge) -> _FakeClient:
    reconnect = _FakeReconnect.instances[-1]
    await reconnect.client.start_resolve_host()
    return _FakeClient.instances[-1]


@pytest.mark.asyncio
async def test_local_name_uses_mdns_only_and_logs_connected_address(
    fake_resolution, monkeypatch, caplog
):
    fake_resolution._async_resolve_short_host_zeroconf.return_value = [
        _addr("192.0.2.10"),
        _addr("192.0.2.10"),
    ]
    bridge = _bridge("satellite.local", timeout=1.25)
    dns = AsyncMock()
    monkeypatch.setattr(bridge, "_resolve_dns", dns)
    await bridge.start()
    client = await _attempt(bridge)

    assert client._params.addresses == ["192.0.2.10"]
    assert bridge._address_source == "mdns"
    dns.assert_not_awaited()
    fake_resolution._async_resolve_short_host_zeroconf.assert_awaited_once_with(
        client.aiozc,
        "satellite",
        6053,
        timeout=1.25,
    )

    client.connected_address = "192.0.2.10"
    with caplog.at_level(logging.INFO, logger=bridge_mod.__name__):
        await bridge._on_connect()
    assert "192.0.2.10" in caplog.text
    assert "resolved via mdns" in caplog.text
    await bridge.stop()


@pytest.mark.asyncio
async def test_local_name_empty_mdns_falls_back_to_dns_with_warning(
    fake_resolution, monkeypatch, caplog
):
    fake_resolution._async_resolve_short_host_zeroconf.return_value = []
    bridge = _bridge("satellite.local")
    dns = AsyncMock(return_value=["192.0.2.20"])
    monkeypatch.setattr(bridge, "_resolve_dns", dns)
    await bridge.start()
    with caplog.at_level(logging.WARNING, logger=bridge_mod.__name__):
        client = await _attempt(bridge)

    dns.assert_awaited_once_with()
    assert client._params.addresses == ["192.0.2.20"]
    assert bridge._address_source == "dns"
    assert "falling back to normal DNS" in caplog.text
    await bridge.stop()


@pytest.mark.asyncio
async def test_literal_ip_is_untouched(fake_resolution, monkeypatch):
    bridge = _bridge("192.0.2.10")
    dns = AsyncMock()
    monkeypatch.setattr(bridge, "_resolve_dns", dns)
    await bridge.start()
    client = await _attempt(bridge)

    assert client._params.addresses == ["192.0.2.10"]
    assert bridge._address_source == "literal"
    fake_resolution._async_resolve_short_host_zeroconf.assert_not_awaited()
    dns.assert_not_awaited()
    await bridge.stop()


@pytest.mark.asyncio
async def test_non_local_name_keeps_existing_client_resolution(
    fake_resolution, monkeypatch
):
    bridge = _bridge("satellite")
    dns = AsyncMock()
    monkeypatch.setattr(bridge, "_resolve_dns", dns)
    await bridge.start()
    client = await _attempt(bridge)

    assert client._params.addresses == ["satellite"]
    assert bridge._address_source == "dns"
    fake_resolution._async_resolve_short_host_zeroconf.assert_not_awaited()
    dns.assert_not_awaited()
    await bridge.stop()


@pytest.mark.asyncio
async def test_every_reconnect_attempt_resolves_again(fake_resolution):
    fake_resolution._async_resolve_short_host_zeroconf.side_effect = [
        [_addr("192.0.2.10")],
        [_addr("192.0.2.11")],
        [_addr("192.0.2.12")],
    ]
    bridge = _bridge("satellite.local")
    await bridge.start()

    first = await _attempt(bridge)
    assert first._params.addresses == ["192.0.2.10"]
    second = await _attempt(bridge)
    assert second._params.addresses == ["192.0.2.11"]
    third = await _attempt(bridge)
    assert third._params.addresses == ["192.0.2.12"]

    assert fake_resolution._async_resolve_short_host_zeroconf.await_count == 3
    assert first.start_resolve_host.await_count == 3
    await bridge.stop()
