"""Otto Voice Server entry point."""
from __future__ import annotations

import asyncio
import logging
import os
import signal
import ssl
from pathlib import Path

from .capture.wakeword import OpenWakeWordEngine, WakeWordEngine
from .core.api import ControlApi
from .core.config import (
    ConfigStore,
    EsphomeBridgeConfig,
    PiperTtsConfig,
    RuntimeConfig,
)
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
from .orchestration.backends.gateway import GatewayHttpConnector, VoiceMemory
from .orchestration.backends.home_agent import HomeAgentConnector
from .orchestration.esphome_bridge import ESPHomeVoiceBridge
from .orchestration.orchestrator import Orchestrator
from .webadmin import LogRingBuffer, WebAdminServer, install_log_capture


def _build_au_backend(cfg: RuntimeConfig):
    """Return the configured AU backend, or None when it is unusable.

    A missing section or empty API key degrades the server instead of
    leaving it UNCONFIGURED; the orchestrator refuses the AU stage
    until a reload supplies the secret (architecture §7).
    """
    gem = cfg.audio_understanding.gemini
    if not gem or not gem.api_key:
        return None
    return GeminiAudioUnderstandingBackend(
        api_key=gem.api_key, model=gem.model, prompt=gem.prompt, timeout_ms=gem.timeout_ms
    )


def _build_home_agent(cfg: RuntimeConfig) -> HomeAgentConnector | None:
    """Return the configured home-agent connector, or None when disabled.

    The bearer key comes ONLY from the OTTO_HOME_AGENT_KEY environment
    variable. If home routing is enabled but the base URL or key is
    missing, log one warning and behave as disabled.
    """
    hr = cfg.home_routing
    if not hr.enabled:
        return None
    key = os.environ.get("OTTO_HOME_AGENT_KEY", "").strip()
    if not hr.base_url or not key:
        logging.getLogger(__name__).warning(
            "home routing enabled but base_url or OTTO_HOME_AGENT_KEY missing; disabled"
        )
        return None
    return HomeAgentConnector(
        base_url=hr.base_url,
        api_key=key,
        model=hr.model,
        timeout_ms=hr.timeout_ms,
        session_prefix=hr.session_prefix,
        session_idle_s=hr.session_idle_s,
        persona=hr.persona,
        pass_token=hr.pass_token,
        conversation_enabled=cfg.conversation.enabled,
    )


def _build_tts_backend(cfg: RuntimeConfig):
    """Return the configured TTS backend, or None when it is unusable."""
    match cfg.tts.backend:
        case "elevenlabs":
            el = cfg.tts.elevenlabs
            if not el or not el.api_key:
                return None
            return ElevenLabsTtsBackend(api_key=el.api_key, voice_id=el.voice_id)
        case "gemini":
            ge = cfg.tts.gemini
            if not ge or not ge.api_key:
                return None
            return GeminiTtsBackend(api_key=ge.api_key, voice=ge.voice)
        case "piper":
            pi = cfg.tts.piper or PiperTtsConfig()
            return PiperTtsBackend(voice_path=pi.voice_path)
    return None  # unreachable: backend is a validated Literal


class App:
    def __init__(self) -> None:
        self.state = StateMachine()
        cfg_dir = Path(os.environ.get("OTTO_CONFIG_DIR", "/config"))
        cfg_dir.mkdir(parents=True, exist_ok=True)
        self.config_store = ConfigStore(cfg_dir / "runtime.json")

        ingest_port = int(os.environ.get("OTTO_INGEST_PORT", "8765"))
        control_port = int(os.environ.get("OTTO_CONTROL_PORT", "8766"))
        media_port = int(os.environ.get("OTTO_MEDIA_PORT", "8767"))
        webadmin_port = int(os.environ.get("OTTO_WEBADMIN_PORT", "8768"))

        # In-memory log capture feeding the Control Web Console. Installed
        # on the root logger so every subsystem's records are collected;
        # idempotent across App rebuilds (see install_log_capture).
        self.log_buffer = LogRingBuffer(
            capacity=int(os.environ.get("OTTO_LOG_BUFFER_SIZE", "2000"))
        )
        install_log_capture(self.log_buffer)

        advertise = os.environ.get("OTTO_ADVERTISE_ADDRESS", "").strip() or None
        self.media = MediaServer(
            MediaConfig(port=media_port, advertise_address=advertise)
        )
        self.player = ChromecastPlayer()
        self.api = ControlApi(
            host="0.0.0.0",
            port=control_port,
            state=self.state,
            config_store=self.config_store,
            on_bootstrap=self._on_bootstrap,
            on_restart=self._on_restart,
            on_test_announcement=self._on_test_announcement,
            on_test_turn=self._on_test_turn,
        )
        # Control Web Console: same callbacks as the HA control API, plus
        # log visibility and arbitrary-parameter switching. Independent
        # surface on its own port (architecture §1, component #22).
        self.webadmin = WebAdminServer(
            host="0.0.0.0",
            port=webadmin_port,
            state=self.state,
            config_store=self.config_store,
            log_buffer=self.log_buffer,
            on_reload=self._on_bootstrap,
            on_restart=self._on_restart,
            on_test_announcement=self._on_test_announcement,
            on_test_turn=self._on_test_turn,
            extra_status=self._extra_status,
            on_mic_start=self._mic_start,
            on_mic_frame=self._mic_frame,
            on_mic_stop=self._mic_stop,
            on_hermes_sessions=self._hermes_sessions,
            on_effective_prompt=self._effective_prompt_preview,
            ssl_context=self._build_webadmin_ssl(cfg_dir),
        )

        self.ingest = IngestServer(
            IngestConfig(port=ingest_port),
            on_frame=self._satellite_frame,
            on_connection=self._satellite_conn,
        )

        esphome_host = os.environ.get("OTTO_ESPHOME_HOST", "").strip()
        esphome_udp_port = int(os.environ.get("OTTO_ESPHOME_UDP_PORT", "0"))
        self._bridge: ESPHomeVoiceBridge | None = None
        # Set once the bridge is (re)built from config so reloads that don't
        # touch the esphome section don't bounce the connection.
        self._bridge_settings: tuple | None = None
        if esphome_host:
            self._bridge = ESPHomeVoiceBridge(
                host=esphome_host,
                port=int(os.environ.get("OTTO_ESPHOME_PORT", "6053")),
                udp_port=esphome_udp_port,
                password=os.environ.get("OTTO_ESPHOME_PASSWORD", ""),
                noise_psk=os.environ.get("OTTO_ESPHOME_NOISE_PSK", ""),
                satellite_id=os.environ.get("OTTO_ESPHOME_SATELLITE_ID", "otto_ai_assistant"),
                mdns_timeout_s=float(
                    os.environ.get("OTTO_ESPHOME_MDNS_TIMEOUT_S", "3")
                ),
                on_connection=self._satellite_conn,
                on_frame=self._satellite_frame,
            )

        self._orch: Orchestrator | None = None
        # Recent voice exchanges (ORCH-R6C) live as long as the process, not
        # the connector: every reload rebuilds the connector, and a settings
        # change in the console must not wipe the conversation (ORCH-R6D).
        self._voice_memory = VoiceMemory()
        self._orch_task: asyncio.Task | None = None
        self._discover_task: asyncio.Task | None = None
        self.discover_interval_seconds: float = 30.0
        self._stop = asyncio.Event()

    # --- satellite audio callbacks (ingest + ESPHome bridge) ----------

    async def _satellite_frame(self, sat_id: str, pcm16: bytes) -> None:
        if self._orch is not None:
            await self._orch.on_audio_frame(sat_id, pcm16)

    async def _satellite_conn(self, sat_id: str, connected: bool) -> None:
        if self._orch is not None:
            await self._orch.on_satellite_connection(sat_id, connected)

    async def _apply_esphome_bridge(self, ec: EsphomeBridgeConfig) -> None:
        """(Re)build the ESPHome Voice PE bridge from config (CORE-R87).

        Called on every bootstrap/reload. An empty `host` leaves any
        existing (e.g. env-configured) bridge untouched. A non-empty `host`
        activates runtime configuration, with unset fields falling back to
        the environment: when the effective settings change it stops the
        current bridge and starts a new one; identical settings are a no-op,
        so reloads that don't touch the esphome section never bounce the
        connection.
        """
        if not ec.host.strip():
            return
        # Resolve each field independently.  In particular, an HA form that
        # supplies only a host must not erase secrets or the fixed UDP port
        # configured through the environment.  model_fields_set distinguishes
        # an explicitly supplied numeric value from a model default; empty
        # strings and udp_port=0 are explicit "use the environment" sentinels.
        fields_set = ec.model_fields_set
        port = (
            ec.port
            if "port" in fields_set
            else int(os.environ.get("OTTO_ESPHOME_PORT") or "6053")
        )
        udp_port = ec.udp_port or int(os.environ.get("OTTO_ESPHOME_UDP_PORT") or "0")
        password = ec.password or os.environ.get("OTTO_ESPHOME_PASSWORD", "")
        noise_psk = ec.noise_psk or os.environ.get("OTTO_ESPHOME_NOISE_PSK", "")
        satellite_id = (
            ec.satellite_id
            if "satellite_id" in fields_set and ec.satellite_id
            else os.environ.get("OTTO_ESPHOME_SATELLITE_ID") or "otto_ai_assistant"
        )
        mdns_timeout_s = (
            ec.mdns_timeout_s
            if "mdns_timeout_s" in fields_set
            else float(os.environ.get("OTTO_ESPHOME_MDNS_TIMEOUT_S") or "3")
        )
        desired = (
            ec.host.strip(),
            port,
            udp_port,
            password,
            noise_psk,
            satellite_id,
            mdns_timeout_s,
        )
        if desired == self._bridge_settings:
            return
        if self._bridge is not None:
            await self._bridge.stop()
        self._bridge_settings = desired
        self._bridge = ESPHomeVoiceBridge(
            host=desired[0],
            port=desired[1],
            udp_port=desired[2],
            password=desired[3],
            noise_psk=desired[4],
            satellite_id=desired[5],
            mdns_timeout_s=desired[6],
            on_connection=self._satellite_conn,
            on_frame=self._satellite_frame,
        )
        await self._bridge.start()

    # --- bootstrap / lifecycle ----------------------------------------

    async def _on_bootstrap(self, cfg: RuntimeConfig) -> None:
        missing = cfg.required_secrets()
        # (Re)build the ESPHome Voice PE bridge from config before the
        # orchestrator is constructed, so it picks up the current bridge as
        # its signal sink (CORE-R87).
        await self._apply_esphome_bridge(cfg.esphome)
        # Unusable backends degrade the server instead of leaving it
        # UNCONFIGURED; the orchestrator refuses the affected stage
        # until a reload supplies the missing piece (architecture §7).
        au = _build_au_backend(cfg)
        home_agent = _build_home_agent(cfg)
        tts = _build_tts_backend(cfg)
        degraded = bool(missing) or au is None or tts is None
        gateway = GatewayHttpConnector(
            base_url=cfg.gateway.base_url,
            gateway_token=cfg.gateway.gateway_token,
            agent_target=cfg.gateway.agent_target,
            message_channel=cfg.gateway.message_channel,
            backend_model_override=cfg.gateway.backend_model_override,
            conversation_enabled=cfg.conversation.enabled,
            gateway_provider=cfg.gateway.gateway_provider,
            timeout_ms=cfg.gateway.timeout_ms,
            hermes_session_id=cfg.gateway.hermes_session_id,
            hermes_session_title=cfg.gateway.hermes_session_title,
            hermes_session_source=cfg.gateway.hermes_session_source,
            hermes_context_messages=cfg.gateway.hermes_context_messages,
            voice_memory=self._voice_memory,
        )

        def wake_factory(satellite_id: str) -> WakeWordEngine:
            return OpenWakeWordEngine(
                satellite_id=satellite_id,
                model_path=cfg.wakeword.model_path,
                phrase_id=cfg.wakeword.phrase_id,
                confidence_threshold=cfg.wakeword.confidence_threshold,
            )

        # Volume-profile selector: automatic (room-loudness driven) when
        # auto_volume is enabled, else manual (operator's runtime choice).
        from .capture.loudness import LoudnessMonitor
        from .core.profiles import AutoProfileSelector, ManualProfileSelector

        profile_selector = (
            AutoProfileSelector()
            if cfg.playback.auto_volume.enabled
            else ManualProfileSelector()
        )
        loudness_monitor = LoudnessMonitor(
            measure_interval_seconds=cfg.playback.auto_volume.measure_interval_seconds,
            report_interval_seconds=cfg.playback.auto_volume.report_interval_seconds,
        )

        self._orch = Orchestrator(
            state=self.state,
            config=cfg,
            wake_engine_factory=wake_factory,
            au_backend=au,
            gateway=gateway,
            tts=tts,
            media=self.media,
            player=self.player,
            profile_selector=profile_selector,
            loudness_monitor=loudness_monitor,
            signal_sink=self._bridge,
            conversation_broadcaster=self.api.broadcast_conversation,
            event_broadcaster=self.api.broadcast_event,
            home_agent=home_agent,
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
        # Each bootstrap builds a fresh Orchestrator, so the wake-event
        # consumer task must be replaced too — the old task would keep
        # draining the previous orchestrator's queue while frames feed
        # the new one, silently breaking wake handling after a reload.
        if self._orch_task is not None and not self._orch_task.done():
            self._orch_task.cancel()
        self._orch_task = asyncio.create_task(self._orch.run())
        if self._bridge is not None and self._bridge.is_connected:
            await self._orch.on_satellite_connection(self._bridge.satellite_id, True)

    async def _on_restart(self) -> None:
        """Soft restart: recover state, then re-apply persisted config.

        `/control/restart` is the recovery hatch for a wedged server
        (CORE-R75), so the state machine is force-reset out of any
        mid-turn state before the config is re-applied.
        """
        if self._orch_task is not None and not self._orch_task.done():
            self._orch_task.cancel()
        self.state.force_idle()
        cfg = self.config_store.load()
        if cfg is not None:
            await self._on_bootstrap(cfg)

    async def _discover_loop(self) -> None:
        """Periodic cast-device rescan feeding `/state.discovered_devices`.

        HA's `select.output_device` options come from this list (see
        `docs/contracts/ha-integration.md`).
        """
        while True:
            try:
                names = await self.player.list_devices()
                self.state.set_discovered_devices(names)
            except Exception as e:  # CancelledError is BaseException — not caught
                logging.getLogger(__name__).warning("cast discovery failed: %s", e)
            await asyncio.sleep(self.discover_interval_seconds)

    def _build_webadmin_ssl(self, cfg_dir: Path) -> ssl.SSLContext | None:
        """Build the console's TLS context when `OTTO_WEBADMIN_TLS=1`.

        Serving over HTTPS makes the browser treat the console as a
        secure context, which is required for the microphone injection on
        a LAN IP. A self-signed cert/key is generated under the config
        dir on first use (drop your own `webadmin-cert.pem` /
        `webadmin-key.pem` there to use a real certificate instead).
        """
        if os.environ.get("OTTO_WEBADMIN_TLS", "0") != "1":
            return None
        from .webadmin import build_ssl_context, ensure_self_signed_cert

        cert = cfg_dir / "webadmin-cert.pem"
        key = cfg_dir / "webadmin-key.pem"
        ensure_self_signed_cert(cert, key)
        return build_ssl_context(cert, key)

    # Console microphone injection: stream browser mic audio into the
    # pipeline as if a wake word had fired ("console-mic" satellite).
    _MIC_SATELLITE = "console-mic"

    async def _mic_start(self, force: bool = False, wake: bool = False) -> bool:
        if self._orch is None:
            return False
        if wake:
            # Wake-word mode: stream through real wake detection (the full
            # external-device path) instead of capturing immediately. The
            # user must say the wake phrase; a hit drives the whole pipeline.
            return await self._orch.start_wake_stream(self._MIC_SATELLITE)
        return await self._orch.start_capture(self._MIC_SATELLITE, force=force)

    async def _mic_frame(self, pcm16: bytes) -> None:
        if self._orch is not None:
            await self._orch.on_audio_frame(self._MIC_SATELLITE, pcm16)

    async def _mic_stop(self) -> None:
        if self._orch is not None:
            await self._orch.end_capture(self._MIC_SATELLITE)
            # Drop the mic's rolling buffer so the next session starts
            # clean (no stale pre-roll from the previous utterance).
            self._orch.drop_satellite(self._MIC_SATELLITE)

    def _extra_status(self) -> dict:
        """Extra status fields merged into the Control Web Console state
        payload.

        - `ha_connected`: whether the control API currently holds a live
          `/events` client (Home Assistant's coordinator).
        - `cast_available`: whether the selected output device appeared in
          the most recent cast-discovery scan (`_discover_loop`, every
          `discover_interval_seconds`). This reuses the ongoing
          pychromecast discovery as a reachability signal — no extra
          per-device probe.
        """
        snap = self.state.snapshot()
        device = snap.output_device
        return {
            "ha_connected": self.api.is_ha_connected,
            "cast_available": bool(device) and device in snap.discovered_devices,
        }

    async def _on_test_announcement(self, text: str) -> None:
        if self._orch is None:
            return
        # Direct path: synth + play, bypassing AU + agent gateway.
        from .media_server.backends.tts import TtsRequest
        from .media_server._pad import pad_mp3_clip
        try:
            tts = await self._orch._tts.synthesize(  # type: ignore[reportPrivateUsage]
                TtsRequest(text=text)
            )
        except Exception:
            return
        tts_audio, tts_expected_ms = await pad_mp3_clip(
            tts.audio, self._orch._config.playback.min_clip_ms  # type: ignore[reportPrivateUsage]
        )
        url = self.media.publish(tts_audio, tts.mime)
        snap = self.state.snapshot()
        device = snap.output_device
        if not device:
            return
        from .core.profiles import get_profile

        get_profile(snap.volume_profile)  # validate the name
        volume = self._orch._config.playback.profile_volumes.volume_for(  # type: ignore[reportPrivateUsage]
            snap.volume_profile
        )
        await self.player.play(device, url, content_type=tts.mime, volume=volume, expected_ms=tts_expected_ms)

    async def _on_test_turn(self, text: str, template: str | None = None) -> dict:
        """Text test turn (CORE-R86): inject a simulated speech-detection
        result and run it through the real state machine.

        The typed `text` is substituted into the detection-format
        `template` (default `DEFAULT_TEST_TEMPLATE`) to build the JSON the
        audio-understanding stage would have produced, which is parsed and
        handed to `Orchestrator.inject_understanding`. The turn then
        drives the same `IDLE→…→PROCESSING→RESPONDING→COOLDOWN→IDLE` path
        as a real voice turn (gateway → TTS → cast), only wake/capture/AU
        are bypassed.

        Returns `{"accepted": bool, "detail": str}`: `accepted` is False
        when the server is not configured (`not_configured`), the
        rendered template fails `AudioUnderstanding` validation
        (`invalid_template:*`), or a turn is already in flight (`busy`).
        """
        if self._orch is None:
            return {"accepted": False, "detail": "not_configured"}
        from .orchestration.backends.audio_understanding import (
            BackendError,
            parse_understanding_json,
        )
        from .webadmin import render_test_template

        rendered = render_test_template(text, template)
        try:
            au = parse_understanding_json(rendered)
        except BackendError as e:
            logging.getLogger(__name__).warning("test turn invalid template: %s", e)
            return {"accepted": False, "detail": f"invalid_template:{e.code}"}
        started = await self._orch.inject_understanding(au)
        return {"accepted": started, "detail": "started" if started else "busy"}

    async def _hermes_sessions(self) -> dict:
        """List live Hermes sessions for the console picker (ORCH-R6B).

        Bridges the orchestration-layer Hermes client to the core-only
        webadmin server. Returns ``{"ok": True, "sessions": [...]}`` (one
        dropdown option per live session) or ``{"ok": False, "detail":
        ...}`` when the gateway is unreachable.
        """
        import aiohttp

        from .orchestration.backends.gateway import hermes

        cfg = self.config_store.config or self.config_store.load()
        if cfg is None:  # pragma: no cover - webadmin guards this first
            return {"ok": False, "detail": "not configured"}
        gw = cfg.gateway
        timeout = aiohttp.ClientTimeout(total=10)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as http:
                sessions = await hermes.fetch_sessions(
                    http, gw.base_url, gw.gateway_token, gw.hermes_session_source
                )
        except (aiohttp.ClientError, asyncio.TimeoutError, hermes.SessionLookupError) as e:
            return {"ok": False, "detail": f"session lookup failed: {e}"}
        return {"ok": True, "sessions": hermes.session_options(sessions)}

    async def _effective_prompt_preview(self) -> str:
        """Return the exact audio-understanding prompt the orchestrator
        would send right now (base prompt + routing + current history).
        Wired to the web console preview endpoint."""
        from .core.prompt import HistoryEntry, assemble_au_prompt

        cfg = self.config_store.config or self.config_store.load()
        if cfg is None:
            return ""
        if self._orch is not None:
            return self._orch.effective_prompt_preview()
        # No orchestrator yet: preview with an example history so the
        # routing section is visible.
        example_history = [
            HistoryEntry(
                age_seconds=25,
                transcript="Und die Schlösser?",
                route="home",
                assistant_reply="Soll ich die beiden abschliessen?",
            )
        ]
        return assemble_au_prompt(cfg, example_history)

    # --- orchestration ------------------------------------------------

    async def run(self) -> None:
        await self.media.start()
        await self.api.start()
        await self.webadmin.start()
        if self._bridge is not None:
            await self._bridge.start()
        # Try to load persisted config; if present, transition to IDLE.
        cfg = self.config_store.load()
        if cfg is not None:
            await self._on_bootstrap(cfg)
        ingest_task = asyncio.create_task(self.ingest.serve())
        discover_task = asyncio.create_task(self._discover_loop())
        self._discover_task = discover_task

        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, self._stop.set)
            except NotImplementedError:  # pragma: no cover
                pass

        await self._stop.wait()
        self.ingest.stop()
        await ingest_task
        discover_task.cancel()
        self.player.close()
        if self._bridge is not None:
            await self._bridge.stop()
        await self.media.stop()
        await self.api.stop()
        await self.webadmin.stop()
        if self._orch_task:
            self._orch_task.cancel()


class _JsonLineFormatter(logging.Formatter):
    """Structured JSON-lines formatter for the rotating file log.

    Raw audio bytes never pass through logging (privacy rule in
    docs/deployment.md §Logs); this formats metadata only.
    """

    def format(self, record: logging.LogRecord) -> str:
        import json as _json

        entry = {
            "ts": self.formatTime(record),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if record.exc_info:
            entry["exc"] = self.formatException(record.exc_info)
        return _json.dumps(entry)


def setup_logging() -> None:
    """Configure console + optional rotating JSON file logging.

    - `OTTO_LOG_LEVEL` sets the level (default INFO).
    - `OTTO_DEBUG=1` forces DEBUG regardless of OTTO_LOG_LEVEL.
    - When `OTTO_LOGS_DIR` points at a writable directory, a
      10 × 10 MB rotating `otto-voice.jsonl` is written there
      (docs/deployment.md §Logs).
    """
    level = os.environ.get("OTTO_LOG_LEVEL", "INFO").upper()
    if os.environ.get("OTTO_DEBUG", "0") == "1":
        level = "DEBUG"
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    # basicConfig is a no-op for the level when handlers already exist;
    # set it explicitly so OTTO_DEBUG always wins.
    logging.getLogger().setLevel(level)
    logs_dir = os.environ.get("OTTO_LOGS_DIR", "").strip()
    if not logs_dir:
        return
    try:
        from logging.handlers import RotatingFileHandler

        path = Path(logs_dir)
        path.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(
            path / "otto-voice.jsonl", maxBytes=10 * 1024 * 1024, backupCount=10
        )
        handler.setFormatter(_JsonLineFormatter())
        logging.getLogger().addHandler(handler)
    except OSError as e:
        logging.getLogger(__name__).warning("file logging disabled: %s", e)


def main() -> None:
    setup_logging()
    asyncio.run(App().run())


if __name__ == "__main__":  # pragma: no cover
    main()
