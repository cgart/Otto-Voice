"""Unit tests for the ESPHome Voice PE compatibility bridge.

The bridge is a v1 migration aid (architecture.md §2 #19). It must
mirror Otto Voice's turn lifecycle back to the device as ESPHome
voice_assistant events so the LED phases match what the user hears.

These tests use a stub APIClient to capture every voice-assistant
event the bridge would have emitted. We do NOT spin up a real
ESPHome connection — that's an integration concern.
"""
from __future__ import annotations

import asyncio
from typing import Any

import pytest
from aioesphomeapi import VoiceAssistantEventType

from otto_voice.orchestration.esphome_bridge import ESPHomeVoiceBridge


class _StubClient:
    """Records every voice-assistant event + ambient/button command."""

    def __init__(self) -> None:
        self.events: list[tuple[VoiceAssistantEventType, dict[str, str] | None]] = []
        self.switch_calls: list[tuple[int, bool]] = []
        self.button_calls: list[int] = []

    def send_voice_assistant_event(
        self, event_type: VoiceAssistantEventType, data: dict[str, str] | None
    ) -> None:
        self.events.append((event_type, data))

    def switch_command(self, *, key: int, state: bool) -> None:
        self.switch_calls.append((key, state))

    def button_command(self, *, key: int) -> None:
        self.button_calls.append(key)


def _make_bridge() -> tuple[ESPHomeVoiceBridge, _StubClient, dict[str, Any]]:
    started: list[str] = []
    connections: list[tuple[str, bool]] = []
    frames: list[tuple[str, bytes]] = []

    async def on_connection(sat_id: str, connected: bool) -> None:
        connections.append((sat_id, connected))

    async def on_frame(sat_id: str, pcm: bytes) -> None:
        frames.append((sat_id, pcm))

    async def on_start_capture(sat_id: str) -> bool:
        started.append(sat_id)
        return True

    bridge = ESPHomeVoiceBridge(
        host="127.0.0.1",
        port=6053,
        password="",
        noise_psk="",
        satellite_id="sat1",
        on_connection=on_connection,
        on_frame=on_frame,
        on_start_capture=on_start_capture,
    )
    stub = _StubClient()
    bridge._client = stub  # type: ignore[attr-defined]
    state = {"started": started, "connections": connections, "frames": frames}
    return bridge, stub, state


# --- ambient & wake-start admission ----------------------------------------


@pytest.mark.asyncio
async def test_ambient_start_returns_udp_port_and_does_not_capture():
    bridge, _, state = _make_bridge()
    try:
        port = await bridge._handle_start("conv1", 0, None, None)  # type: ignore[arg-type]
        assert isinstance(port, int) and port > 0
        # Ambient stream must NOT trigger an Otto-side capture.
        assert state["started"] == []
    finally:
        await bridge.stop()


@pytest.mark.asyncio
async def test_device_side_wake_start_is_ignored():
    bridge, _, state = _make_bridge()
    try:
        port = await bridge._handle_start("conv1", 0, None, "ok nabu")  # type: ignore[arg-type]
        assert isinstance(port, int)
        # Device-side wake decisions never authoritatively start an Otto turn.
        assert state["started"] == []
    finally:
        await bridge.stop()


# --- LED-phase events the orchestrator drives ------------------------------


def _types(stub: _StubClient) -> list[VoiceAssistantEventType]:
    return [t for t, _ in stub.events]


@pytest.mark.asyncio
async def test_capture_started_wake_triggered_emits_run_stt_vad_start():
    bridge, stub, _ = _make_bridge()
    await bridge.notify_capture_started(wake_triggered=True)
    assert _types(stub) == [
        VoiceAssistantEventType.VOICE_ASSISTANT_RUN_START,
        VoiceAssistantEventType.VOICE_ASSISTANT_STT_START,
        VoiceAssistantEventType.VOICE_ASSISTANT_STT_VAD_START,
    ]


@pytest.mark.asyncio
async def test_capture_started_non_wake_triggered_emits_no_listening_events():
    bridge, stub, _ = _make_bridge()
    await bridge.notify_capture_started(wake_triggered=False)
    # Bridge mode (HA button / ambient) is a quiet capture: no listening LEDs.
    assert stub.events == []


@pytest.mark.asyncio
async def test_processing_started_ends_listening_and_starts_intent():
    bridge, stub, _ = _make_bridge()
    await bridge.notify_capture_started(wake_triggered=True)
    stub.events.clear()
    await bridge.notify_processing_started()
    types = _types(stub)
    # Listening must be torn down BEFORE the intent phase begins.
    assert VoiceAssistantEventType.VOICE_ASSISTANT_STT_VAD_END in types
    assert VoiceAssistantEventType.VOICE_ASSISTANT_STT_END in types
    assert VoiceAssistantEventType.VOICE_ASSISTANT_INTENT_START in types
    assert types.index(VoiceAssistantEventType.VOICE_ASSISTANT_STT_VAD_END) < types.index(
        VoiceAssistantEventType.VOICE_ASSISTANT_INTENT_START
    )


@pytest.mark.asyncio
async def test_tts_started_ends_intent_and_emits_tts_start_with_text():
    bridge, stub, _ = _make_bridge()
    await bridge.notify_capture_started(wake_triggered=True)
    await bridge.notify_processing_started()
    stub.events.clear()
    await bridge.notify_tts_started("hello there")
    types = _types(stub)
    assert VoiceAssistantEventType.VOICE_ASSISTANT_INTENT_END in types
    assert VoiceAssistantEventType.VOICE_ASSISTANT_TTS_START in types
    # The reply text is forwarded so the device can show it / log it.
    payload = next(d for t, d in stub.events if t == VoiceAssistantEventType.VOICE_ASSISTANT_TTS_START)
    assert payload == {"text": "hello there"}


@pytest.mark.asyncio
async def test_turn_finished_emits_run_end_and_re_arms_ambient():
    bridge, stub, _ = _make_bridge()
    bridge._ambient_switch_key = 99  # type: ignore[attr-defined]
    await bridge.notify_capture_started(wake_triggered=True)
    await bridge.notify_tts_started("hi")
    stub.events.clear()
    await bridge.notify_turn_finished()
    assert VoiceAssistantEventType.VOICE_ASSISTANT_TTS_END in _types(stub)
    assert VoiceAssistantEventType.VOICE_ASSISTANT_RUN_END in _types(stub)
    # Bridge always re-arms ambient streaming after a turn completes —
    # without this, the Voice PE goes silent.
    assert stub.switch_calls == [(99, True)]


@pytest.mark.asyncio
async def test_turn_error_closes_turn_and_re_arms():
    bridge, stub, _ = _make_bridge()
    bridge._ambient_switch_key = 7  # type: ignore[attr-defined]
    await bridge.notify_capture_started(wake_triggered=True)
    stub.events.clear()
    await bridge.notify_turn_error("au_error:TIMEOUT")
    assert VoiceAssistantEventType.VOICE_ASSISTANT_RUN_END in _types(stub)
    assert stub.switch_calls == [(7, True)]


@pytest.mark.asyncio
async def test_force_idle_reset_closes_turn_and_re_arms():
    bridge, stub, _ = _make_bridge()
    bridge._ambient_switch_key = 5  # type: ignore[attr-defined]
    # No ongoing turn; force_idle_reset must still emit RUN_END for safety.
    await bridge.force_idle_reset()
    assert VoiceAssistantEventType.VOICE_ASSISTANT_RUN_END in _types(stub)
    assert stub.switch_calls == [(5, True)]


# --- ambient re-arm fallback to button when no switch was discovered --------


@pytest.mark.asyncio
async def test_re_arm_falls_back_to_va_button_when_no_switch():
    bridge, stub, _ = _make_bridge()
    bridge._ambient_switch_key = None  # type: ignore[attr-defined]
    bridge._va_button_key = 42  # type: ignore[attr-defined]
    await bridge.notify_turn_finished()
    assert stub.switch_calls == []
    assert stub.button_calls == [42]


# --- audio frame fallback path ---------------------------------------------


@pytest.mark.asyncio
async def test_protobuf_audio_path_forwards_to_on_frame():
    bridge, _, state = _make_bridge()
    await bridge._handle_audio(b"\x01\x02\x03\x04")
    assert state["frames"] == [("sat1", b"\x01\x02\x03\x04")]


# --- disconnect resets bridge state ----------------------------------------


@pytest.mark.asyncio
async def test_disconnect_resets_animation_flags_and_notifies():
    bridge, _, state = _make_bridge()
    bridge._listening_animation_active = True  # type: ignore[attr-defined]
    bridge._tts_animation_active = True  # type: ignore[attr-defined]
    bridge._intent_phase_active = True  # type: ignore[attr-defined]
    bridge._connected = True  # type: ignore[attr-defined]
    await bridge._on_disconnect(expected=True)
    assert bridge.is_connected is False
    assert state["connections"] == [("sat1", False)]
