"""Control Web Console HTTP server (WEB-R40..R69).

A standalone aiohttp server (default port 8768) that gives an operator
the *same* controls as the Home Assistant custom integration plus:

- a read-only, secret-redacted view of the full effective config,
- a generated list of every runtime parameter and a single endpoint to
  switch any of them (persisted via `ConfigStore`, so changes survive a
  restart — WEB-R30..R39),
- recent log output from every subsystem (audio processing, ingest,
  orchestration, audio understanding, gateway, media server, …) over
  both a polled REST endpoint and a streaming websocket.

The console reuses the same callbacks `main.App` already wires into the
Home Assistant `ControlApi`, so the two control surfaces stay in lock
step without the console reaching into the orchestrator directly.
"""
from __future__ import annotations

import asyncio
import logging
import ssl
from typing import Any, Awaitable, Callable

from aiohttp import web

from ..core.accesslog import DebugAccessLogger
from ..core.config import ConfigStore, RuntimeConfig, changed_paths
from ..core.prompt import HistoryEntry, assemble_au_prompt
from ..core.profiles import PROFILES
from ..core.state import RuntimeState, StateMachine
from .console import CONSOLE_HTML
from .logbuffer import SUBSYSTEMS, LogRingBuffer
from .params import SECRET_FIELD_NAMES, describe_parameters, nest_path, redact
from .testturn import DEFAULT_TEST_TEMPLATE, TEST_TEXT_PLACEHOLDER

log = logging.getLogger(__name__)

ReloadHandler = Callable[[RuntimeConfig], Awaitable[None]]
RestartHandler = Callable[[], Awaitable[None]]
TestAnnouncementHandler = Callable[[str], Awaitable[None]]
TestTurnHandler = Callable[[str, "str | None"], Awaitable[dict]]
# Console microphone injection: start the pipeline (returns False when the
# server is busy/not idle), feed PCM16 frames, and stop. The two start
# flags are `force` (reply even on non-directed speech) and `wake` (run the
# frames through wake-word detection instead of capturing immediately).
MicStartHandler = Callable[[bool, bool], Awaitable[bool]]
MicFrameHandler = Callable[[bytes], Awaitable[None]]
MicStopHandler = Callable[[], Awaitable[None]]
# Hermes session picker: list live sessions on the configured Hermes
# gateway. Returns {"ok": True, "sessions": [{id,title,label,…}]} or
# {"ok": False, "detail": "…"}. Wired by main (which owns the
# orchestration layer) so webadmin stays core-only (WEB-R1).
HermesSessionsHandler = Callable[[], Awaitable[dict]]
EffectivePromptHandler = Callable[[], Awaitable[str]]


class WebAdminServer:
    def __init__(
        self,
        *,
        host: str,
        port: int,
        state: StateMachine,
        config_store: ConfigStore,
        log_buffer: LogRingBuffer,
        on_reload: ReloadHandler,
        on_restart: RestartHandler,
        on_test_announcement: TestAnnouncementHandler,
        on_test_turn: TestTurnHandler | None = None,
        extra_status: Callable[[], dict[str, Any]] | None = None,
        on_mic_start: MicStartHandler | None = None,
        on_mic_frame: MicFrameHandler | None = None,
        on_mic_stop: MicStopHandler | None = None,
        on_hermes_sessions: HermesSessionsHandler | None = None,
        on_effective_prompt: EffectivePromptHandler | None = None,
        ssl_context: "ssl.SSLContext | None" = None,
        poll_interval: float = 1.0,
    ) -> None:
        self._host = host
        self._port = port
        self._state = state
        self._config_store = config_store
        self._logs = log_buffer
        self._on_reload = on_reload
        self._on_restart = on_restart
        self._on_test = on_test_announcement
        self._on_test_turn = on_test_turn
        self._extra_status = extra_status
        self._on_mic_start = on_mic_start
        self._on_mic_frame = on_mic_frame
        self._on_mic_stop = on_mic_stop
        self._on_hermes_sessions = on_hermes_sessions
        self._on_effective_prompt = on_effective_prompt
        self._ssl_context = ssl_context
        self._poll_interval = poll_interval
        self._app = self._build_app()
        self._runner: web.AppRunner | None = None
        self._site: web.BaseSite | None = None

    def _build_app(self) -> web.Application:
        app = web.Application()
        r = app.router
        r.add_get("/", self._index)
        r.add_get("/api/health", self._health)
        r.add_get("/api/state", self._get_state)
        r.add_get("/api/subsystems", self._get_subsystems)
        r.add_get("/api/parameters", self._get_parameters)
        r.add_get("/api/config", self._get_config)
        r.add_get("/api/hermes/sessions", self._get_hermes_sessions)
        r.add_get("/api/secret", self._get_secret)
        r.add_post("/api/config", self._set_config)
        r.add_get("/api/logs", self._get_logs)
        r.add_get("/api/test_template", self._get_test_template)
        r.add_get("/api/effective_prompt_preview", self._get_effective_prompt_preview)
        r.add_post("/api/control/mute", self._ctl_mute)
        r.add_post("/api/control/volume", self._ctl_volume)
        r.add_post("/api/control/profile", self._ctl_profile)
        r.add_post("/api/control/output_device", self._ctl_output_device)
        r.add_post("/api/control/test_announcement", self._ctl_test_announcement)
        r.add_post("/api/control/test_turn", self._ctl_test_turn)
        r.add_post("/api/control/restart", self._ctl_restart)
        r.add_post("/api/control/reload", self._ctl_reload)
        r.add_get("/api/ws", self._ws)
        r.add_get("/api/mic", self._ws_mic)
        return app

    async def start(self) -> None:
        self._runner = web.AppRunner(self._app, access_log_class=DebugAccessLogger)
        await self._runner.setup()
        self._site = web.TCPSite(
            self._runner, self._host, self._port, ssl_context=self._ssl_context
        )
        await self._site.start()
        scheme = "https" if self._ssl_context is not None else "http"
        log.info("control web console on %s://%s:%d", scheme, self._host, self._port)

    async def stop(self) -> None:
        if self._runner:
            await self._runner.cleanup()

    # ---- helpers --------------------------------------------------------

    @staticmethod
    def _bad(detail: str, code: str = "BAD_REQUEST", status: int = 400) -> web.Response:
        return web.json_response({"error": {"code": code, "detail": detail}}, status=status)

    def _require_configured(self) -> web.Response | None:
        if self._state.state == RuntimeState.UNCONFIGURED:
            return self._bad("server not yet configured", code="UNCONFIGURED", status=409)
        return None

    async def _apply_partial(
        self, payload: dict[str, Any], request: web.Request
    ) -> web.Response:
        """Deep-merge `payload` onto the persisted config, persist, and
        re-apply via the shared reload handler. Shared by `POST
        /api/config` and `POST /api/control/reload`."""
        old_cfg = self._config_store.config or self._config_store.load()
        old = old_cfg.model_dump() if old_cfg is not None else None
        try:
            cfg = self._config_store.apply_partial(payload)
        except Exception as e:  # validation / merge failure
            return self._bad(str(e), code="INVALID_CONFIG")
        await self._on_reload(cfg)
        log.info(
            "config web console from %s: changed=%s",
            request.remote or "unknown",
            changed_paths(old, cfg.model_dump()),
        )
        snap = self._state.snapshot()
        return web.json_response(
            {"accepted": True, "configured": snap.configured, "degraded": snap.degraded}
        )

    # ---- static + status ------------------------------------------------

    async def _index(self, _: web.Request) -> web.Response:
        return web.Response(text=CONSOLE_HTML, content_type="text/html")

    async def _health(self, _: web.Request) -> web.Response:
        return web.json_response({"status": "ok"})

    def _state_payload(self) -> dict[str, Any]:
        """State snapshot merged with any injected extra status (e.g.
        `ha_connected`) so the console's status panel has one source."""
        payload = self._state.snapshot().as_json()
        if self._extra_status is not None:
            payload.update(self._extra_status())
        return payload

    async def _get_state(self, _: web.Request) -> web.Response:
        return web.json_response(self._state_payload())

    async def _get_subsystems(self, _: web.Request) -> web.Response:
        return web.json_response({"subsystems": list(SUBSYSTEMS)})

    async def _get_parameters(self, _: web.Request) -> web.Response:
        return web.json_response({"parameters": describe_parameters(RuntimeConfig)})

    async def _get_config(self, _: web.Request) -> web.Response:
        cfg = self._config_store.config or self._config_store.load()
        if cfg is None:
            return web.json_response({"config": None, "configured": False})
        return web.json_response({"config": redact(cfg.model_dump()), "configured": True})

    async def _get_hermes_sessions(self, _: web.Request) -> web.Response:
        """Live Hermes session list for the console picker (ORCH-R6B).

        Returns dropdown options (`id` + human-readable `label`/`title`)
        plus the currently-`selected` id. Only valid when the Hermes
        provider is selected. The actual gateway call is delegated to the
        wired handler so this module stays core-only (WEB-R1).
        """
        cfg = self._config_store.config or self._config_store.load()
        if cfg is None:
            return self._bad("server not yet configured", code="UNCONFIGURED", status=409)
        if cfg.gateway.gateway_provider != "hermes":
            return self._bad("hermes provider not selected", code="NOT_HERMES")
        if self._on_hermes_sessions is None:
            return self._bad("session lookup not wired", code="UNSUPPORTED")
        result = await self._on_hermes_sessions()
        if not result.get("ok"):
            return self._bad(
                result.get("detail", "session lookup failed"),
                code="HERMES_UNREACHABLE",
                status=502,
            )
        return web.json_response(
            {"sessions": result.get("sessions", []), "selected": cfg.gateway.hermes_session_id}
        )

    async def _get_secret(self, request: web.Request) -> web.Response:
        """Reveal a single secret leaf for the console's eye toggle.

        Restricted to known credential fields (`api_key`,
        `gateway_token`) so it cannot be used as a generic config-read
        bypass — `GET /api/config` already returns everything else
        unredacted. LAN-trust still applies; do not expose 8768 off-LAN.
        """
        path = request.query.get("path", "")
        if not path or path.split(".")[-1] not in SECRET_FIELD_NAMES:
            return self._bad("path must reference a secret field")
        cfg = self._config_store.config or self._config_store.load()
        if cfg is None:
            return self._bad("server not yet configured", code="UNCONFIGURED", status=409)
        cursor: Any = cfg.model_dump()
        for part in path.split("."):
            if not isinstance(cursor, dict) or part not in cursor:
                return self._bad("unknown path", code="NOT_FOUND", status=404)
            cursor = cursor[part]
        return web.json_response({"path": path, "value": cursor})

    async def _set_config(self, request: web.Request) -> web.Response:
        try:
            payload = await request.json()
        except Exception as e:
            return self._bad(f"invalid json: {e}")
        if not isinstance(payload, dict) or not payload:
            return self._bad("non-empty object body required")
        # Two accepted shapes: a single {path, value} leaf, or a partial
        # nested config dict.
        if "path" in payload and "value" in payload:
            path = str(payload["path"])
            if not path:
                return self._bad("path must be non-empty")
            merged = nest_path(path, payload["value"])
        else:
            merged = payload
        return await self._apply_partial(merged, request)

    # ---- logs -----------------------------------------------------------

    async def _get_logs(self, request: web.Request) -> web.Response:
        q = request.query
        subsystem = q.get("subsystem") or None
        try:
            limit = int(q.get("limit", "200"))
        except ValueError:
            return self._bad("limit must be an integer")
        min_levelno = self._parse_level(q.get("level"))
        entries = self._logs.tail(limit, subsystem=subsystem, min_levelno=min_levelno)
        return web.json_response({"logs": entries, "cursor": self._logs.last_seq()})

    @staticmethod
    def _parse_level(raw: str | None) -> int:
        """Parse a `level` query param into a minimum numeric level.

        Accepts a numeric string (``"30"``) or a level name
        (``"WARNING"``). Anything unrecognised means "no level filter".
        """
        if not raw:
            return 0
        if raw.isdigit():
            return int(raw)
        resolved = logging.getLevelName(raw.upper())
        return resolved if isinstance(resolved, int) else 0

    # ---- live controls (mirror core.api /control/*) ---------------------

    async def _ctl_mute(self, request: web.Request) -> web.Response:
        if (resp := self._require_configured()) is not None:
            return resp
        try:
            muted = bool((await request.json())["muted"])
        except (KeyError, ValueError, TypeError):
            return self._bad("muted (bool) required")
        self._state.set_muted(muted)
        return web.json_response({"muted": muted})

    async def _ctl_volume(self, request: web.Request) -> web.Response:
        if (resp := self._require_configured()) is not None:
            return resp
        try:
            volume = int((await request.json())["volume"])
        except (KeyError, ValueError, TypeError):
            return self._bad("volume (int 0-100) required")
        if not 0 <= volume <= 100:
            return self._bad("volume out of range")
        self._state.set_volume(volume)
        return web.json_response({"volume": volume})

    async def _ctl_profile(self, request: web.Request) -> web.Response:
        if (resp := self._require_configured()) is not None:
            return resp
        try:
            profile = str((await request.json())["profile"])
        except (KeyError, ValueError, TypeError):
            return self._bad("profile (string) required")
        if profile not in PROFILES:
            return self._bad(f"unknown profile {profile!r}", code="INVALID_PROFILE")
        self._state.set_volume_profile(profile)
        return web.json_response({"profile": profile})

    async def _ctl_output_device(self, request: web.Request) -> web.Response:
        if (resp := self._require_configured()) is not None:
            return resp
        try:
            device = str((await request.json())["device"])
        except (KeyError, ValueError, TypeError):
            return self._bad("device (string) required")
        self._state.set_output_device(device)
        return web.json_response({"device": device})

    async def _ctl_test_announcement(self, request: web.Request) -> web.Response:
        if (resp := self._require_configured()) is not None:
            return resp
        try:
            text = str((await request.json()).get("text", "Otto announcement test."))
        except Exception:
            text = "Otto announcement test."
        await self._on_test(text)
        return web.json_response({"queued": True})

    async def _get_test_template(self, _: web.Request) -> web.Response:
        """Default detection-format template + placeholder for the test
        message UI (so the console pre-fills the editable template)."""
        return web.json_response(
            {"template": DEFAULT_TEST_TEMPLATE, "placeholder": TEST_TEXT_PLACEHOLDER}
        )

    async def _get_effective_prompt_preview(self, _: web.Request) -> web.Response:
        """Read-only preview of the exact prompt sent to the AU model.

        Uses an example history when no orchestrator is available so the
        routing section is visible even before the first turn.
        """
        if self._on_effective_prompt is not None:
            prompt = await self._on_effective_prompt()
        else:
            cfg = self._config_store.config or self._config_store.load()
            if cfg is None:
                return self._bad(
                    "server not yet configured", code="UNCONFIGURED", status=409
                )
            example_history = [
                HistoryEntry(
                    age_seconds=25,
                    transcript="Und die Schlösser?",
                    route="home",
                    assistant_reply="Soll ich die beiden abschliessen?",
                )
            ]
            prompt = assemble_au_prompt(cfg, example_history)
        return web.json_response({"effective_prompt": prompt})

    async def _ctl_test_turn(self, request: web.Request) -> web.Response:
        if (resp := self._require_configured()) is not None:
            return resp
        try:
            data = await request.json()
            text = str(data["text"]).strip()
            template = data.get("prompt_template")
        except (KeyError, ValueError, TypeError):
            return self._bad("text (non-empty string) required")
        if not text:
            return self._bad("text (non-empty string) required")
        if self._on_test_turn is None:
            return self._bad("test turn handler not wired", code="UNSUPPORTED")
        result = await self._on_test_turn(
            text, str(template) if template is not None else None
        )
        return web.json_response(result)

    async def _ctl_restart(self, _: web.Request) -> web.Response:
        await self._on_restart()
        return web.json_response({"restarting": True})

    async def _ctl_reload(self, request: web.Request) -> web.Response:
        try:
            payload = await request.json() if request.can_read_body else {}
        except Exception as e:
            return self._bad(f"invalid json: {e}")
        if payload:
            return await self._apply_partial(payload, request)
        cfg = self._config_store.load()
        if cfg is None:
            return self._bad("no persisted config", code="NO_CONFIG")
        await self._on_reload(cfg)
        snap = self._state.snapshot()
        return web.json_response(
            {"accepted": True, "configured": snap.configured, "degraded": snap.degraded}
        )

    # ---- websocket stream (state + incremental logs) --------------------

    async def _ws(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(heartbeat=20.0)
        await ws.prepare(request)
        cursor = self._logs.last_seq()
        ok = await self._send(ws, {"type": "state", "payload": self._state_payload()})
        while ok and not ws.closed:
            await asyncio.sleep(self._poll_interval)
            entries = self._logs.since(cursor)
            if entries:
                cursor = entries[-1]["seq"]
                ok = await self._send(ws, {"type": "logs", "payload": entries})
            if ok:
                ok = await self._send(ws, {"type": "state", "payload": self._state_payload()})
        return ws

    async def _ws_mic(self, request: web.Request) -> web.WebSocketResponse:
        """Stream browser-microphone PCM16 frames into the pipeline.

        On connect, asks the orchestrator to begin. Two query flags shape
        the run: `force=1` runs the turn even on non-directed/unintelligible
        speech ("reply even if not addressed to Otto"); `wake=1` routes the
        frames through real wake-word detection (the full external-device
        path — the user must say the wake phrase) instead of capturing
        immediately. Each binary frame is forwarded as audio; a text
        `"stop"` message (or the socket closing) ends the session (sealing
        any in-flight capture) so the turn runs (capture → understanding →
        agent → TTS → cast).
        """
        ws = web.WebSocketResponse(heartbeat=20.0)
        await ws.prepare(request)
        if self._on_mic_start is None or self._on_mic_frame is None or self._on_mic_stop is None:
            await ws.send_json({"type": "error", "detail": "mic injection not available"})
            await ws.close()
            return ws
        force = request.query.get("force") == "1"
        wake = request.query.get("wake") == "1"
        if not await self._on_mic_start(force, wake):
            await ws.send_json({"type": "error", "detail": "busy"})
            await ws.close()
            return ws
        await ws.send_json({"type": "started"})
        try:
            async for msg in ws:
                if msg.type == web.WSMsgType.BINARY:
                    await self._on_mic_frame(msg.data)
                elif msg.type == web.WSMsgType.TEXT and msg.data == "stop":
                    break
        finally:
            await self._on_mic_stop()
        return ws

    @staticmethod
    async def _send(ws: web.WebSocketResponse, payload: dict[str, Any]) -> bool:
        try:
            await ws.send_json(payload)
            return True
        except (ConnectionResetError, RuntimeError):
            return False
