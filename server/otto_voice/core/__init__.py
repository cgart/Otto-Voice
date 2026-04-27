"""Otto Voice core: infrastructure shared by every other component.

Public API surfaces below let callers do
``from otto_voice.core import StateMachine, RuntimeConfig, RingBuffer, ...``
without poking at the individual submodules.
"""

from .api import ControlApi
from .config import (
    AudioConfig,
    AudioUnderstandingConfig,
    ConfigStore,
    ElevenLabsTtsConfig,
    GeminiAuConfig,
    GeminiTtsConfig,
    OpenClawConfig,
    PiperTtsConfig,
    PlaybackConfig,
    RoomConfig,
    RuntimeConfig,
    SilenceConfig,
    TtsConfig,
    WakeWordConfig,
)
from .events import CaptureClip, PlaybackEvent, SatelliteConnection, WakeEvent
from .ingest import IngestConfig, IngestServer
from .profiles import (
    PROFILES,
    ManualProfileSelector,
    ProfileSelector,
    SelectionContext,
    VolumeProfile,
    get_profile,
)
from .ringbuffer import RingBuffer
from .state import IllegalTransition, RuntimeState, StateMachine, StateSnapshot
from .wav import pcm16_to_wav

__all__ = [
    "AudioConfig",
    "AudioUnderstandingConfig",
    "CaptureClip",
    "ConfigStore",
    "ControlApi",
    "ElevenLabsTtsConfig",
    "GeminiAuConfig",
    "GeminiTtsConfig",
    "IllegalTransition",
    "IngestConfig",
    "IngestServer",
    "ManualProfileSelector",
    "OpenClawConfig",
    "PROFILES",
    "PiperTtsConfig",
    "PlaybackConfig",
    "PlaybackEvent",
    "ProfileSelector",
    "RingBuffer",
    "RoomConfig",
    "RuntimeConfig",
    "RuntimeState",
    "SatelliteConnection",
    "SelectionContext",
    "SilenceConfig",
    "StateMachine",
    "StateSnapshot",
    "TtsConfig",
    "VolumeProfile",
    "WakeEvent",
    "WakeWordConfig",
    "get_profile",
    "pcm16_to_wav",
]
