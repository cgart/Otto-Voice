"""Coverage top-up for the ESPHome bridge.

Covers the connect/disconnect lifecycle, ambient re-arm error swallowing,
the _send_event guard for an absent client, the UDP datagram path
forwarding to on_frame, _handle_stop for both abort and graceful close,
and the start()/stop() lifecycle (with aioesphomeapi mocked).
"""
from __future__ import annotations

import asyncio
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest


# ---------------------------------------------------------------------------
# aioesphomeapi mock — installed before importing the bridge so the module
# top-level imports succeed against a fake.
# ---------------------------------------------------------------------------


@pytest.fixture
def fake_esphome(monkeypatch):
    pkg = ModuleType("aioesphomeapi")
    pkg.APIClient = MagicMock(name="APIClient")  # type: ignore[attr-defined]
    pkg.ReconnectLogic = MagicMock(name="ReconnectLogic")  # type: ignore[attr-defined]
    pkg.host_resolver = SimpleNamespace(  # type: ignore[attr-defined]
        _async_resolve_short_host_zeroconf=AsyncMock()
    )

    class _VAEvent:
        VOICE_ASSISTANT_RUN_START = "RUN_START"
        VOICE_ASSISTANT_STT_START = "STT_START"
        VOICE_ASSISTANT_STT_VAD_START = "STT_VAD_START"
        VOICE_ASSISTANT_STT_VAD_END = "STT_VAD_END"
        VOICE_ASSISTANT_STT_END = "STT_END"
        VOICE_ASSISTANT_INTENT_START = "INTENT_START"
        VOICE_ASSISTANT_INTENT_END = "INTENT_END"
        VOICE_ASSISTANT_TTS_START = "TTS_START"
        VOICE_ASSISTANT_TTS_END = "TTS_END"
        VOICE_ASSISTANT_RUN_END = "RUN_END"

    pkg.VoiceAssistantEventType = _VAEvent  # type: ignore[attr-defined]

    model_pkg = ModuleType("aioesphomeapi.model")

    class _SwitchInfo:
        def __init__(self, name: str = "", key: int = 0):
            self.name = name
            self.key = key

    class _ButtonInfo:
        def __init__(self, name: str = "", key: int = 0):
            self.name = name
            self.key = key

    class _VAAudioSettings:
        pass

    model_pkg.SwitchInfo = _SwitchInfo
    model_pkg.ButtonInfo = _ButtonInfo
    model_pkg.VoiceAssistantAudioSettings = _VAAudioSettings
    pkg.model = model_pkg

    monkeypatch.setitem(sys.modules, "aioesphomeapi", pkg)
    monkeypatch.setitem(sys.modules, "aioesphomeapi.model", model_pkg)

    # Re-import bridge module so it picks up our fakes
    import importlib

    import otto_voice.orchestration.esphome_bridge as bridge_mod
    importlib.reload(bridge_mod)
    return bridge_mod, pkg, model_pkg


# ---------------------------------------------------------------------------
# Lifecycle tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_start_creates_client_reconnect_and_udp_listener(fake_esphome):
    bridge_mod, pkg, _ = fake_esphome

    api_client_inst = MagicMock(name="APIClientInstance")
    pkg.APIClient.return_value = api_client_inst

    reconnect_inst = MagicMock(name="ReconnectInst")
    reconnect_inst.start = AsyncMock()
    reconnect_inst.stop = AsyncMock()
    pkg.ReconnectLogic.return_value = reconnect_inst

    b = bridge_mod.ESPHomeVoiceBridge(
        host="127.0.0.1",
        port=6053,
        password="",
        noise_psk="",
        satellite_id="sat",
        on_connection=AsyncMock(),
        on_frame=AsyncMock(),

    )

    await b.start()
    pkg.APIClient.assert_called_once()
    pkg.ReconnectLogic.assert_called_once()
    reconnect_inst.start.assert_awaited_once()
    assert b._udp_port is not None  # type: ignore[attr-defined]

    # Calling start() again should be a no-op (early return)
    await b.start()
    assert pkg.APIClient.call_count == 1

    await b.stop()
    reconnect_inst.stop.assert_awaited_once()
    assert b._client is None  # type: ignore[attr-defined]
    assert b._udp_transport is None  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_stop_without_start_is_noop(fake_esphome):
    bridge_mod, *_ = fake_esphome
    b = bridge_mod.ESPHomeVoiceBridge(
        host="127.0.0.1", port=6053, password="", noise_psk="", satellite_id="s",
        on_connection=AsyncMock(), on_frame=AsyncMock(),
    )
    await b.stop()  # no client, no transport, no reconnect


# ---------------------------------------------------------------------------
# _on_connect: discovers ambient switch / VA button; subscribes; re-arms.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_on_connect_discovers_entities_and_subscribes(fake_esphome):
    bridge_mod, pkg, model_pkg = fake_esphome
    SwitchInfo = model_pkg.SwitchInfo
    ButtonInfo = model_pkg.ButtonInfo

    client = MagicMock(name="ClientInstance")
    client.list_entities_services = AsyncMock(
        return_value=(
            [
                SwitchInfo(name="Ambient Recording", key=10),
                ButtonInfo(name="Voice Assistant", key=20),
                SwitchInfo(name="Other Switch", key=30),
                ButtonInfo(name="Reset", key=40),
            ],
            None,
        )
    )

    on_conn = AsyncMock()
    b = bridge_mod.ESPHomeVoiceBridge(
        host="x", port=1, password="", noise_psk="", satellite_id="s",
        on_connection=on_conn, on_frame=AsyncMock(),
    )
    b._client = client  # type: ignore[attr-defined]
    await b._on_connect()  # type: ignore[attr-defined]

    assert b._ambient_switch_key == 10  # type: ignore[attr-defined]
    assert b._va_button_key == 20  # type: ignore[attr-defined]
    on_conn.assert_awaited_once_with("s", True)
    client.subscribe_voice_assistant.assert_called_once()
    client.switch_command.assert_called_once_with(key=10, state=True)


@pytest.mark.asyncio
async def test_on_connect_handles_list_entities_failure(fake_esphome):
    bridge_mod, *_ = fake_esphome
    client = MagicMock()
    client.list_entities_services = AsyncMock(side_effect=RuntimeError("transport down"))
    b = bridge_mod.ESPHomeVoiceBridge(
        host="x", port=1, password="", noise_psk="", satellite_id="s",
        on_connection=AsyncMock(), on_frame=AsyncMock(),
    )
    b._client = client  # type: ignore[attr-defined]
    # Should swallow the error and proceed to subscribe
    await b._on_connect()  # type: ignore[attr-defined]
    client.subscribe_voice_assistant.assert_called_once()


# ---------------------------------------------------------------------------
# _on_disconnect resets state and notifies
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_on_disconnect_resets_flags(fake_esphome):
    bridge_mod, *_ = fake_esphome
    on_conn = AsyncMock()
    b = bridge_mod.ESPHomeVoiceBridge(
        host="x", port=1, password="", noise_psk="", satellite_id="s",
        on_connection=on_conn, on_frame=AsyncMock(),
    )
    b._connected = True  # type: ignore[attr-defined]
    b._listening_animation_active = True  # type: ignore[attr-defined]
    await b._on_disconnect(expected=False)  # type: ignore[attr-defined]
    assert b.is_connected is False
    on_conn.assert_awaited_once_with("s", False)


# ---------------------------------------------------------------------------
# _send_event with no client is a silent noop; with client raise swallowed.
# ---------------------------------------------------------------------------


def test_send_event_no_client_short_circuits(fake_esphome):
    bridge_mod, pkg, _ = fake_esphome
    b = bridge_mod.ESPHomeVoiceBridge(
        host="x", port=1, password="", noise_psk="", satellite_id="s",
        on_connection=AsyncMock(), on_frame=AsyncMock(),
    )
    # Should be safe even with no client.
    b._send_event(pkg.VoiceAssistantEventType.VOICE_ASSISTANT_RUN_START, {})  # type: ignore[attr-defined]


def test_send_event_swallows_client_exceptions(fake_esphome):
    bridge_mod, pkg, _ = fake_esphome
    client = MagicMock()
    client.send_voice_assistant_event.side_effect = RuntimeError("boom")
    b = bridge_mod.ESPHomeVoiceBridge(
        host="x", port=1, password="", noise_psk="", satellite_id="s",
        on_connection=AsyncMock(), on_frame=AsyncMock(),
    )
    b._client = client  # type: ignore[attr-defined]
    b._send_event(pkg.VoiceAssistantEventType.VOICE_ASSISTANT_RUN_START, {})  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# _ensure_ambient_streaming branches
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ensure_ambient_no_client_short_circuits(fake_esphome):
    bridge_mod, *_ = fake_esphome
    b = bridge_mod.ESPHomeVoiceBridge(
        host="x", port=1, password="", noise_psk="", satellite_id="s",
        on_connection=AsyncMock(), on_frame=AsyncMock(),
    )
    await b._ensure_ambient_streaming(reason="x")  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_ensure_ambient_swallows_switch_failure_then_falls_back_to_button(fake_esphome):
    bridge_mod, *_ = fake_esphome
    client = MagicMock()
    client.switch_command.side_effect = RuntimeError("switch down")
    b = bridge_mod.ESPHomeVoiceBridge(
        host="x", port=1, password="", noise_psk="", satellite_id="s",
        on_connection=AsyncMock(), on_frame=AsyncMock(),
    )
    b._client = client  # type: ignore[attr-defined]
    b._ambient_switch_key = 1  # type: ignore[attr-defined]
    b._va_button_key = 2  # type: ignore[attr-defined]
    await b._ensure_ambient_streaming(reason="r")  # type: ignore[attr-defined]
    client.switch_command.assert_called_once_with(key=1, state=True)
    client.button_command.assert_called_once_with(key=2)


@pytest.mark.asyncio
async def test_ensure_ambient_button_failure_swallowed(fake_esphome):
    bridge_mod, *_ = fake_esphome
    client = MagicMock()
    client.button_command.side_effect = RuntimeError("btn down")
    b = bridge_mod.ESPHomeVoiceBridge(
        host="x", port=1, password="", noise_psk="", satellite_id="s",
        on_connection=AsyncMock(), on_frame=AsyncMock(),
    )
    b._client = client  # type: ignore[attr-defined]
    b._va_button_key = 5  # type: ignore[attr-defined]
    # Should not raise
    await b._ensure_ambient_streaming(reason="r")  # type: ignore[attr-defined]
    client.button_command.assert_called_once_with(key=5)


@pytest.mark.asyncio
async def test_ensure_ambient_no_keys_at_all_is_noop(fake_esphome):
    bridge_mod, *_ = fake_esphome
    client = MagicMock()
    b = bridge_mod.ESPHomeVoiceBridge(
        host="x", port=1, password="", noise_psk="", satellite_id="s",
        on_connection=AsyncMock(), on_frame=AsyncMock(),
    )
    b._client = client  # type: ignore[attr-defined]
    await b._ensure_ambient_streaming(reason="r")  # type: ignore[attr-defined]
    client.switch_command.assert_not_called()
    client.button_command.assert_not_called()


# ---------------------------------------------------------------------------
# _handle_stop branches
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_handle_stop_aborts_active_turn(fake_esphome):
    bridge_mod, *_ = fake_esphome
    b = bridge_mod.ESPHomeVoiceBridge(
        host="x", port=1, password="", noise_psk="", satellite_id="s",
        on_connection=AsyncMock(), on_frame=AsyncMock(),
    )
    b._client = MagicMock()  # type: ignore[attr-defined]
    b._listening_animation_active = True  # type: ignore[attr-defined]
    b._ambient_switch_key = 1  # type: ignore[attr-defined]
    await b._handle_stop(abort=True)  # type: ignore[attr-defined]
    # close_turn re-arms ambient at the end
    b._client.switch_command.assert_called_with(key=1, state=True)


@pytest.mark.asyncio
async def test_handle_stop_graceful_just_re_arms_ambient(fake_esphome):
    bridge_mod, *_ = fake_esphome
    b = bridge_mod.ESPHomeVoiceBridge(
        host="x", port=1, password="", noise_psk="", satellite_id="s",
        on_connection=AsyncMock(), on_frame=AsyncMock(),
    )
    b._client = MagicMock()  # type: ignore[attr-defined]
    b._ambient_switch_key = 7  # type: ignore[attr-defined]
    await b._handle_stop(abort=False)  # type: ignore[attr-defined]
    b._client.switch_command.assert_called_with(key=7, state=True)


@pytest.mark.asyncio
async def test_handle_stop_abort_with_no_active_turn_just_re_arms(fake_esphome):
    """abort=True but no animations active → still re-arm via the
    'else' branch."""
    bridge_mod, *_ = fake_esphome
    b = bridge_mod.ESPHomeVoiceBridge(
        host="x", port=1, password="", noise_psk="", satellite_id="s",
        on_connection=AsyncMock(), on_frame=AsyncMock(),
    )
    b._client = MagicMock()  # type: ignore[attr-defined]
    b._ambient_switch_key = 9  # type: ignore[attr-defined]
    # abort=True but every flag False -> condition false -> else branch
    await b._handle_stop(abort=True)  # type: ignore[attr-defined]
    b._client.switch_command.assert_called_with(key=9, state=True)


# ---------------------------------------------------------------------------
# _close_turn skip TTS_END when not active and force=False
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_close_turn_skips_tts_end_if_not_started_and_not_forced(fake_esphome):
    bridge_mod, pkg, _ = fake_esphome
    b = bridge_mod.ESPHomeVoiceBridge(
        host="x", port=1, password="", noise_psk="", satellite_id="s",
        on_connection=AsyncMock(), on_frame=AsyncMock(),
    )
    sent = []
    b._client = MagicMock()  # type: ignore[attr-defined]
    b._client.send_voice_assistant_event.side_effect = lambda et, d: sent.append(et)
    await b._close_turn(reason="r", force_tts_end=False)  # type: ignore[attr-defined]
    assert pkg.VoiceAssistantEventType.VOICE_ASSISTANT_TTS_END not in sent
    assert pkg.VoiceAssistantEventType.VOICE_ASSISTANT_RUN_END in sent


# ---------------------------------------------------------------------------
# notify_capture_started wake_triggered=False does not animate
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_notify_capture_started_non_wake_does_nothing(fake_esphome):
    bridge_mod, pkg, _ = fake_esphome
    b = bridge_mod.ESPHomeVoiceBridge(
        host="x", port=1, password="", noise_psk="", satellite_id="s",
        on_connection=AsyncMock(), on_frame=AsyncMock(),
    )
    b._client = MagicMock()  # type: ignore[attr-defined]
    await b.notify_capture_started(wake_triggered=False)
    b._client.send_voice_assistant_event.assert_not_called()


# ---------------------------------------------------------------------------
# notify_tts_started branches
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_notify_tts_started_with_no_intent_or_listening_active(fake_esphome):
    bridge_mod, pkg, _ = fake_esphome
    b = bridge_mod.ESPHomeVoiceBridge(
        host="x", port=1, password="", noise_psk="", satellite_id="s",
        on_connection=AsyncMock(), on_frame=AsyncMock(),
    )
    sent = []
    b._client = MagicMock()  # type: ignore[attr-defined]
    b._client.send_voice_assistant_event.side_effect = lambda et, d: sent.append((et, d))
    await b.notify_tts_started("hi")
    # Only TTS_START
    assert sent == [(pkg.VoiceAssistantEventType.VOICE_ASSISTANT_TTS_START, {"text": "hi"})]


@pytest.mark.asyncio
async def test_notify_processing_started_without_listening_active(fake_esphome):
    bridge_mod, pkg, _ = fake_esphome
    b = bridge_mod.ESPHomeVoiceBridge(
        host="x", port=1, password="", noise_psk="", satellite_id="s",
        on_connection=AsyncMock(), on_frame=AsyncMock(),
    )
    sent = []
    b._client = MagicMock()  # type: ignore[attr-defined]
    b._client.send_voice_assistant_event.side_effect = lambda et, d: sent.append(et)
    await b.notify_processing_started()
    # Should NOT include STT_VAD_END since listening was already off
    assert pkg.VoiceAssistantEventType.VOICE_ASSISTANT_STT_VAD_END not in sent
    assert pkg.VoiceAssistantEventType.VOICE_ASSISTANT_INTENT_START in sent


# ---------------------------------------------------------------------------
# force_idle_reset short-circuits when no client
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_force_idle_reset_no_client_short_circuits(fake_esphome):
    bridge_mod, *_ = fake_esphome
    b = bridge_mod.ESPHomeVoiceBridge(
        host="x", port=1, password="", noise_psk="", satellite_id="s",
        on_connection=AsyncMock(), on_frame=AsyncMock(),
    )
    await b.force_idle_reset()  # client is None


# ---------------------------------------------------------------------------
# UDP path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_udp_protocol_forwards_datagram_to_on_frame(fake_esphome):
    bridge_mod, *_ = fake_esphome
    received: list[tuple[str, bytes]] = []

    async def on_frame(sat_id, data):
        received.append((sat_id, data))

    proto = bridge_mod._UdpForwardProtocol("sat-x", on_frame)
    proto.datagram_received(b"\xab\xcd", ("127.0.0.1", 9999))
    # Give the loop a tick to drain the create_task we scheduled.
    await asyncio.sleep(0.01)
    assert received == [("sat-x", b"\xab\xcd")]


def test_udp_protocol_no_loop_swallowed(fake_esphome):
    """When called outside any asyncio loop, datagram_received swallows
    the RuntimeError from get_running_loop()."""
    bridge_mod, *_ = fake_esphome
    proto = bridge_mod._UdpForwardProtocol("sat-x", AsyncMock())
    # Not awaited from inside a loop: get_running_loop raises RuntimeError
    proto.datagram_received(b"\x00", ("127.0.0.1", 9999))


# ---------------------------------------------------------------------------
# _handle_start ambient-stream path uses _ensure_udp_listener idempotently
# ---------------------------------------------------------------------------


def test_satellite_id_property_returns_configured_value(fake_esphome):
    bridge_mod, *_ = fake_esphome
    b = bridge_mod.ESPHomeVoiceBridge(
        host="x", port=1, password="", noise_psk="", satellite_id="kitchen-pe",
        on_connection=AsyncMock(), on_frame=AsyncMock(),
    )
    assert b.satellite_id == "kitchen-pe"


@pytest.mark.asyncio
async def test_close_turn_emits_intent_end_when_intent_active(fake_esphome):
    bridge_mod, pkg, _ = fake_esphome
    b = bridge_mod.ESPHomeVoiceBridge(
        host="x", port=1, password="", noise_psk="", satellite_id="s",
        on_connection=AsyncMock(), on_frame=AsyncMock(),
    )
    sent = []
    b._client = MagicMock()  # type: ignore[attr-defined]
    b._client.send_voice_assistant_event.side_effect = lambda et, d: sent.append(et)
    b._intent_phase_active = True  # type: ignore[attr-defined]
    await b._close_turn(reason="r", force_tts_end=False)  # type: ignore[attr-defined]
    assert pkg.VoiceAssistantEventType.VOICE_ASSISTANT_INTENT_END in sent


@pytest.mark.asyncio
async def test_handle_start_re_uses_existing_udp_port(fake_esphome):
    bridge_mod, *_ = fake_esphome
    b = bridge_mod.ESPHomeVoiceBridge(
        host="x", port=1, password="", noise_psk="", satellite_id="s",
        on_connection=AsyncMock(), on_frame=AsyncMock(),
    )
    # Pre-create a UDP listener so _ensure_udp_listener short-circuits.
    await b._ensure_udp_listener()  # type: ignore[attr-defined]
    first_port = b._udp_port  # type: ignore[attr-defined]
    p = await b._handle_start("c1", 0, None, None)  # type: ignore[arg-type]
    assert p == first_port
    if b._udp_transport is not None:  # type: ignore[attr-defined]
        b._udp_transport.close()  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# Configurable UDP port
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_default_udp_port_yields_os_assigned_port(fake_esphome):
    bridge_mod, *_ = fake_esphome
    b = bridge_mod.ESPHomeVoiceBridge(
        host="x", port=1, password="", noise_psk="", satellite_id="s",
        on_connection=AsyncMock(), on_frame=AsyncMock(),
    )
    await b._ensure_udp_listener()  # type: ignore[attr-defined]
    try:
        assert b._udp_port is not None and b._udp_port > 0  # type: ignore[attr-defined]
        assert b._udp_bind_port == 0  # type: ignore[attr-defined]
    finally:
        if b._udp_transport is not None:  # type: ignore[attr-defined]
            b._udp_transport.close()  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_fixed_udp_port_binds_requested_port(fake_esphome):
    import socket as _socket

    bridge_mod, *_ = fake_esphome
    # Ask the OS for a free port, then release it for the bridge.
    with _socket.socket(_socket.AF_INET, _socket.SOCK_DGRAM) as sock:
        sock.bind(("0.0.0.0", 0))
        free_port = int(sock.getsockname()[1])

    b = bridge_mod.ESPHomeVoiceBridge(
        host="x", port=1, udp_port=free_port, password="", noise_psk="", satellite_id="s",
        on_connection=AsyncMock(), on_frame=AsyncMock(),
    )
    await b._ensure_udp_listener()  # type: ignore[attr-defined]
    try:
        assert b._udp_port == free_port  # type: ignore[attr-defined]
    finally:
        if b._udp_transport is not None:  # type: ignore[attr-defined]
            b._udp_transport.close()  # type: ignore[attr-defined]


@pytest.mark.parametrize("bad_port", [-1, 65536, 70000])
def test_out_of_range_udp_port_rejected(fake_esphome, bad_port):
    bridge_mod, *_ = fake_esphome
    with pytest.raises(ValueError, match="udp_port must be an int in 0..65535"):
        bridge_mod.ESPHomeVoiceBridge(
            host="x", port=1, udp_port=bad_port, password="", noise_psk="", satellite_id="s",
            on_connection=AsyncMock(), on_frame=AsyncMock(),
        )


@pytest.mark.asyncio
async def test_bind_failure_on_fixed_port_logs_and_re_raises(fake_esphome, caplog):
    import socket as _socket

    bridge_mod, *_ = fake_esphome
    with _socket.socket(_socket.AF_INET, _socket.SOCK_DGRAM) as sock:
        sock.bind(("0.0.0.0", 0))
        in_use_port = int(sock.getsockname()[1])
        b = bridge_mod.ESPHomeVoiceBridge(
            host="x", port=1, udp_port=in_use_port, password="", noise_psk="", satellite_id="s",
            on_connection=AsyncMock(), on_frame=AsyncMock(),
        )
        with pytest.raises(OSError):
            await b._ensure_udp_listener()  # type: ignore[attr-defined]
        assert f"Failed to bind ESPHome UDP listener on port {in_use_port}" in caplog.text
