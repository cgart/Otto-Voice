"""Local control API (REST + WS) — spec §17.

Endpoints documented in docs/contracts/local-control-api.md.
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Awaitable, Callable

from aiohttp import WSMsgType, web

from .accesslog import DebugAccessLogger
from .config import ConfigStore, RuntimeConfig, changed_paths, redacted_config
from .profiles import PROFILES
from .state import RuntimeState, StateMachine

log = logging.getLogger(__name__)


BootstrapHandler = Callable[[RuntimeConfig], Awaitable[None]]
RestartHandler = Callable[[], Awaitable[None]]
TestAnnouncementHandler = Callable[[str], Awaitable[None]]
# Text test turn: injects a simulated speech-detection result and runs
# it through the state machine. Args are (text, prompt_template|None);
# returns a {"accepted": bool, "detail": str} result dict.
TestTurnHandler = Callable[[str, "str | None"], Awaitable[dict]]


class ControlApi:
    def __init__(
        self,
        *,
        host: str,
        port: int,
        state: StateMachine,
        config_store: ConfigStore,
        on_bootstrap: BootstrapHandler,
        on_restart: RestartHandler,
        on_test_announcement: TestAnnouncementHandler,
        on_test_turn: TestTurnHandler | None = None,
    ) -> None:
        self._host = host
        self._port = port
        self._state = state
        self._config_store = config_store
        self._on_bootstrap = on_bootstrap
        self._on_restart = on_restart
        self._on_test = on_test_announcement
        self._on_test_turn = on_test_turn
        self._app = self._build_app()
        self._runner: web.AppRunner | None = None
        self._site: web.BaseSite | None = None
        self._ws_clients: set[web.WebSocketResponse] = set()
        state.add_listener(self._on_state_change)

    def _build_app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/healthz", self._healthz)
        app.router.add_get("/state", self._state_endpoint)
        app.router.add_get("/config", self._config)
        app.router.add_post("/bootstrap", self._bootstrap)
        app.router.add_post("/reload", self._reload)
        app.router.add_post("/control/mute", self._control_mute)
        app.router.add_post("/control/profile", self._control_profile)
        app.router.add_post("/control/output_device", self._control_output_device)
        app.router.add_post("/control/volume", self._control_volume)
        app.router.add_post("/control/test_announcement", self._control_test)
        app.router.add_post("/control/test_turn", self._control_test_turn)
        app.router.add_post("/control/restart", self._control_restart)
        app.router.add_get("/events", self._events_ws)
        return app

    async def start(self) -> None:
        self._runner = web.AppRunner(self._app, access_log_class=DebugAccessLogger)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, self._host, self._port)
        await self._site.start()
        log.info("control api on http://%s:%d", self._host, self._port)

    async def stop(self) -> None:
        if self._runner:
            await self._runner.cleanup()

    @property
    def is_ha_connected(self) -> bool:
        """True while at least one client holds the `/events` WebSocket.

        Home Assistant keeps a long-lived `/events` connection open via
        its coordinator, so a live client is a good proxy for "HA is
        connected". Surfaced to the Control Web Console status panel.
        """
        return len(self._ws_clients) > 0

    # ---- helpers --------------------------------------------------------

    def _require_configured(self) -> web.Response | None:
        if self._state.state == RuntimeState.UNCONFIGURED:
            return web.json_response(
                {"error": {"code": "UNCONFIGURED", "detail": "server not yet configured"}},
                status=409,
            )
        return None

    @staticmethod
    def _bad(detail: str, code: str = "BAD_REQUEST") -> web.Response:
        return web.json_response({"error": {"code": code, "detail": detail}}, status=400)

    # ---- handlers -------------------------------------------------------

    def _config_dict(self) -> dict | None:
        cfg = self._config_store.config or self._config_store.load()
        return cfg.model_dump() if cfg is not None else None

    @staticmethod
    def _log_accepted_change(
        action: str, request: web.Request, old: dict | None, cfg: RuntimeConfig
    ) -> None:
        peer = request.remote or "unknown"
        log.info(
            "config %s from %s: changed=%s",
            action,
            peer,
            changed_paths(old, cfg.model_dump()),
        )

    async def _healthz(self, _: web.Request) -> web.Response:
        return web.json_response({"status": "ok"})

    async def _state_endpoint(self, _: web.Request) -> web.Response:
        return web.json_response(self._state.snapshot().as_json())

    async def _config(self, _: web.Request) -> web.Response:
        cfg = self._config_store.config or self._config_store.load()
        if cfg is None:
            return web.json_response(
                {"error": {"code": "NO_CONFIG", "detail": "no persisted config"}},
                status=404,
            )
        config, secrets_set = redacted_config(cfg)
        return web.json_response({**config, "secrets_set": secrets_set})

    async def _bootstrap(self, request: web.Request) -> web.Response:
        try:
            payload = await request.json()
        except Exception as e:
            return self._bad(f"invalid json: {e}")
        old = self._config_dict()
        try:
            cfg = self._config_store.apply(payload)
        except Exception as e:
            return self._bad(str(e), code="INVALID_CONFIG")
        await self._on_bootstrap(cfg)
        self._log_accepted_change("bootstrap", request, old, cfg)
        snap = self._state.snapshot()
        return web.json_response(
            {
                "accepted": True,
                "configured": snap.configured,
                "degraded": snap.degraded,
            }
        )

    async def _reload(self, request: web.Request) -> web.Response:
        old = self._config_dict()
        try:
            payload = await request.json() if request.can_read_body else {}
        except Exception as e:
            return self._bad(f"invalid json: {e}")
        if payload:
            # Partial payloads are deep-merged onto the current config
            # (CORE-R74); a full payload therefore also works.
            try:
                cfg = self._config_store.apply_partial(payload)
            except Exception as e:
                return self._bad(str(e), code="INVALID_CONFIG")
        else:
            cfg = self._config_store.load()
            if cfg is None:
                return self._bad("no persisted config", code="NO_CONFIG")
        await self._on_bootstrap(cfg)
        self._log_accepted_change("reload", request, old, cfg)
        snap = self._state.snapshot()
        return web.json_response(
            {
                "accepted": True,
                "configured": snap.configured,
                "degraded": snap.degraded,
            }
        )

    async def _control_mute(self, request: web.Request) -> web.Response:
        if (resp := self._require_configured()) is not None:
            return resp
        try:
            data = await request.json()
            muted = bool(data["muted"])
        except (KeyError, ValueError, TypeError):
            return self._bad("muted (bool) required")
        self._state.set_muted(muted)
        return web.json_response({"muted": muted})

    async def _control_profile(self, request: web.Request) -> web.Response:
        if (resp := self._require_configured()) is not None:
            return resp
        try:
            data = await request.json()
            profile = str(data["profile"])
        except (KeyError, ValueError, TypeError):
            return self._bad("profile (string) required")
        if profile not in PROFILES:
            return self._bad(f"unknown profile {profile!r}", code="INVALID_PROFILE")
        self._state.set_volume_profile(profile)
        return web.json_response({"profile": profile})

    async def _control_output_device(self, request: web.Request) -> web.Response:
        if (resp := self._require_configured()) is not None:
            return resp
        try:
            data = await request.json()
            device = str(data["device"])
        except (KeyError, ValueError, TypeError):
            return self._bad("device (string) required")
        self._state.set_output_device(device)
        return web.json_response({"device": device})

    async def _control_volume(self, request: web.Request) -> web.Response:
        if (resp := self._require_configured()) is not None:
            return resp
        try:
            data = await request.json()
            volume = int(data["volume"])
        except (KeyError, ValueError, TypeError):
            return self._bad("volume (int 0-100) required")
        if not 0 <= volume <= 100:
            return self._bad("volume out of range")
        self._state.set_volume(volume)
        return web.json_response({"volume": volume})

    async def _control_test(self, request: web.Request) -> web.Response:
        if (resp := self._require_configured()) is not None:
            return resp
        try:
            data = await request.json()
            text = str(data.get("text", "Otto announcement test."))
        except Exception:
            text = "Otto announcement test."
        await self._on_test(text)
        return web.json_response({"queued": True})

    async def _control_test_turn(self, request: web.Request) -> web.Response:
        """CORE-R86: text test turn through the real state machine.

        Unlike `test_announcement` (fixed text straight to TTS), this
        injects the text as a *simulated* speech-detection result and
        runs it through the orchestrator's state machine (gateway → agent
        → TTS → cast); only wake/capture/AU are bypassed. The optional
        `prompt_template` overrides the detection-format template the text
        is substituted into. Returns the handler's
        `{"accepted": bool, "detail": str}` result.
        """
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

    async def _control_restart(self, _: web.Request) -> web.Response:
        await self._on_restart()
        return web.json_response({"restarting": True})

    # ---- WS events ------------------------------------------------------

    async def _events_ws(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(heartbeat=15.0)
        await ws.prepare(request)
        self._ws_clients.add(ws)
        # Send current snapshot immediately.
        await ws.send_json({"type": "state", "payload": self._state.snapshot().as_json()})
        try:
            async for msg in ws:
                if msg.type == WSMsgType.ERROR:
                    break
        finally:
            self._ws_clients.discard(ws)
        return ws

    def _on_state_change(self, snap) -> None:
        # Listener fires synchronously from the state machine. Schedule
        # the broadcast on the running loop without blocking.
        try:
            loop = asyncio.get_event_loop()
        except RuntimeError:
            return
        if not loop.is_running():
            return
        payload = {"type": "state", "payload": snap.as_json()}
        for ws in list(self._ws_clients):
            asyncio.run_coroutine_threadsafe(self._safe_send(ws, payload), loop)

    def broadcast_event(self, event_type: str, payload: dict[str, Any]) -> None:
        """Push a typed event to every connected /events client (CORE-R85).

        Used by the orchestrator for the documented `wake`,
        `transcript`, `playback`, `error`, and `conversation` event
        types (see `docs/contracts/local-control-api.md §WS /events`).
        Failures sending to one client never affect the others.
        """
        try:
            loop = asyncio.get_event_loop()
        except RuntimeError:
            return
        if not loop.is_running():
            return
        message = {"type": event_type, "payload": payload}
        for ws in list(self._ws_clients):
            asyncio.run_coroutine_threadsafe(self._safe_send(ws, message), loop)

    def broadcast_conversation(self, phase: str, depth: int) -> None:
        """Push a `conversation` event to every connected /events client.

        Called by the orchestrator on conversation-mode transitions
        (CORE-R84, CONV-R30..R33). Phase is `"continue"` when a
        follow-up turn opens, `"end"` when the chain terminates.
        """
        self.broadcast_event("conversation", {"phase": phase, "depth": depth})

    @staticmethod
    async def _safe_send(ws: web.WebSocketResponse, payload: dict[str, Any]) -> None:
        try:
            if not ws.closed:
                await ws.send_json(payload)
        except Exception:
            pass
