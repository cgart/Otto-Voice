"""Otto Voice Server entry point."""
from __future__ import annotations

import asyncio
import logging
import os
import signal
from pathlib import Path

from .capture.wakeword import OpenWakeWordEngine, WakeWordEngine
from .core.api import ControlApi
from .core.config import ConfigStore, RuntimeConfig
from .core.ingest import IngestConfig, IngestServer
from .core.state import RuntimeState, StateMachine
from .media_server import MediaConfig, MediaServer
from .media_server.backends.tts.elevenlabs import ElevenLabsTtsBackend
from .media_server.backends.tts.gemini import GeminiTtsBackend
from .media_server.backends.tts.piper import PiperTtsBackend
from .media_server.playback import ChromecastPlayer
from .orchestration.backends.audio_understanding.gemini import (
    GeminiAudioUnderstandingBackend,
)
from .orchestration.backends.openclaw import OpenClawHttpConnector
from .orchestration.esphome_bridge import ESPHomeVoiceBridge
from .orchestration.orchestrator import Orchestrator


def _build_au_backend(cfg: RuntimeConfig):
    if cfg.audio_understanding.backend == "gemini":
        gem = cfg.audio_understanding.gemini
        if not gem:
            raise ValueError("gemini config missing")
        return GeminiAudioUnderstandingBackend(api_key=gem.api_key, model=gem.model, timeout_ms=20000)
    raise ValueError(f"unknown AU backend {cfg.audio_understanding.backend}")


def _build_tts_backend(cfg: RuntimeConfig):
    match cfg.tts.backend:
        case "elevenlabs":
            el = cfg.tts.elevenlabs
            if not el:
                raise ValueError("elevenlabs config missing")
            return ElevenLabsTtsBackend(api_key=el.api_key, voice_id=el.voice_id)
        case "gemini":
            ge = cfg.tts.gemini
            if not ge:
                raise ValueError("gemini tts config missing")
            return GeminiTtsBackend(api_key=ge.api_key, voice=ge.voice)
        case "piper":
            pi = cfg.tts.piper
            if not pi:
                raise ValueError("piper config missing")
            return PiperTtsBackend(voice_path=pi.voice_path)
    raise ValueError(f"unknown TTS backend {cfg.tts.backend}")


class App:
    def __init__(self) -> None:
        self.state = StateMachine()
        cfg_dir = Path(os.environ.get("OTTO_CONFIG_DIR", "/config"))
        cfg_dir.mkdir(parents=True, exist_ok=True)
        self.config_store = ConfigStore(cfg_dir / "runtime.json")

        ingest_port = int(os.environ.get("OTTO_INGEST_PORT", "8765"))
        control_port = int(os.environ.get("OTTO_CONTROL_PORT", "8766"))
        media_port = int(os.environ.get("OTTO_MEDIA_PORT", "8767"))

        self.media = MediaServer(MediaConfig(port=media_port))
        self.player = ChromecastPlayer()
        self.api = ControlApi(
            host="0.0.0.0",
            port=control_port,
            state=self.state,
            config_store=self.config_store,
            on_bootstrap=self._on_bootstrap,
            on_restart=self._on_restart,
            on_test_announcement=self._on_test_announcement,
        )

        async def _frame(sat_id: str, pcm16: bytes) -> None:
            if self._orch is not None:
                await self._orch.on_audio_frame(sat_id, pcm16)

        async def _conn(sat_id: str, connected: bool) -> None:
            if self._orch is not None:
                await self._orch.on_satellite_connection(sat_id, connected)

        self.ingest = IngestServer(
            IngestConfig(port=ingest_port),
            on_frame=_frame,
            on_connection=_conn,
        )

        esphome_host = os.environ.get("OTTO_ESPHOME_HOST", "").strip()
        self._bridge: ESPHomeVoiceBridge | None = None
        if esphome_host:
            async def _bridge_start_capture(sat_id: str) -> bool:
                if self._orch is None:
                    return False
                return await self._orch.start_capture(sat_id)

            self._bridge = ESPHomeVoiceBridge(
                host=esphome_host,
                port=int(os.environ.get("OTTO_ESPHOME_PORT", "6053")),
                password=os.environ.get("OTTO_ESPHOME_PASSWORD", ""),
                noise_psk=os.environ.get("OTTO_ESPHOME_NOISE_PSK", ""),
                satellite_id=os.environ.get("OTTO_ESPHOME_SATELLITE_ID", "otto_ai_assistant"),
                on_connection=_conn,
                on_frame=_frame,
                on_start_capture=_bridge_start_capture,
            )

        self._orch: Orchestrator | None = None
        self._orch_task: asyncio.Task | None = None
        self._stop = asyncio.Event()

    # --- bootstrap / lifecycle ----------------------------------------

    async def _on_bootstrap(self, cfg: RuntimeConfig) -> None:
        missing = cfg.required_secrets()
        degraded = bool(missing)
        try:
            au = _build_au_backend(cfg)
            tts = _build_tts_backend(cfg)
            openclaw = OpenClawHttpConnector(
                base_url=cfg.openclaw.base_url,
                gateway_token=cfg.openclaw.gateway_token,
                agent_target=cfg.openclaw.agent_target,
                message_channel=cfg.openclaw.message_channel,
                backend_model_override=cfg.openclaw.backend_model_override,
                conversation_enabled=cfg.conversation.enabled,
                gateway_provider=cfg.openclaw.gateway_provider,
            )
        except Exception as e:
            self.state.set_configured(False, degraded=True)
            self.state.transition(RuntimeState.UNCONFIGURED, reason=str(e))
            return

        def wake_factory(satellite_id: str) -> WakeWordEngine:
            return OpenWakeWordEngine(
                satellite_id=satellite_id,
                model_path=cfg.wakeword.model_path,
                phrase_id=cfg.wakeword.phrase_id,
                confidence_threshold=cfg.wakeword.confidence_threshold,
            )

        self._orch = Orchestrator(
            state=self.state,
            config=cfg,
            wake_engine_factory=wake_factory,
            au_backend=au,
            openclaw=openclaw,
            tts=tts,
            media=self.media,
            player=self.player,
            signal_sink=self._bridge,
            conversation_broadcaster=self.api.broadcast_conversation,
        )
        self.state.set_selected_backends(
            audio_understanding=cfg.audio_understanding.backend,
            tts=cfg.tts.backend,
        )
        self.state.set_output_device(cfg.playback.default_device)
        self.state.set_volume_profile(cfg.playback.default_profile)
        self.state.set_configured(True, degraded=degraded)
        if self.state.state == RuntimeState.UNCONFIGURED:
            self.state.transition(RuntimeState.IDLE)
        if self._orch_task is None or self._orch_task.done():
            self._orch_task = asyncio.create_task(self._orch.run())
        if self._bridge is not None and self._bridge.is_connected:
            await self._orch.on_satellite_connection(self._bridge.satellite_id, True)

    async def _on_restart(self) -> None:
        # Soft restart: re-apply persisted config if present.
        cfg = self.config_store.load()
        if cfg is not None:
            await self._on_bootstrap(cfg)

    async def _on_test_announcement(self, text: str) -> None:
        if self._orch is None:
            return
        # Direct path: synth + play, bypassing AU + OpenClaw.
        from .media_server.backends.tts import TtsRequest
        try:
            tts = await self._orch._tts.synthesize(  # type: ignore[reportPrivateUsage]
                TtsRequest(text=text)
            )
        except Exception:
            return
        url = self.media.publish(tts.audio, tts.mime)
        snap = self.state.snapshot()
        device = snap.output_device
        if not device:
            return
        from .core.profiles import get_profile

        profile = get_profile(snap.volume_profile)
        await self.player.play(device, url, content_type=tts.mime, volume=profile.volume)

    # --- orchestration ------------------------------------------------

    async def run(self) -> None:
        await self.media.start()
        await self.api.start()
        if self._bridge is not None:
            await self._bridge.start()
        # Try to load persisted config; if present, transition to IDLE.
        cfg = self.config_store.load()
        if cfg is not None:
            await self._on_bootstrap(cfg)
        ingest_task = asyncio.create_task(self.ingest.serve())

        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, self._stop.set)
            except NotImplementedError:  # pragma: no cover
                pass

        await self._stop.wait()
        self.ingest.stop()
        await ingest_task
        if self._bridge is not None:
            await self._bridge.stop()
        await self.media.stop()
        await self.api.stop()
        if self._orch_task:
            self._orch_task.cancel()


def main() -> None:
    log_level = os.environ.get("OTTO_LOG_LEVEL", "INFO").upper()
    logging.basicConfig(
        level=log_level,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    asyncio.run(App().run())


if __name__ == "__main__":  # pragma: no cover
    main()
