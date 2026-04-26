"""Compatibility bridge for an existing ESPHome Voice PE device.

This is intentionally a *bridge*, not the long-term architecture. It
lets the current Home Assistant / ESPHome "Start Voice Assistant"
button and voice-assistant pipeline drive Otto Voice during migration,
while Otto Voice keeps ownership of AU, OpenClaw routing, TTS, and cast
playback.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

from aioesphomeapi import APIClient, ReconnectLogic
from aioesphomeapi.model import VoiceAssistantAudioSettings

log = logging.getLogger(__name__)


FrameHandler = Callable[[str, bytes], Awaitable[None]]
ConnectionHandler = Callable[[str, bool], Awaitable[None]]
CaptureStartHandler = Callable[[str], Awaitable[bool]]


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
    understanding, OpenClaw routing, and playback.
    """

    def __init__(
        self,
        *,
        host: str,
        port: int,
        password: str,
        noise_psk: str,
        satellite_id: str,
        on_connection: ConnectionHandler,
        on_frame: FrameHandler,
        on_start_capture: CaptureStartHandler,
    ) -> None:
        self._host = host
        self._port = port
        self._password = password
        self._noise_psk = noise_psk
        self._satellite_id = satellite_id
        self._on_connection = on_connection
        self._on_frame = on_frame
        self._on_start_capture = on_start_capture

        self._client: APIClient | None = None
        self._reconnect: ReconnectLogic | None = None
        self._udp_transport: asyncio.DatagramTransport | None = None
        self._udp_port: int | None = None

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
        transport, _ = await loop.create_datagram_endpoint(
            lambda: _UdpForwardProtocol(self._satellite_id, self._on_frame),
            local_addr=("0.0.0.0", 0),
        )
        self._udp_transport = transport
        sockname = transport.get_extra_info("sockname")
        self._udp_port = int(sockname[1]) if sockname else None

    async def _on_connect(self) -> None:
        assert self._client is not None
        await self._on_connection(self._satellite_id, True)
        self._client.subscribe_voice_assistant(
            handle_start=self._handle_start,
            handle_stop=self._handle_stop,
            handle_audio=self._handle_audio,
        )
        log.info("ESPHome voice assistant subscribed for satellite %s", self._satellite_id)

    async def _on_disconnect(self, expected: bool) -> None:
        await self._on_connection(self._satellite_id, False)
        log.warning("ESPHome bridge disconnected (expected=%s)", expected)

    async def _handle_start(
        self,
        conversation_id: str,
        flags: int,
        audio_settings: VoiceAssistantAudioSettings,
        wake_word_phrase: str | None,
    ) -> int | None:
        await self._ensure_udp_listener()
        started = await self._on_start_capture(self._satellite_id)
        if not started:
            log.warning(
                "Ignoring ESPHome start for %s (state busy or muted). conversation_id=%s wake_word=%s",
                self._satellite_id,
                conversation_id,
                wake_word_phrase,
            )
            return None
        assert self._udp_port is not None
        log.info(
            "ESPHome start accepted for %s: conversation_id=%s wake_word=%s udp_port=%d",
            self._satellite_id,
            conversation_id,
            wake_word_phrase or "(none)",
            self._udp_port,
        )
        return self._udp_port

    async def _handle_stop(self, abort: bool) -> None:
        log.info("ESPHome stop for %s (abort=%s)", self._satellite_id, abort)

    async def _handle_audio(self, audio_data: bytes) -> None:
        # Fallback path if the device sends audio via protobuf instead of UDP.
        await self._on_frame(self._satellite_id, audio_data)
