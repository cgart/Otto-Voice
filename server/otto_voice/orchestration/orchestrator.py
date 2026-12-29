"""Orchestrator — wires everything together and drives the state machine.

Spec §5 end-to-end flow.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import deque
from datetime import UTC, datetime

from ..capture.capture import CaptureParams, CaptureResult, CaptureSession
from ..capture.loudness import LoudnessMonitor
from ..capture.ringbuffer import RingBuffer
from ..capture.silence import SilenceDetector, SilenceParams
from ..capture.wakeword import CooldownGate, WakeWordEngine
from ..core.config import RuntimeConfig
from ..core.events import CaptureClip, WakeEvent
from ..core.prompt import HistoryEntry, assemble_au_prompt
from ..core.profiles import (
    ManualProfileSelector,
    ProfileSelector,
    SelectionContext,
    get_profile,
    profile_for_loudness,
    scene_for_profile,
)
from ..core.state import RuntimeState, StateMachine
from ..media_server import MediaServer
from ..media_server._pad import pad_mp3_clip
from ..media_server.backends.tts import TtsBackend, TtsError, TtsRequest
from ..media_server.playback import Player
from .backends.audio_understanding import (
    AudioClip,
    AudioUnderstanding,
    AudioUnderstandingBackend,
    BackendError,
)
from .backends.gateway import (
    GatewayConnector,
    GatewayError,
    GatewayReply,
    GatewayTimeout,
    RoomContext,
    build_voice_event,
)
from .backends.home_agent import HomeAgentConnector

log = logging.getLogger(__name__)


class TurnSignalSink:
    async def notify_capture_started(self, *, wake_triggered: bool) -> None: ...
    async def notify_processing_started(self) -> None: ...
    async def notify_tts_started(self, text: str) -> None: ...
    async def notify_turn_finished(self) -> None: ...
    async def notify_turn_error(self, detail: str) -> None: ...
    async def force_idle_reset(self) -> None: ...


class Orchestrator:
    """Owns the per-satellite ring buffer, wake engine, capture session.

    v1: enforces a single satellite. The data structures are keyed by
    `satellite_id` so v2 can lift the cap.
    """

    def __init__(
        self,
        *,
        state: StateMachine,
        config: RuntimeConfig,
        wake_engine_factory,            # callable: (satellite_id) -> WakeWordEngine
        au_backend: AudioUnderstandingBackend | None,
        gateway: GatewayConnector,
        tts: TtsBackend | None,
        media: MediaServer,
        player: Player,
        profile_selector: ProfileSelector | None = None,
        loudness_monitor: LoudnessMonitor | None = None,
        signal_sink: TurnSignalSink | None = None,
        conversation_broadcaster=None,   # callable: (phase: str, depth: int) -> None
        event_broadcaster=None,          # callable: (event_type: str, payload: dict) -> None
        home_agent: HomeAgentConnector | None = None,
    ) -> None:
        self._state = state
        self._config = config
        self._wake_factory = wake_engine_factory
        # AU/TTS may be None when the selected backend is unusable
        # (missing section or secret): the server runs degraded and the
        # affected pipeline stage refuses to run (architecture §7).
        self._au = au_backend
        self._gateway = gateway
        self._home = home_agent
        self._tts = tts
        self._media = media
        self._player = player
        self._profiles = profile_selector or ManualProfileSelector()
        # Ambient room-loudness monitor for automatic volume profiles.
        self._loudness = loudness_monitor or LoudnessMonitor(
            measure_interval_seconds=config.playback.auto_volume.measure_interval_seconds,
            report_interval_seconds=config.playback.auto_volume.report_interval_seconds,
        )
        self._signals = signal_sink
        self._broadcast_conversation = conversation_broadcaster
        self._broadcast = event_broadcaster

        # Per-satellite resources (v1: max one).
        self._ring: dict[str, RingBuffer] = {}
        self._wake: dict[str, WakeWordEngine] = {}
        self._cooldown: CooldownGate = CooldownGate(config.wakeword.cooldown_seconds)
        self._capture: CaptureSession | None = None
        self._capture_satellite: str | None = None
        self._capture_wake_triggered: bool = False
        # Tracks whether the current capture session is a conversation
        # follow-up, so turn finalization can apply the soft-end
        # semantics required by CONV-R33 when the user stays silent.
        self._capture_is_conversation_followup: bool = False
        # When True, the current capture's turn skips the directed/
        # intelligible drop (used by the console mic test so the pipeline
        # runs through to a reply even on non-directed speech).
        self._capture_force: bool = False
        # The in-flight turn task (ORCH-R37): AU/gateway/TTS/playback
        # run here so the audio-frame path is never blocked on them.
        self._turn_task: asyncio.Task | None = None

        # Recent voice turns used as context for the home-routing AU addendum.
        # Size is fixed at 10 (spec); the effective window is further narrowed by
        # home_routing.history_turns and followup_window_s at request time.
        self._turn_history: deque[tuple[float, str, str, str]] = deque(maxlen=10)

        # In-process events.
        self._wake_q: asyncio.Queue[WakeEvent] = asyncio.Queue(maxsize=8)

    # --- public surface for ingest --------------------------------------

    async def on_satellite_connection(self, satellite_id: str, connected: bool) -> None:
        self._state.set_satellite_connected(connected)
        if connected:
            self._ensure_satellite(satellite_id)
        else:
            self._ring.pop(satellite_id, None)
            self._wake.pop(satellite_id, None)
            if self._capture_satellite == satellite_id and self._state.state == RuntimeState.CAPTURING:
                await self._fail_capture("satellite_disconnect")

    async def on_audio_frame(self, satellite_id: str, pcm16: bytes) -> None:
        rb = self._ring.get(satellite_id)
        if rb is None:
            return
        rb.append(pcm16)
        # If capturing, feed the active capture session. When the
        # session completes, the turn (AU → gateway → TTS → playback)
        # runs on its own task so this frame path never blocks on
        # backend calls (ORCH-R37, architecture §8).
        if self._capture is not None and self._capture_satellite == satellite_id:
            self._capture.feed(pcm16)
            if self._capture.is_done():
                session, was_followup, force = self._detach_capture()
                self._turn_task = asyncio.create_task(
                    self._run_turn(session, was_followup, force)
                )
            return
        # Ambient (between-turn) frame: sample room loudness for the
        # automatic volume profile. Bounded to once per configured
        # interval inside the monitor (a CPU saver); only sampled while
        # IDLE so a turn's own speech/TTS-echo never skews the estimate.
        if self._state.state == RuntimeState.IDLE:
            sampled = self._loudness.observe(pcm16)
            if sampled is not None:
                self._log_loudness_sample(sampled)
        # Otherwise, run wake-word detection.
        if not self._state.can_accept_wake():
            return
        engine = self._wake.get(satellite_id)
        if engine is None:
            return
        evt = engine.feed(pcm16)
        if evt is None:
            return
        if evt.confidence < self._config.wakeword.confidence_threshold:
            return
        if not self._cooldown.admit():
            return
        await self._wake_q.put(evt)

    async def start_capture(self, satellite_id: str, *, force: bool = False) -> bool:
        """Start a capture session without local wake-word detection.

        Used by compatibility bridges where the upstream device/button
        already decided that recording should begin, and by the console
        microphone test. When `force` is True the resulting turn skips the
        directed/intelligible drop so the pipeline runs through to a reply
        even on non-directed speech.
        """
        self._ensure_satellite(satellite_id)
        if not self._state.can_accept_wake():
            return False
        rb = self._ring.get(satellite_id)
        prebuffer = rb.extract_last(self._config.audio.prebuffer_seconds) if rb else b""
        await self._begin_capture(satellite_id, prebuffer, wake_triggered=False)
        self._capture_force = force
        return True

    async def start_wake_stream(self, satellite_id: str) -> bool:
        """Prime a satellite for *ambient wake-word streaming* (ORCH-R38).

        Used by the console microphone "wake word" test. Unlike
        `start_capture` (which opens a capture immediately), this only
        ensures the satellite's ring buffer + wake engine exist, so that
        subsequently streamed frames run through real wake-word detection in
        `on_audio_frame` — exactly the external-device path. A wake hit then
        drives the full pipeline (capture → AU → gateway → TTS → playback),
        with the normal directed/intelligible decision applying. Returns
        False when the server cannot currently accept a wake (busy / not
        idle), so the caller can surface it.
        """
        if not self._state.can_accept_wake():
            return False
        self._ensure_satellite(satellite_id)
        return True

    async def end_capture(self, satellite_id: str) -> bool:
        """Force-finalize an in-flight capture for `satellite_id`.

        Used by the console microphone "stop": seals whatever audio was
        streamed (without waiting for silence end-pointing) and runs the
        turn on its own task, exactly as the frame path does when the
        capture completes naturally. Returns ``False`` when there is no
        matching active capture.
        """
        if (
            self._capture is None
            or self._capture_satellite != satellite_id
            or self._state.state != RuntimeState.CAPTURING
        ):
            return False
        session, was_followup, force = self._detach_capture()
        self._turn_task = asyncio.create_task(self._run_turn(session, was_followup, force))
        return True

    def drop_satellite(self, satellite_id: str) -> None:
        """Forget a satellite's rolling buffer + wake engine.

        Used after a console-mic session: the mic streams only while
        recording, so a *persistent* ring buffer would feed the stale
        tail of the previous utterance into the next capture's pre-roll.
        Dropping it makes the next `start_capture` rebuild a clean buffer.
        Safe to call mid-turn — the in-flight turn works from the already
        sealed clip, not the ring.
        """
        self._ring.pop(satellite_id, None)
        self._wake.pop(satellite_id, None)

    # --- main loop ------------------------------------------------------

    async def run(self) -> None:
        while True:
            evt = await self._wake_q.get()
            try:
                await self._handle_wake(evt)
            except Exception as e:
                log.exception("wake handling failed: %s", e)
                await self._recover_from_exception(e)

    async def wait_turn(self) -> None:
        """Await the in-flight turn task, if any.

        Diagnostic/test helper: turn processing is detached from the
        frame path (ORCH-R37), so callers that need the turn outcome
        must await it explicitly.
        """
        task = self._turn_task
        if task is not None:
            await task

    # --- handlers -------------------------------------------------------

    async def _recover_from_exception(self, e: Exception) -> None:
        # The exception may have fired before state moved off
        # IDLE; IDLE -> ERROR is not in the allowed transition
        # table, so only route through ERROR if we're already
        # in a recoverable mid-turn state.
        self._broadcast_event("error", {"code": "INTERNAL", "detail": str(e)})
        if self._state.state != RuntimeState.IDLE:
            self._state.transition(RuntimeState.ERROR, reason=str(e))
            self._state.transition(RuntimeState.IDLE)
        await self._force_idle_reset()

    async def _handle_wake(self, evt: WakeEvent) -> None:
        if not self._state.can_accept_wake():
            return
        self._broadcast_event(
            "wake",
            {
                "phrase": evt.phrase_id,
                "confidence": evt.confidence,
                "timestamp": evt.timestamp.isoformat(),
            },
        )
        rb = self._ring.get(evt.satellite_id)
        prebuffer = rb.extract_last(self._config.audio.prebuffer_seconds) if rb else b""
        await self._begin_capture(evt.satellite_id, prebuffer, timestamp=evt.timestamp, wake_triggered=True)

    async def _begin_capture(
        self,
        satellite_id: str,
        prebuffer: bytes,
        *,
        timestamp=None,
        wake_triggered: bool = False,
    ) -> None:
        self._capture_wake_triggered = wake_triggered
        self._state.record_wake(timestamp or datetime.now(UTC))
        self._state.transition(RuntimeState.WAKE_HIT)

        silence = SilenceDetector(
            SilenceParams(
                fixed_threshold=self._config.audio.silence.fixed_threshold,
                speech_peak_threshold=self._config.audio.silence.speech_peak_threshold,
                silence_ratio=self._config.audio.silence.silence_ratio,
                silence_duration_ms=self._config.audio.silence.silence_duration_ms,
                smoothing_alpha=self._config.audio.silence.smoothing_alpha,
            )
        )
        self._capture = CaptureSession(
            satellite_id=satellite_id,
            room_id=self._config.room.id,
            prebuffer=prebuffer,
            params=CaptureParams(
                sample_rate_hz=16000,
                min_speech_ms=self._config.audio.min_speech_ms,
                max_utterance_seconds=self._config.audio.max_utterance_seconds,
            ),
            silence=silence,
        )
        self._capture_satellite = satellite_id
        self._state.transition(RuntimeState.CAPTURING)
        if self._signals is not None:
            await self._signals.notify_capture_started(wake_triggered=wake_triggered)

    def _detach_capture(self) -> tuple[CaptureSession, bool]:
        """Synchronously take ownership of the completed session.

        Clears all in-flight capture markers before the turn task
        starts so frames arriving in the interim fall through to the
        (gated) wake path instead of re-finalizing.
        """
        session = self._capture
        assert session is not None
        was_followup = self._capture_is_conversation_followup
        force = self._capture_force
        self._capture = None
        self._capture_satellite = None
        self._capture_wake_triggered = False
        self._capture_is_conversation_followup = False
        self._capture_force = False
        return session, was_followup, force

    async def _run_turn(
        self, session: CaptureSession, was_followup: bool, force: bool = False
    ) -> None:
        """Drive one sealed capture through the full turn (ORCH-R37)."""
        try:
            await self._finalize_capture(session, was_followup, force)
        except Exception as e:
            log.exception("turn processing failed: %s", e)
            await self._recover_from_exception(e)

    async def _finalize_capture(
        self, session: CaptureSession, was_followup: bool, force: bool = False
    ) -> None:
        status, clip = session.seal()
        if status == CaptureResult.TOO_SHORT or clip is None:
            if was_followup:
                # CONV-R33: conversation follow-up that yielded no speech
                # is the natural end of the chain, not a fault.
                await self._abort_turn("conversation_too_short", soft=True)
                self._broadcast_conversation_event("end", 0)
                return
            await self._abort_turn("capture_too_short")
            return
        await self._notify_processing_started()
        self._state.transition(RuntimeState.PROCESSING)
        await self._process_clip(clip, was_followup=was_followup, force=force)

    async def _fail_capture(self, reason: str) -> None:
        was_followup = self._capture_is_conversation_followup
        self._capture = None
        self._capture_satellite = None
        self._capture_wake_triggered = False
        self._capture_is_conversation_followup = False
        self._capture_force = False
        await self._abort_turn(reason)
        if was_followup:
            self._broadcast_conversation_event("end", 0)

    async def _abort_turn(self, reason: str, *, soft: bool = False) -> None:
        """Route the in-flight turn through `* → ERROR → IDLE`.

        `soft=True` is for legitimate non-commands (dropped non-directed
        speech, NO_REPLY, silent conversation follow-up): the signal
        sink gets `notify_turn_finished` and no `error` event is
        broadcast. Hard aborts follow ORCH-R35: `notify_turn_error`
        *before* the ERROR transition, `force_idle_reset` after IDLE.
        """
        if soft:
            await self._notify_turn_finished()
        else:
            await self._notify_error(reason)
            self._broadcast_event("error", {"code": reason, "detail": reason})
        self._state.transition(RuntimeState.ERROR, reason=reason)
        self._state.transition(RuntimeState.IDLE)
        await self._force_idle_reset()

    def _broadcast_conversation_event(self, phase: str, depth: int) -> None:
        if self._broadcast_conversation is None:
            return
        try:
            self._broadcast_conversation(phase, depth)
        except Exception:  # pragma: no cover - broadcaster owns its errors
            pass

    def _broadcast_event(self, event_type: str, payload: dict) -> None:
        if self._broadcast is None:
            return
        try:
            self._broadcast(event_type, payload)
        except Exception:  # pragma: no cover - broadcaster owns its errors
            pass

    def _log_loudness_sample(self, rms: float) -> None:
        """Log (and broadcast) a periodic ambient-loudness sample plus the
        profile it maps to, so an operator can tune the thresholds."""
        th = self._config.playback.auto_volume.thresholds
        name = profile_for_loudness(rms, quiet_max=th.quiet_max, normal_max=th.normal_max)
        scene = scene_for_profile(name)
        log.info(
            "room loudness rms=%.1f → profile %r (%s) (auto_volume=%s)",
            rms,
            name,
            scene,
            self._config.playback.auto_volume.enabled,
        )
        self._broadcast_event(
            "loudness", {"rms": round(rms, 1), "profile": name, "scene": scene}
        )

    async def _notify_processing_started(self) -> None:
        if self._signals is not None:
            await self._signals.notify_processing_started()

    async def _notify_tts_started(self, text: str) -> None:
        if self._signals is not None:
            await self._signals.notify_tts_started(text)

    async def _notify_turn_finished(self) -> None:
        if self._signals is not None:
            await self._signals.notify_turn_finished()

    async def _notify_error(self, detail: str) -> None:
        if self._signals is not None:
            await self._signals.notify_turn_error(detail)

    async def _force_idle_reset(self) -> None:
        if self._signals is not None:
            await self._signals.force_idle_reset()

    async def _process_clip(
        self, clip: CaptureClip, *, was_followup: bool = False, force: bool = False
    ) -> None:
        if self._au is None:
            # Degraded: the selected AU backend is unusable (missing
            # section/secret) — the stage refuses to run (architecture §7).
            log.warning("AU backend unavailable (degraded); dropping turn")
            await self._abort_turn("au_unavailable")
            return
        history_entries = self._build_history_entries()
        effective_prompt = assemble_au_prompt(self._config, history_entries=history_entries)
        au_start = time.monotonic()
        try:
            au_clip = AudioClip(
                pcm16=clip.pcm16,
                sample_rate_hz=clip.sample_rate_hz,
                captured_at=clip.captured_at,
                duration_ms=clip.duration_ms,
                satellite_id=clip.satellite_id,
                room_id=clip.room_id,
            )
            au = await self._au.understand(au_clip, effective_prompt=effective_prompt)
            au_ms = (time.monotonic() - au_start) * 1000.0
            log.info("Gemini AU parsed=%s", au.model_dump_json())
        except BackendError as e:
            au_ms = (time.monotonic() - au_start) * 1000.0
            log.warning("AU backend error: %s", e)
            await self._abort_turn(f"au_error:{e.code}")
            return

        await self._process_understanding(
            au,
            satellite_id=clip.satellite_id,
            captured_at=clip.captured_at,
            is_followup=was_followup,
            force=force,
            au_ms=au_ms,
        )

    async def _process_understanding(
        self,
        au: AudioUnderstanding,
        *,
        satellite_id: str,
        captured_at: datetime,
        allow_followup: bool = True,
        force: bool = False,
        au_ms: float = 0.0,
        is_followup: bool = False,
    ) -> None:
        """Post-detection pipeline shared by real captures and injected
        test turns: record understanding, drop non-directed /
        unintelligible speech, build the voice event, call the gateway,
        and respond. Split out of `_process_clip` so `inject_understanding`
        can feed a *simulated* `au` through the identical path."""
        self._state.record_understanding(au.heard, au.speaker, au.scene)
        self._broadcast_event(
            "transcript",
            {"transcript": au.heard, "speaker": au.speaker, "scene": au.scene},
        )

        if not force and (
            not au.is_intelligible_speech or not au.is_directed_at_assistant
        ):
            log.info(
                "drop turn (intelligible=%s directed=%s)",
                au.is_intelligible_speech,
                au.is_directed_at_assistant,
            )
            await self._abort_turn("not_directed_or_unintelligible", soft=True)
            return

        au_route = "home" if (au.route or "").strip().lower() == "home" else "main"
        home_ms = 0.0
        main_ms = 0.0
        final_route = au_route
        reply: GatewayReply | None = None

        if is_followup and self._turn_history:
            route = self._turn_history[-1][2]
            reason = "followup"
        elif self._home is None:
            route = "main"
            reason = "disabled"
        elif au_route == "home":
            route = "home"
            reason = "home"
        else:
            route = "main"
            reason = "main"

        if self._home is not None and route == "home":
            home_start = time.monotonic()
            try:
                reply = await self._home.submit(au.heard, au)
                home_ms = (time.monotonic() - home_start) * 1000.0
                if self._is_pass_reply(reply.text):
                    final_route = "main"
                    reason = "pass"
                    reply = None
                else:
                    reason = "home"
            except GatewayTimeout as e:
                home_ms = (time.monotonic() - home_start) * 1000.0
                log.warning("home agent timeout: %s", e)
                final_route = "main"
                reason = "timeout"
            except GatewayError as e:
                home_ms = (time.monotonic() - home_start) * 1000.0
                log.warning("home agent error: %s", e)
                final_route = "main"
                reason = "error"

        if reply is None:
            main_start = time.monotonic()
            try:
                ev = build_voice_event(
                    au,
                    RoomContext(id=self._config.room.id, name=self._config.room.name),
                    captured_at,
                )
                reply = await self._gateway.submit_voice_event(
                    self._config.gateway.session_key, ev
                )
                main_ms = (time.monotonic() - main_start) * 1000.0
            except GatewayError as e:
                main_ms = (time.monotonic() - main_start) * 1000.0
                log.warning("gateway error: %s", e)
                await self._abort_turn(f"gateway_error:{e.code}")
                return

        self._record_turn(au.heard, final_route, reply.text)
        log.info(
            "route decision: au=%s final=%s reason=%s au_ms=%.1f home_ms=%.1f main_ms=%.1f",
            au_route,
            final_route,
            reason,
            au_ms,
            home_ms,
            main_ms,
        )

        await self._respond(
            reply, au, satellite_id=satellite_id, allow_followup=allow_followup
        )

    async def inject_understanding(
        self, au: AudioUnderstanding, *, satellite_id: str = "console-test"
    ) -> bool:
        """Run a *simulated* speech-detection result through the real
        pipeline (ORCH-R90).

        Treats `au` exactly as if the audio-understanding stage had
        produced it: drives `IDLE→WAKE_HIT→CAPTURING→PROCESSING`, then
        runs the shared `_process_understanding` path (directed filter →
        gateway → TTS → playback → cooldown) on a background task, so the
        caller is not held for playback. Conversation follow-up is
        disabled — there is no live microphone on the synthetic
        satellite. Returns ``False`` without side effects when the server
        is not ``IDLE`` (a real or test turn is already in flight).
        """
        if self._state.state != RuntimeState.IDLE:
            return False
        when = datetime.now(UTC)
        self._state.record_wake(when)
        self._state.transition(RuntimeState.WAKE_HIT)
        self._state.transition(RuntimeState.CAPTURING)
        await self._notify_processing_started()
        self._state.transition(RuntimeState.PROCESSING)
        self._turn_task = asyncio.create_task(self._run_injected(au, satellite_id, when))
        return True

    async def _run_injected(
        self, au: AudioUnderstanding, satellite_id: str, when: datetime
    ) -> None:
        try:
            await self._process_understanding(
                au, satellite_id=satellite_id, captured_at=when, allow_followup=False
            )
        except Exception as e:
            log.exception("injected turn failed: %s", e)
            await self._recover_from_exception(e)


    async def _select_playback_volume(self, au: AudioUnderstanding) -> int:
        """Resolve the active playback volume for this turn (ORCH-R40/R41).

        Three modes, driven by config:
          * `playback.profile_enabled == False` → manual: the runtime
            volume slider (`state.volume`) is the active volume; profiles
            are bypassed entirely.
          * profiles on, `auto_volume.enabled == False` → the operator's
            runtime profile choice (`ManualProfileSelector`).
          * profiles on, `auto_volume.enabled == True` → the profile
            chosen from the measured ambient loudness
            (`AutoProfileSelector`).

        In profile mode the chosen profile is reflected back into runtime
        state (`volume_profile` + `volume`) so the console / HA show the
        volume that is actually in effect.
        """
        pb = self._config.playback
        snap = self._state.snapshot()
        if not pb.profile_enabled:
            log.info("playback volume: manual slider %d%% (profiles disabled)", snap.volume)
            return snap.volume
        profile_name = await self._profiles.select(
            SelectionContext(
                default_profile=pb.default_profile,
                user_selected_profile=snap.volume_profile,
                measured_loudness=self._loudness.current_rms,
                quiet_max=pb.auto_volume.thresholds.quiet_max,
                normal_max=pb.auto_volume.thresholds.normal_max,
                last_scene_summary=au.scene,
                room_id=self._config.room.id,
            )
        )
        get_profile(profile_name)  # validate the name (raises for unknown)
        volume = pb.profile_volumes.volume_for(profile_name)
        log.info("playback volume: profile %r → %d%%", profile_name, volume)
        # Reflect the active profile into runtime state so the UI/HA match.
        self._state.set_volume_profile(profile_name)
        self._state.set_volume(volume)
        return volume

    async def _respond(
        self,
        reply: GatewayReply,
        au: AudioUnderstanding,
        *,
        satellite_id: str,
        allow_followup: bool = True,
    ) -> None:
        reply_text = reply.text
        if not reply_text or "NO_REPLY" in reply_text:
            # Soft-end: agent declined to respond. Close the turn
            # cleanly (notify_turn_finished, not _error) but route the
            # state through ERROR because PROCESSING → IDLE is not an
            # allowed direct transition. See docs/state-machine.md.
            await self._abort_turn("no_reply", soft=True)
            return
        if self._tts is None:
            # Degraded: the selected TTS backend is unusable — the
            # stage refuses to run (architecture §7).
            log.warning("TTS backend unavailable (degraded); dropping turn")
            await self._abort_turn("tts_unavailable")
            return
        self._state.transition(RuntimeState.RESPONDING)
        log.info("TTS emit text=%r", reply_text)
        await self._notify_tts_started(reply_text)
        try:
            tts = await self._tts.synthesize(TtsRequest(text=reply_text))
        except TtsError as e:
            log.warning("TTS error: %s", e)
            await self._abort_turn(f"tts_error:{e.code}")
            return

        # Pad short clips so the receiver has time to reach PLAYING before
        # the stream ends (MS-R25).  The padded duration replaces the TTS
        # estimate for the playback deadline.
        tts_audio, tts_expected_ms = await pad_mp3_clip(
            tts.audio, self._config.playback.min_clip_ms
        )
        # When no padding was needed, tts_audio is the original bytes and
        # tts_expected_ms == tts.duration_estimate_ms (or an equivalent
        # byte-length estimate).
        if tts_expected_ms and tts.duration_estimate_ms:
            tts_expected_ms = max(tts_expected_ms, tts.duration_estimate_ms or 0)

        url = self._media.publish(tts_audio, tts.mime)
        device = self._state.snapshot().output_device or self._config.playback.default_device
        if not device:
            await self._abort_turn("no_output_device")
            return

        volume = await self._select_playback_volume(au)
        self._broadcast_event("playback", {"phase": "start"})
        result = await self._player.play(
            device,
            url,
            content_type=tts.mime,
            volume=volume,
            # Bound the playback wait by the clip's length so a receiver that
            # reports IDLE late can't hold the turn (and LED) open (MS-R22).
            expected_ms=tts_expected_ms,
        )
        if not result.ok:
            self._broadcast_event("playback", {"phase": "fail"})
            await self._abort_turn(f"playback_failed:{result.detail}")
            return

        self._broadcast_event("playback", {"phase": "end"})
        await self._notify_turn_finished()
        self._state.transition(RuntimeState.COOLDOWN)
        await asyncio.sleep(self._config.playback.cooldown_seconds)
        await self._after_cooldown(
            satellite_id=satellite_id,
            conversation_continue=reply.conversation_continue,
            allow_followup=allow_followup,
        )

    async def _after_cooldown(
        self, *, satellite_id: str, conversation_continue: bool, allow_followup: bool = True
    ) -> None:
        """Branch the post-cooldown path on conversation mode (CONV-R30).

        The default route is COOLDOWN → IDLE with `force_block` on the
        wake gate. The conversation-continue route opens a fresh
        capture session for the same satellite without going through
        IDLE, bypassing the wake-word detector.
        """
        depth = self._state.conversation_depth
        if (
            allow_followup
            and conversation_continue
            and self._config.conversation.enabled
            and not self._state.snapshot().muted
            and self._state.snapshot().satellite_connected
            and depth + 1 <= self._config.conversation.max_consecutive_turns
        ):
            log.info("conversation continue (depth=%d→%d)", depth, depth + 1)
            await self._begin_conversation_followup(satellite_id)
            return
        # Chain ends (or never started). Force-block tail audio,
        # broadcast end if we were in a chain, transition to IDLE.
        self._cooldown.force_block()
        chain_was_active = depth > 0
        if (
            conversation_continue
            and self._config.conversation.enabled
            and depth + 1 > self._config.conversation.max_consecutive_turns
        ):
            log.info(
                "conversation chain limit reached (depth=%d, max=%d)",
                depth,
                self._config.conversation.max_consecutive_turns,
            )
        elif conversation_continue and self._state.snapshot().muted:
            log.info("conversation suppressed (muted)")
        elif (
            conversation_continue
            and not self._state.snapshot().satellite_connected
        ):
            log.info("conversation suppressed (satellite_disconnected)")
        self._state.transition(RuntimeState.IDLE)
        if chain_was_active:
            self._broadcast_conversation_event("end", 0)
        await self._force_idle_reset()

    async def _begin_conversation_followup(self, satellite_id: str) -> None:
        """Open a fresh capture for the same satellite without a wake.

        Called from `_after_cooldown` when the LLM has signalled
        conversation continuation. Uses zero-byte prebuffer (no wake
        event preceded it) and `wake_triggered=True` so the bridge
        re-flashes the listening LEDs (CONV-R60).
        """
        silence = SilenceDetector(
            SilenceParams(
                fixed_threshold=self._config.audio.silence.fixed_threshold,
                speech_peak_threshold=self._config.audio.silence.speech_peak_threshold,
                silence_ratio=self._config.audio.silence.silence_ratio,
                silence_duration_ms=self._config.audio.silence.silence_duration_ms,
                smoothing_alpha=self._config.audio.silence.smoothing_alpha,
            )
        )
        self._capture = CaptureSession(
            satellite_id=satellite_id,
            room_id=self._config.room.id,
            prebuffer=b"",
            params=CaptureParams(
                sample_rate_hz=16000,
                min_speech_ms=self._config.audio.min_speech_ms,
                max_utterance_seconds=self._config.audio.max_utterance_seconds,
            ),
            silence=silence,
        )
        self._capture_satellite = satellite_id
        self._capture_wake_triggered = True
        self._capture_is_conversation_followup = True
        self._state.transition(RuntimeState.CAPTURING)
        self._state.increment_conversation_depth()
        new_depth = self._state.conversation_depth
        if self._signals is not None:
            await self._signals.notify_capture_started(wake_triggered=True)
        self._broadcast_conversation_event("continue", new_depth)

    # --- helpers --------------------------------------------------------

    def effective_prompt_preview(self) -> str:
        """Return the fully assembled AU prompt for the console preview.

        If there is no live history, an example turn is used so the
        routing section is still visible to the operator.
        """
        entries = self._build_history_entries()
        if not entries:
            entries = [
                HistoryEntry(
                    age_seconds=25,
                    transcript="Und die Schlösser?",
                    route="home",
                    assistant_reply="Soll ich die beiden abschliessen?",
                )
            ]
        return assemble_au_prompt(self._config, history_entries=entries)

    def _build_history_entries(self) -> list[HistoryEntry]:
        """Build the recent-turn list used by the home-routing AU prompt.

        Only the most recent ``home_routing.history_turns`` turns that are
        still inside ``home_routing.followup_window_s`` are included.
        """
        cfg = self._config.home_routing
        now = time.monotonic()
        cutoff = now - cfg.followup_window_s
        recent = [t for t in self._turn_history if t[0] >= cutoff]
        selected = recent[-cfg.history_turns :]
        entries: list[HistoryEntry] = []
        for at, transcript, route, assistant_reply in selected:
            age_s = int(round(now - at))
            entries.append(
                HistoryEntry(
                    age_seconds=age_s,
                    transcript=transcript,
                    route=route,
                    assistant_reply=assistant_reply,
                )
            )
        return entries

    def _is_pass_reply(self, text: str | None) -> bool:
        """Check whether the home-agent reply is the configured pass-through token."""
        if not text:
            return False
        cleaned = re.sub(r"[^\w]+$", "", text.strip().lower())
        return cleaned == self._config.home_routing.pass_token.lower()

    def _record_turn(
        self, transcript: str, route: str, assistant_reply: str | None = None
    ) -> None:
        """Record a completed voice turn in the in-memory history ring."""
        self._turn_history.append(
            (time.monotonic(), transcript, route, assistant_reply or "")
        )

    def _ensure_satellite(self, satellite_id: str) -> None:
        if satellite_id not in self._ring:
            self._ring[satellite_id] = RingBuffer(
                sample_rate_hz=16000,
                seconds=self._config.audio.ring_buffer_seconds,
            )
        if satellite_id not in self._wake:
            try:
                engine = self._wake_factory(satellite_id)
            except Exception as e:
                log.warning("wake engine unavailable for %s: %s", satellite_id, e)
            else:
                self._wake[satellite_id] = engine
