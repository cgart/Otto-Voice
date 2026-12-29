"""Runtime state machine.

See docs/state-machine.md. The class here is intentionally small and
sync; transitions are driven by the orchestrator.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Callable


class RuntimeState(str, Enum):
    UNCONFIGURED = "UNCONFIGURED"
    IDLE = "IDLE"
    WAKE_HIT = "WAKE_HIT"
    CAPTURING = "CAPTURING"
    PROCESSING = "PROCESSING"
    RESPONDING = "RESPONDING"
    COOLDOWN = "COOLDOWN"
    ERROR = "ERROR"


# Allowed direct transitions. ERROR is reachable from any non-terminal
# operational state; we encode it explicitly to keep the table readable
# and tests exhaustive.
_ALLOWED: dict[RuntimeState, set[RuntimeState]] = {
    RuntimeState.UNCONFIGURED: {RuntimeState.IDLE, RuntimeState.UNCONFIGURED},
    RuntimeState.IDLE: {RuntimeState.WAKE_HIT, RuntimeState.IDLE, RuntimeState.UNCONFIGURED},
    RuntimeState.WAKE_HIT: {RuntimeState.CAPTURING, RuntimeState.ERROR},
    RuntimeState.CAPTURING: {RuntimeState.PROCESSING, RuntimeState.ERROR},
    RuntimeState.PROCESSING: {RuntimeState.RESPONDING, RuntimeState.ERROR},
    RuntimeState.RESPONDING: {RuntimeState.COOLDOWN, RuntimeState.ERROR},
    # COOLDOWN -> CAPTURING is the conversation-mode follow-up edge
    # (see docs/state-machine.md §Conversation mode and CONV-R20).
    RuntimeState.COOLDOWN: {RuntimeState.IDLE, RuntimeState.CAPTURING},
    RuntimeState.ERROR: {RuntimeState.IDLE, RuntimeState.UNCONFIGURED},
}


class IllegalTransition(RuntimeError):
    pass


@dataclass(slots=True)
class StateSnapshot:
    state: RuntimeState
    configured: bool
    degraded: bool
    muted: bool
    satellite_connected: bool
    last_wake_timestamp: datetime | None
    last_transcript: str | None
    last_speaker: str | None
    last_scene_summary: str | None
    last_error: str | None
    selected_backends: dict[str, str | None]
    output_device: str | None
    volume: int
    volume_profile: str
    discovered_devices: list[str]
    uptime_seconds: int
    conversation_depth: int
    post_voice_to_chat: bool = False

    def as_json(self) -> dict:
        return {
            "state": self.state.value,
            "configured": self.configured,
            "degraded": self.degraded,
            "muted": self.muted,
            "satellite_connected": self.satellite_connected,
            "last_wake_timestamp": (
                self.last_wake_timestamp.isoformat() if self.last_wake_timestamp else None
            ),
            "last_transcript": self.last_transcript,
            "last_speaker": self.last_speaker,
            "last_scene_summary": self.last_scene_summary,
            "last_error": self.last_error,
            "selected_backends": self.selected_backends,
            "output_device": self.output_device,
            "volume": self.volume,
            "volume_profile": self.volume_profile,
            "discovered_devices": self.discovered_devices,
            "conversation_depth": self.conversation_depth,
            "post_voice_to_chat": self.post_voice_to_chat,
            "uptime_seconds": self.uptime_seconds,
        }


Listener = Callable[[StateSnapshot], None]


class StateMachine:
    """Single-threaded state holder. Caller is the orchestrator."""

    def __init__(self) -> None:
        self._state = RuntimeState.UNCONFIGURED
        self._configured = False
        self._degraded = False
        self._muted = False
        self._satellite_connected = False
        self._last_wake: datetime | None = None
        self._last_transcript: str | None = None
        self._last_speaker: str | None = None
        self._last_scene: str | None = None
        self._last_error: str | None = None
        self._selected_backends: dict[str, str | None] = {
            "audio_understanding": None,
            "tts": None,
        }
        self._output_device: str | None = None
        self._volume: int = 50
        self._volume_profile: str = "normal"
        self._discovered_devices: list[str] = []
        self._conversation_depth: int = 0
        self._post_voice_to_chat = False
        self._started_at = datetime.now(timezone.utc)
        self._listeners: list[Listener] = []

    # -- transitions ------------------------------------------------------

    @property
    def state(self) -> RuntimeState:
        return self._state

    def transition(self, target: RuntimeState, *, reason: str | None = None) -> None:
        if target not in _ALLOWED[self._state]:
            raise IllegalTransition(f"{self._state.value} -> {target.value} not allowed")
        self._state = target
        if target == RuntimeState.ERROR and reason:
            self._last_error = reason
        # Any return to IDLE clears the conversation chain (CORE-R28).
        if target == RuntimeState.IDLE:
            self._conversation_depth = 0
        self._notify()

    def force_idle(self) -> None:
        """Restart-recovery hatch (CORE-R29).

        `/control/restart` must be able to recover a server wedged in
        any mid-turn state, so this bypasses the transition table:
        configured servers land in IDLE, unconfigured ones stay in
        UNCONFIGURED. Conversation depth is cleared either way.
        """
        self._state = (
            RuntimeState.IDLE if self._configured else RuntimeState.UNCONFIGURED
        )
        self._conversation_depth = 0
        self._notify()

    def increment_conversation_depth(self) -> None:
        """Bump the conversation chain counter by one.

        Called by the orchestrator immediately after taking the
        `COOLDOWN -> CAPTURING` follow-up edge (CONV-R22 / CONV-R30).
        Reset to 0 on any transition into IDLE.
        """
        self._conversation_depth += 1
        self._notify()

    @property
    def conversation_depth(self) -> int:
        return self._conversation_depth

    # -- flags ------------------------------------------------------------

    def set_configured(self, configured: bool, degraded: bool = False) -> None:
        self._configured = configured
        self._degraded = degraded
        self._notify()

    def set_muted(self, muted: bool) -> None:
        self._muted = muted
        self._notify()

    def set_satellite_connected(self, connected: bool) -> None:
        self._satellite_connected = connected
        self._notify()

    def can_accept_wake(self) -> bool:
        return self._state == RuntimeState.IDLE and not self._muted

    # -- recorders --------------------------------------------------------

    def record_wake(self, ts: datetime) -> None:
        self._last_wake = ts
        self._notify()

    def record_understanding(
        self, transcript: str, speaker: str, scene: str
    ) -> None:
        self._last_transcript = transcript
        self._last_speaker = speaker
        self._last_scene = scene
        self._notify()

    def set_selected_backends(self, **backends: str | None) -> None:
        self._selected_backends.update({k: v for k, v in backends.items() if k in self._selected_backends})
        self._notify()

    def set_output_device(self, device: str | None) -> None:
        self._output_device = device
        self._notify()

    def set_volume(self, volume: int) -> None:
        self._volume = max(0, min(100, int(volume)))
        self._notify()

    def set_volume_profile(self, profile: str) -> None:
        self._volume_profile = profile
        self._notify()

    def set_post_voice_to_chat(self, on: bool) -> None:
        self._post_voice_to_chat = bool(on)
        self._notify()

    def set_discovered_devices(self, devices: list[str]) -> None:
        self._discovered_devices = list(devices)
        self._notify()

    # -- snapshot / listeners --------------------------------------------

    def snapshot(self) -> StateSnapshot:
        uptime = int((datetime.now(timezone.utc) - self._started_at).total_seconds())
        return StateSnapshot(
            state=self._state,
            configured=self._configured,
            degraded=self._degraded,
            muted=self._muted,
            satellite_connected=self._satellite_connected,
            last_wake_timestamp=self._last_wake,
            last_transcript=self._last_transcript,
            last_speaker=self._last_speaker,
            last_scene_summary=self._last_scene,
            last_error=self._last_error,
            selected_backends=dict(self._selected_backends),
            output_device=self._output_device,
            volume=self._volume,
            volume_profile=self._volume_profile,
            discovered_devices=list(self._discovered_devices),
            conversation_depth=self._conversation_depth,
            post_voice_to_chat=self._post_voice_to_chat,
            uptime_seconds=uptime,
        )

    def add_listener(self, fn: Listener) -> None:
        self._listeners.append(fn)

    def _notify(self) -> None:
        snap = self.snapshot()
        for fn in list(self._listeners):
            try:
                fn(snap)
            except Exception:
                # Listeners must not break the state machine.
                pass
