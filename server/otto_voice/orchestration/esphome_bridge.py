"""Compatibility bridge for an existing ESPHome Voice PE device.

This is intentionally a *bridge*, not the long-term architecture. It
lets the current Home Assistant / ESPHome "Start Voice Assistant"
button and voice-assistant pipeline drive Otto Voice during migration,
while Otto Voice keeps ownership of AU, agent routing, TTS, and cast
playback.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

from aioesphomeapi import APIClient, ReconnectLogic, VoiceAssistantEventType
from aioesphomeapi.model import ButtonInfo, SwitchInfo, VoiceAssistantAudioSettings

log = logging.getLogger(__name__)


FrameHandler = Callable[[str, bytes], Awaitable[None]]
ConnectionHandler = Callable[[str, bool], Awaitable[None]]


class _UdpForwardProtocol(asyncio.DatagramProtocol):
    def __init__(self, satellite_id: str, on_frame: FrameHandler) -> None:
        self._satellite_id = satellite_id
        self._on_frame = on_frame

    def datagram_received(self, data: bytes, addr) -> None:  # type: ignore[override]
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(self._on_frame(self._satellite_id, bytes(data)))
        except RuntimeError:
            pass


class ESPHomeVoiceBridge:
    """Bridge Voice PE voice-assistant sessions into Otto Voice.

    The ESP device still owns the trigger/start handshake and streams
    microphone audio over UDP, but Otto Voice takes over capture,
    understanding, agent routing, and playback.
    """

    def __init__(
        self,
        *,
        host: str,
        port: int,
        udp_port: int = 0,
        password: str,
        noise_psk: str,
        satellite_id: str,
        on_connection: ConnectionHandler,
        on_frame: FrameHandler,
    ) -> None:
        if not isinstance(udp_port, int) or not 0 <= udp_port <= 65535:
            raise ValueError(f"udp_port must be an int in 0..65535, got {udp_port!r}")
        self._host = host
        self._port = port
        self._udp_bind_port = udp_port
        self._password = password
        self._noise_psk = noise_psk
        self._satellite_id = satellite_id
        self._on_connection = on_connection
        self._on_frame = on_frame

        self._client: APIClient | None = None
        self._reconnect: ReconnectLogic | None = None
        self._udp_transport: asyncio.DatagramTransport | None = None
        self._udp_port: int | None = None
        self._animate_current_turn = False
        self._connected = False
        self._listening_animation_active = False
        self._tts_animation_active = False
        self._intent_phase_active = False
        self._ambient_switch_key: int | None = None
        self._va_button_key: int | None = None

    async def start(self) -> None:
        if self._client is not None:
            return
        self._client = APIClient(
            self._host,
            self._port,
            password=self._password,
            noise_psk=self._noise_psk,
        )
        self._reconnect = ReconnectLogic(
            client=self._client,
            on_connect=self._on_connect,
            on_disconnect=self._on_disconnect,
        )
        await self._ensure_udp_listener()
        await self._reconnect.start()
        log.info(
            "ESPHome bridge enabled for %s:%d (satellite_id=%s, udp_port=%s)",
            self._host,
            self._port,
            self._satellite_id,
            self._udp_port,
        )

    async def stop(self) -> None:
        if self._reconnect is not None:
            await self._reconnect.stop()
            self._reconnect = None
        self._client = None
        if self._udp_transport is not None:
            self._udp_transport.close()
            self._udp_transport = None
            self._udp_port = None

    async def _ensure_udp_listener(self) -> None:
        if self._udp_transport is not None:
            return
        loop = asyncio.get_running_loop()
        try:
            transport, _ = await loop.create_datagram_endpoint(
                lambda: _UdpForwardProtocol(self._satellite_id, self._on_frame),
                local_addr=("0.0.0.0", self._udp_bind_port),
            )
        except OSError as e:
            log.error(
                "Failed to bind ESPHome UDP listener on port %d: %s",
                self._udp_bind_port,
                e,
            )
            raise
        self._udp_transport = transport
        sockname = transport.get_extra_info("sockname")
        self._udp_port = int(sockname[1]) if sockname else None

    async def _on_connect(self) -> None:
        assert self._client is not None
        self._connected = True
        self._ambient_switch_key = None
        self._va_button_key = None
        try:
            entities, _ = await self._client.list_entities_services()
            for entity in entities:
                if isinstance(entity, SwitchInfo) and "ambient" in entity.name.lower() and "record" in entity.name.lower():
                    self._ambient_switch_key = entity.key
                    log.info("Found ambient recording switch %s (key=%d)", entity.name, entity.key)
                elif isinstance(entity, ButtonInfo) and "voice" in entity.name.lower():
                    self._va_button_key = entity.key
                    log.info("Found voice assistant button %s (key=%d)", entity.name, entity.key)
        except Exception as e:
            log.warning("failed to discover ESPHome entities: %s", e)
        await self._on_connection(self._satellite_id, True)
        self._client.subscribe_voice_assistant(
            handle_start=self._handle_start,
            handle_stop=self._handle_stop,
            handle_audio=self._handle_audio,
        )
        await self._ensure_ambient_streaming(reason="connect")
        log.info("ESPHome voice assistant subscribed for satellite %s", self._satellite_id)

    async def _on_disconnect(self, expected: bool) -> None:
        self._animate_current_turn = False
        self._connected = False
        self._listening_animation_active = False
        self._tts_animation_active = False
        self._intent_phase_active = False
        await self._on_connection(self._satellite_id, False)
        log.warning("ESPHome bridge disconnected (expected=%s)", expected)

    @property
    def satellite_id(self) -> str:
        return self._satellite_id

    @property
    def is_connected(self) -> bool:
        return self._connected

    def _send_event(self, event_type: VoiceAssistantEventType, data: dict[str, str] | None = None) -> None:
        if self._client is None:
            return
        try:
            log.info("ESPHome event %s data=%s", event_type, data)
            self._client.send_voice_assistant_event(event_type, data)
        except Exception as e:
            log.warning("failed to send ESPHome voice-assistant event %s: %s", event_type, e)

    async def _ensure_ambient_streaming(self, *, reason: str) -> None:
        if self._client is None:
            return
        if self._ambient_switch_key is not None:
            try:
                log.info("Re-arming ambient stream via switch key=%d reason=%s", self._ambient_switch_key, reason)
                self._client.switch_command(key=self._ambient_switch_key, state=True)
                return
            except Exception as e:
                log.warning("failed to re-arm ambient switch: %s", e)
        if self._va_button_key is not None:
            try:
                log.info("Re-arming voice assistant via button key=%d reason=%s", self._va_button_key, reason)
                self._client.button_command(key=self._va_button_key)
            except Exception as e:
                log.warning("failed to re-arm voice assistant button: %s", e)

    async def _close_turn(self, *, reason: str, force_tts_end: bool = False) -> None:
        if self._listening_animation_active:
            self._send_event(VoiceAssistantEventType.VOICE_ASSISTANT_STT_VAD_END, {})
        if self._intent_phase_active:
            self._send_event(VoiceAssistantEventType.VOICE_ASSISTANT_INTENT_END, {})
        if self._tts_animation_active or force_tts_end:
            self._send_event(VoiceAssistantEventType.VOICE_ASSISTANT_TTS_END, {})
        self._send_event(VoiceAssistantEventType.VOICE_ASSISTANT_RUN_END, {})
        self._animate_current_turn = False
        self._listening_animation_active = False
        self._tts_animation_active = False
        self._intent_phase_active = False
        await asyncio.sleep(0.15)
        await self._ensure_ambient_streaming(reason=reason)

    async def _handle_start(
        self,
        conversation_id: str,
        flags: int,
        audio_settings: VoiceAssistantAudioSettings,
        wake_word_phrase: str | None,
    ) -> int | None:
        await self._ensure_udp_listener()
        self._animate_current_turn = False
        self._listening_animation_active = False
        self._tts_animation_active = False
        assert self._udp_port is not None

        if not wake_word_phrase:
            log.info(
                "ESPHome ambient stream accepted for %s: conversation_id=%s udp_port=%d",
                self._satellite_id,
                conversation_id,
                self._udp_port,
            )
            return self._udp_port

        log.info(
            "Ignoring device-side wake start for %s: conversation_id=%s wake_word=%s udp_port=%d",
            self._satellite_id,
            conversation_id,
            wake_word_phrase or "(none)",
            self._udp_port,
        )
        return self._udp_port

    async def _handle_stop(self, abort: bool) -> None:
        if abort and (
            self._animate_current_turn
            or self._listening_animation_active
            or self._tts_animation_active
            or self._intent_phase_active
        ):
            await self._close_turn(reason=f"stop_abort_{abort}", force_tts_end=True)
        else:
            await self._ensure_ambient_streaming(reason=f"stop_abort_{abort}")
        log.info("ESPHome stop for %s (abort=%s)", self._satellite_id, abort)

    async def _handle_audio(self, audio_data: bytes) -> None:
        # Fallback path if the device sends audio via protobuf instead of UDP.
        await self._on_frame(self._satellite_id, audio_data)

    async def notify_capture_started(self, *, wake_triggered: bool) -> None:
        self._animate_current_turn = wake_triggered
        self._listening_animation_active = False
        self._tts_animation_active = False
        self._intent_phase_active = False
        if not wake_triggered:
            return
        self._send_event(VoiceAssistantEventType.VOICE_ASSISTANT_RUN_START, {})
        self._send_event(VoiceAssistantEventType.VOICE_ASSISTANT_STT_START, {})
        self._send_event(VoiceAssistantEventType.VOICE_ASSISTANT_STT_VAD_START, {})
        self._listening_animation_active = True

    async def notify_processing_started(self) -> None:
        if self._listening_animation_active:
            self._send_event(VoiceAssistantEventType.VOICE_ASSISTANT_STT_VAD_END, {})
            self._listening_animation_active = False
        self._send_event(VoiceAssistantEventType.VOICE_ASSISTANT_STT_END, {"text": "processing..."})
        self._send_event(VoiceAssistantEventType.VOICE_ASSISTANT_INTENT_START, {})
        self._intent_phase_active = True

    async def notify_tts_started(self, text: str) -> None:
        if self._listening_animation_active:
            self._send_event(VoiceAssistantEventType.VOICE_ASSISTANT_STT_VAD_END, {})
            self._listening_animation_active = False
        if self._intent_phase_active:
            self._send_event(VoiceAssistantEventType.VOICE_ASSISTANT_INTENT_END, {})
            self._intent_phase_active = False
        self._send_event(VoiceAssistantEventType.VOICE_ASSISTANT_TTS_START, {"text": text})
        self._tts_animation_active = True

    async def notify_turn_finished(self) -> None:
        await self._close_turn(reason="turn_finished", force_tts_end=True)

    async def notify_turn_error(self, detail: str) -> None:
        await self._close_turn(reason=f"turn_error_{detail[:40]}", force_tts_end=True)

    async def force_idle_reset(self) -> None:
        if self._client is None:
            return
        await self._close_turn(reason="idle_reset", force_tts_end=True)
