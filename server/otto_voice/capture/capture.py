"""Active utterance capture session.

Spec §8.1, §8.3. Owned by the orchestrator; one in-flight session at a
time per satellite.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone

from ..core.events import CaptureClip
from .silence import SilenceDetector


@dataclass(slots=True)
class CaptureParams:
    sample_rate_hz: int = 16000
    min_speech_ms: int = 300
    max_utterance_seconds: int = 10


class CaptureResult:
    OK = "ok"
    TOO_SHORT = "too_short"
    TIMEOUT = "timeout"


class CaptureSession:
    def __init__(
        self,
        *,
        satellite_id: str,
        room_id: str,
        prebuffer: bytes,
        params: CaptureParams,
        silence: SilenceDetector,
        captured_at: datetime | None = None,
    ) -> None:
        self.satellite_id = satellite_id
        self.room_id = room_id
        self._params = params
        self._silence = silence
        self._captured_at = captured_at or datetime.now(timezone.utc)
        # Seal the prebuffer into the buffer at session-open. Live
        # frames are appended afterwards.
        self._chunks: list[bytes] = [prebuffer] if prebuffer else []
        self._live_bytes = 0  # bytes added AFTER prebuffer
        # Feed prebuffer through silence detector so its peak/smoothed
        # values aren't surprised by the first live frame.
        if prebuffer:
            self._silence.update(prebuffer)

    # --- ingest ----------------------------------------------------------

    def feed(self, pcm16: bytes) -> None:
        if not pcm16:
            return
        self._chunks.append(pcm16)
        self._live_bytes += len(pcm16)
        self._silence.update(pcm16)

    # --- queries ---------------------------------------------------------

    @property
    def live_duration_ms(self) -> float:
        samples = self._live_bytes // 2
        return samples / self._params.sample_rate_hz * 1000.0

    @property
    def total_bytes(self) -> int:
        return sum(len(c) for c in self._chunks)

    def is_timeout(self) -> bool:
        return self.live_duration_ms >= self._params.max_utterance_seconds * 1000

    def is_done(self) -> bool:
        return self._silence.should_stop() or self.is_timeout()

    # --- finalize --------------------------------------------------------

    def seal(self) -> tuple[str, CaptureClip | None]:
        """Return (status, clip-or-None).

        - "too_short": speech below min, no clip emitted.
        - "ok"/"timeout": clip emitted.
        """
        if self._silence.speech_duration_ms < self._params.min_speech_ms:
            return CaptureResult.TOO_SHORT, None
        pcm = b"".join(self._chunks)
        duration_ms = (len(pcm) // 2) / self._params.sample_rate_hz * 1000.0
        clip = CaptureClip(
            satellite_id=self.satellite_id,
            pcm16=pcm,
            sample_rate_hz=self._params.sample_rate_hz,
            duration_ms=int(duration_ms),
            captured_at=self._captured_at,
            room_id=self.room_id,
        )
        status = CaptureResult.TIMEOUT if self.is_timeout() else CaptureResult.OK
        return status, clip
