"""Otto Voice — constants."""
from __future__ import annotations

DOMAIN = "otto_voice"

# Config keys
CONF_BASE_URL = "voice_server_base_url"
CONF_GATEWAY_PROVIDER = "gateway_provider"
CONF_GATEWAY_BASE_URL = "gateway_base_url"
CONF_GATEWAY_TOKEN = "gateway_token"
CONF_GATEWAY_SESSION = "gateway_session_key"
CONF_GATEWAY_AGENT_TARGET = "gateway_agent_target"
CONF_GATEWAY_MESSAGE_CHANNEL = "gateway_message_channel"
CONF_GATEWAY_MODEL_OVERRIDE = "gateway_backend_model_override"
CONF_AU_BACKEND = "audio_understanding_backend"
CONF_TTS_BACKEND = "speech_synthesis_backend"
CONF_GEMINI_KEY = "gemini_api_key"
CONF_ELEVENLABS_KEY = "elevenlabs_api_key"
CONF_ELEVENLABS_VOICE = "elevenlabs_voice_id"
CONF_ESPHOME_HOST = "esphome_host"
CONF_ESPHOME_PORT = "esphome_port"
CONF_ESPHOME_UDP_PORT = "esphome_udp_port"
CONF_ESPHOME_MDNS_TIMEOUT_S = "esphome_mdns_timeout_s"
CONF_ESPHOME_PASSWORD = "esphome_password"
CONF_ESPHOME_NOISE_PSK = "esphome_noise_psk"
CONF_ESPHOME_SATELLITE_ID = "esphome_satellite_id"
CONF_DEFAULT_OUTPUT_DEVICE = "default_output_device"
CONF_DEFAULT_VOLUME_PROFILE = "default_volume_profile"
CONF_ROOM_NAME = "room_name"

GATEWAY_PROVIDERS = ["openclaw", "hermes"]
AU_BACKENDS = ["gemini"]
TTS_BACKENDS = ["elevenlabs", "gemini", "piper"]
VOLUME_PROFILES = ["silent", "quiet", "normal", "loud"]
