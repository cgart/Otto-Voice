"""Wake-word detection.

Spec §7. v1 uses openWakeWord with the model file specified in config.
A small abstraction layer (WakeWordEngine) lets us:

- swap in a fake engine for tests,
- swap in a different real engine later (Porcupine, etc.).

openWakeWord itself accepts numpy int16 audio at 16 kHz and runs an
ONNX model under the hood. Its expected window is 80 ms (1280 samples).
We feed it whatever frames we receive; the engine maintains its own
internal buffer.
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from typing import Protocol

import numpy as np

from ..core.events import WakeEvent

log = logging.getLogger(__name__)

# Wake scores at/above this floor but below the trigger threshold are logged
# at DEBUG ("near-miss") so an operator can watch the score stream and tune
# `wakeword.confidence_threshold` from the console's audio_processing lane,
# without flooding INFO with the per-frame ~0.0 scores of silence.
_WAKE_NEAR_MISS_FLOOR = 0.1


class WakeWordEngine(Protocol):
    """Anything that turns PCM16 audio into wake events."""

    def feed(self, pcm16: bytes) -> WakeEvent | None: ...
    def reset(self) -> None: ...


class FakeWakeEngine:
    """Test engine: emits a wake event when `trigger()` has been
    called, on the next `feed()` call."""

    def __init__(self, satellite_id: str = "test", phrase_id: str = "ok_otto") -> None:
        self.satellite_id = satellite_id
        self.phrase_id = phrase_id
        self._armed = False

    def trigger(self) -> None:
        self._armed = True

    def feed(self, pcm16: bytes) -> WakeEvent | None:
        if self._armed:
            self._armed = False
            return WakeEvent(
                satellite_id=self.satellite_id,
                phrase_id=self.phrase_id,
                confidence=1.0,
            )
        return None

    def reset(self) -> None:
        self._armed = False


class OpenWakeWordEngine:
    """Real engine wrapping openWakeWord."""

    def __init__(
        self,
        *,
        satellite_id: str,
        model_path: str,
        phrase_id: str,
        confidence_threshold: float,
    ) -> None:
        # Imported lazily so unit tests don't need onnxruntime/oww
        # available at collection time.
        from openwakeword.model import Model  # type: ignore

        self.satellite_id = satellite_id
        self.phrase_id = phrase_id
        self._threshold = confidence_threshold
        # openWakeWord defaults to the tflite framework and rejects an
        # .onnx model whenever the tflite runtime (ai-edge-litert, a hard
        # openwakeword dependency) is importable. Select the framework
        # from the model file extension so our .onnx model loads.
        inference_framework = "onnx" if model_path.endswith(".onnx") else "tflite"
        self._model = Model(
            wakeword_models=[model_path],
            inference_framework=inference_framework,
        )
        self._key = next(iter(self._model.models.keys()))

    def feed(self, pcm16: bytes) -> WakeEvent | None:
        if not pcm16:
            return None
        arr = np.frombuffer(pcm16, dtype=np.int16)
        # openwakeword.predict returns dict[str, float] of last scores
        scores = self._model.predict(arr)
        score = float(scores.get(self._key, 0.0))
        if score >= self._threshold:
            # Subsystem-level visibility (Control Web Console
            # "audio_processing" lane).
            log.info(
                "wake word %r DETECTED: confidence=%.3f (threshold=%.3f) on %s",
                self.phrase_id,
                score,
                self._threshold,
                self.satellite_id,
            )
            self._model.reset()
            return WakeEvent(
                satellite_id=self.satellite_id,
                phrase_id=self.phrase_id,
                confidence=score,
            )
        if score >= _WAKE_NEAR_MISS_FLOOR:
            # Below the trigger threshold but worth seeing for tuning.
            log.debug(
                "wake word %r near-miss: confidence=%.3f (threshold=%.3f) on %s",
                self.phrase_id,
                score,
                self._threshold,
                self.satellite_id,
            )
        return None

    def reset(self) -> None:
        self._model.reset()


class CooldownGate:
    """Filters wake events that happen during cooldown.

    Externally owned by the orchestrator; the wake engine itself does
    not know about cooldown.
    """

    def __init__(self, cooldown_seconds: float) -> None:
        self._cooldown = cooldown_seconds
        self._last_emit: float = 0.0

    def admit(self, now: float | None = None) -> bool:
        t = time.monotonic() if now is None else now
        if t - self._last_emit < self._cooldown:
            return False
        self._last_emit = t
        return True

    def force_block(self, now: float | None = None) -> None:
        self._last_emit = time.monotonic() if now is None else now

    @property
    def cooldown_seconds(self) -> float:
        return self._cooldown
