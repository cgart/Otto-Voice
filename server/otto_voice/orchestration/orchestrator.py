"""Orchestrator — wires everything together and drives the state machine.

Spec §5 end-to-end flow.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

from ..capture.capture import CaptureParams, CaptureResult, CaptureSession
from ..capture.ringbuffer import RingBuffer
from ..capture.silence import SilenceDetector, SilenceParams
from ..capture.wakeword import CooldownGate, WakeWordEngine
from ..core.config import RuntimeConfig
from ..core.events import CaptureClip, PlaybackEvent, WakeEvent
from ..core.profiles import (
    ManualProfileSelector,
    ProfileSelector,
    SelectionContext,
    get_profile,
)
from ..core.state import RuntimeState, StateMachine
from ..media_server import MediaServer
from ..media_server.backends.tts import TtsBackend, TtsError, TtsRequest
from ..media_server.playback import Player
from .backends.audio_understanding import (
    AudioClip,
    AudioUnderstanding,
    AudioUnderstandingBackend,
    BackendError,
)
from .backends.openclaw import (
    OpenClawConnector,
    OpenClawError,
    OpenClawReply,
    RoomContext,
    build_voice_event,
)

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
        wake_engine_factory,            # callable: () -> WakeWordEngine
        au_backend: AudioUnderstandingBackend,
        openclaw: OpenClawConnector,
        tts: TtsBackend,
        media: MediaServer,
        player: Player,
        profile_selector: ProfileSelector | None = None,
        signal_sink: TurnSignalSink | None = None,
        conversation_broadcaster=None,   # callable: (phase: str, depth: int) -> None
    ) -> None:
        self._state = state
        self._config = config
        self._wake_factory = wake_engine_factory
        self._au = au_backend
        self._openclaw = openclaw
        self._tts = tts
        self._media = media
        self._player = player
        self._profiles = profile_selector or ManualProfileSelector()
        self._signals = signal_sink
        self._broadcast_conversation = conversation_broadcaster

        # Per-satellite resources (v1: max one).
        self._ring: dict[str, RingBuffer] = {}
        self._wake: dict[str, WakeWordEngine] = {}
        self._cooldown: CooldownGate = CooldownGate(config.playback.cooldown_seconds)
        self._capture: CaptureSession | None = None
        self._capture_satellite: str | None = None
        self._capture_wake_triggered: bool = False
        # Tracks whether the current capture session is a conversation
        # follow-up, so `_finalize_capture` can apply the soft-end
        # semantics required by CONV-R33 when the user stays silent.
        self._capture_is_conversation_followup: bool = False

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
                self._fail_capture("satellite_disconnect")

    async def on_audio_frame(self, satellite_id: str, pcm16: bytes) -> None:
        rb = self._ring.get(satellite_id)
        if rb is None:
            return
        rb.append(pcm16)
        # If capturing, feed the active capture session.
        if self._capture is not None and self._capture_satellite == satellite_id:
            self._capture.feed(pcm16)
            if self._capture.is_done():
                await self._finalize_capture()
            return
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

    async def start_capture(self, satellite_id: str) -> bool:
        """Start a capture session without local wake-word detection.

        Used by compatibility bridges where the upstream device/button
        already decided that recording should begin.
        """
        self._ensure_satellite(satellite_id)
        if not self._state.can_accept_wake():
            return False
        rb = self._ring.get(satellite_id)
        prebuffer = rb.extract_last(self._config.audio.prebuffer_seconds) if rb else b""
        await self._begin_capture(satellite_id, prebuffer, wake_triggered=False)
        return True

    # --- main loop ------------------------------------------------------

    async def run(self) -> None:
        while True:
            evt = await self._wake_q.get()
            try:
                await self._handle_wake(evt)
            except Exception as e:
                log.exception("wake handling failed: %s", e)
                # The exception may have fired before state moved off
                # IDLE; IDLE -> ERROR is not in the allowed transition
                # table, so only route through ERROR if we're already
                # in a recoverable mid-turn state.
                if self._state.state != RuntimeState.IDLE:
                    self._state.transition(RuntimeState.ERROR, reason=str(e))
                    self._state.transition(RuntimeState.IDLE)
                await self._force_idle_reset()

    # --- handlers -------------------------------------------------------

    async def _handle_wake(self, evt: WakeEvent) -> None:
        if not self._state.can_accept_wake():
            return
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
        self._state.record_wake(timestamp or datetime.now(timezone.utc))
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

    async def _finalize_capture(self) -> None:
        if self._capture is None:
            return
        status, clip = self._capture.seal()
        self._capture = None
        self._capture_satellite = None
        self._capture_wake_triggered = False
        was_followup = self._capture_is_conversation_followup
        self._capture_is_conversation_followup = False
        if status == CaptureResult.TOO_SHORT or clip is None:
            if was_followup:
                # CONV-R33: conversation follow-up that yielded no speech
                # is the natural end of the chain, not a fault.
                await self._notify_turn_finished()
                self._state.transition(
                    RuntimeState.ERROR, reason="conversation_too_short"
                )
                self._state.transition(RuntimeState.IDLE)
                self._broadcast_conversation_event("end", 0)
                await self._force_idle_reset()
                return
            await self._notify_error("capture_too_short")
            self._state.transition(RuntimeState.ERROR, reason="capture_too_short")
            self._state.transition(RuntimeState.IDLE)
            await self._force_idle_reset()
            return
        await self._notify_processing_started()
        self._state.transition(RuntimeState.PROCESSING)
        await self._process_clip(clip)

    def _fail_capture(self, reason: str) -> None:
        was_followup = self._capture_is_conversation_followup
        self._capture = None
        self._capture_satellite = None
        self._capture_wake_triggered = False
        self._capture_is_conversation_followup = False
        self._state.transition(RuntimeState.ERROR, reason=reason)
        self._state.transition(RuntimeState.IDLE)
        if was_followup:
            self._broadcast_conversation_event("end", 0)

    def _broadcast_conversation_event(self, phase: str, depth: int) -> None:
        if self._broadcast_conversation is None:
            return
        try:
            self._broadcast_conversation(phase, depth)
        except Exception:  # pragma: no cover - broadcaster owns its errors
            pass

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

    async def _process_clip(self, clip: CaptureClip) -> None:
        try:
            au_clip = AudioClip(
                pcm16=clip.pcm16,
                sample_rate_hz=clip.sample_rate_hz,
                captured_at=clip.captured_at,
                duration_ms=clip.duration_ms,
                satellite_id=clip.satellite_id,
                room_id=clip.room_id,
            )
            au = await self._au.understand(au_clip)
            log.info("Gemini AU parsed=%s", au.model_dump_json())
        except BackendError as e:
            log.warning("AU backend error: %s", e)
            await self._notify_error(f"au_error:{e.code}")
            self._state.transition(RuntimeState.ERROR, reason=f"au_error:{e.code}")
            self._state.transition(RuntimeState.IDLE)
            await self._force_idle_reset()
            return

        if not au.is_intelligible_speech or not au.is_directed_at_assistant:
            log.info(
                "drop turn (intelligible=%s directed=%s)",
                au.is_intelligible_speech,
                au.is_directed_at_assistant,
            )
            self._state.record_understanding(au.heard, au.speaker, au.scene)
            await self._notify_turn_finished()
            self._state.transition(RuntimeState.ERROR, reason="not_directed_or_unintelligible")
            self._state.transition(RuntimeState.IDLE)
            await self._force_idle_reset()
            return

        self._state.record_understanding(au.heard, au.speaker, au.scene)

        try:
            ev = build_voice_event(
                au,
                RoomContext(id=self._config.room.id, name=self._config.room.name),
                clip.captured_at,
            )
            reply = await self._openclaw.submit_voice_event(
                self._config.openclaw.session_key, ev
            )
        except OpenClawError as e:
            log.warning("OpenClaw error: %s", e)
            await self._notify_error(f"openclaw_error:{e.code}")
            self._state.transition(RuntimeState.ERROR, reason=f"openclaw_error:{e.code}")
            self._state.transition(RuntimeState.IDLE)
            await self._force_idle_reset()
            return

        await self._respond(reply, au, satellite_id=clip.satellite_id)

    async def _respond(
        self,
        reply: OpenClawReply,
        au: AudioUnderstanding,
        *,
        satellite_id: str,
    ) -> None:
        reply_text = reply.text
        if not reply_text or "NO_REPLY" in reply_text:
            # Soft-end: OpenClaw declined to respond. Close the turn
            # cleanly (notify_turn_finished, not _error) but route the
            # state through ERROR because PROCESSING → IDLE is not an
            # allowed direct transition. See docs/state-machine.md.
            await self._notify_turn_finished()
            self._state.transition(RuntimeState.ERROR, reason="no_reply")
            self._state.transition(RuntimeState.IDLE)
            await self._force_idle_reset()
            return
        self._state.transition(RuntimeState.RESPONDING)
        log.info("TTS emit text=%r", reply_text)
        await self._notify_tts_started(reply_text)
        try:
            tts = await self._tts.synthesize(TtsRequest(text=reply_text))
        except TtsError as e:
            log.warning("TTS error: %s", e)
            await self._notify_error(f"tts_error:{e.code}")
            self._state.transition(RuntimeState.ERROR, reason=f"tts_error:{e.code}")
            self._state.transition(RuntimeState.IDLE)
            await self._force_idle_reset()
            return

        url = self._media.publish(tts.audio, tts.mime)
        device = self._state.snapshot().output_device or self._config.playback.default_device
        if not device:
            await self._notify_error("no_output_device")
            self._state.transition(RuntimeState.ERROR, reason="no_output_device")
            self._state.transition(RuntimeState.IDLE)
            await self._force_idle_reset()
            return

        profile_name = await self._profiles.select(
            SelectionContext(
                default_profile=self._config.playback.default_profile,
                last_scene_summary=au.scene,
                room_id=self._config.room.id,
            )
        )
        profile = get_profile(profile_name)
        result = await self._player.play(
            device, url, content_type=tts.mime, volume=profile.volume
        )
        if not result.ok:
            await self._notify_error(f"playback_failed:{result.detail}")
            self._state.transition(RuntimeState.ERROR, reason=f"playback_failed:{result.detail}")
            self._state.transition(RuntimeState.IDLE)
            await self._force_idle_reset()
            return

        await self._notify_turn_finished()
        self._state.transition(RuntimeState.COOLDOWN)
        await asyncio.sleep(self._config.playback.cooldown_seconds)
        await self._after_cooldown(
            satellite_id=satellite_id,
            conversation_continue=reply.conversation_continue,
        )

    async def _after_cooldown(
        self, *, satellite_id: str, conversation_continue: bool
    ) -> None:
        """Branch the post-cooldown path on conversation mode (CONV-R30).

        The default route is COOLDOWN → IDLE with `force_block` on the
        wake gate. The conversation-continue route opens a fresh
        capture session for the same satellite without going through
        IDLE, bypassing the wake-word detector.
        """
        depth = self._state.conversation_depth
        if (
            conversation_continue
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
