"""Otto Voice media_server: TTS + one-shot MP3 HTTP + Chromecast playback."""

from .playback import ChromecastPlayer, FakePlayer, PlaybackResult, Player
from .server import MediaConfig, MediaServer, _detect_lan_address

__all__ = [
    "ChromecastPlayer",
    "FakePlayer",
    "MediaConfig",
    "MediaServer",
    "PlaybackResult",
    "Player",
    "_detect_lan_address",
]
