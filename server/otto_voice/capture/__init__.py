"""Otto Voice capture: rolling audio buffer + wake-word detection + utterance assembly."""

from .capture import CaptureParams, CaptureResult, CaptureSession
from .ringbuffer import RingBuffer
from .silence import SilenceDetector, SilenceParams, rms_energy
from .wakeword import (
    CooldownGate,
    FakeWakeEngine,
    OpenWakeWordEngine,
    WakeWordEngine,
)

__all__ = [
    "CaptureParams",
    "CaptureResult",
    "CaptureSession",
    "CooldownGate",
    "FakeWakeEngine",
    "OpenWakeWordEngine",
    "RingBuffer",
    "SilenceDetector",
    "SilenceParams",
    "WakeWordEngine",
    "rms_energy",
]
