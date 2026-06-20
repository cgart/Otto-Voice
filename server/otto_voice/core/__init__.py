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
    ConversationConfig,
    ElevenLabsTtsConfig,
    GatewayConfig,
    GeminiAuConfig,
    GeminiTtsConfig,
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
    PROFILE_SCENES,
    PROFILES,
    AutoProfileSelector,
    ManualProfileSelector,
    ProfileSelector,
    SelectionContext,
    VolumeProfile,
    get_profile,
    profile_for_loudness,
    scene_for_profile,
)
from .state import IllegalTransition, RuntimeState, StateMachine, StateSnapshot
from .wav import pcm16_to_wav

__all__ = [
    "AudioConfig",
    "AudioUnderstandingConfig",
    "CaptureClip",
    "ConfigStore",
    "ControlApi",
    "ConversationConfig",
    "ElevenLabsTtsConfig",
    "GeminiAuConfig",
    "GeminiTtsConfig",
    "IllegalTransition",
    "IngestConfig",
    "IngestServer",
    "GatewayConfig",
    "AutoProfileSelector",
    "ManualProfileSelector",
    "PROFILES",
    "PROFILE_SCENES",
    "profile_for_loudness",
    "scene_for_profile",
    "PiperTtsConfig",
    "PlaybackConfig",
    "PlaybackEvent",
    "ProfileSelector",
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
