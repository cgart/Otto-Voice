"""Otto Voice — constants."""
from __future__ import annotations

DOMAIN = "otto_voice"

# Config keys
CONF_BASE_URL = "voice_server_base_url"
CONF_OPENCLAW_BASE_URL = "openclaw_base_url"
CONF_OPENCLAW_TOKEN = "openclaw_gateway_token"
CONF_OPENCLAW_SESSION = "openclaw_session_key"
CONF_AU_BACKEND = "audio_understanding_backend"
CONF_TTS_BACKEND = "speech_synthesis_backend"
CONF_GEMINI_KEY = "gemini_api_key"
CONF_ELEVENLABS_KEY = "elevenlabs_api_key"
CONF_ELEVENLABS_VOICE = "elevenlabs_voice_id"
CONF_DEFAULT_OUTPUT_DEVICE = "default_output_device"
CONF_DEFAULT_VOLUME_PROFILE = "default_volume_profile"
CONF_ROOM_NAME = "room_name"

AU_BACKENDS = ["gemini"]
TTS_BACKENDS = ["elevenlabs", "gemini", "piper"]
VOLUME_PROFILES = ["silent", "quiet", "normal", "loud"]
