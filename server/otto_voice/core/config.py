"""Effective runtime configuration model + persistence.

The voice server starts in UNCONFIGURED. HA pushes the full config via
POST /bootstrap. We persist it to /config/runtime.json (mode 0600) so
restarts survive without HA being reachable.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, ValidationError


class GatewayConfig(BaseModel):
    """Agent-backend gateway configuration.

    Selects which upstream Gateway provider the connector talks to via
    `gateway_provider`. The OpenClaw-specific fields (``agent_target``,
    ``message_channel``, ``backend_model_override``) are ignored by
    the Hermes provider — the Hermes API server selects the actual
    LLM server-side. See ORCH-R60..R69.
    """

    gateway_provider: Literal["openclaw", "hermes"] = "openclaw"
    base_url: str
    gateway_token: str
    session_key: str
    agent_target: str = "openclaw/default"
    message_channel: str | None = "telegram"
    backend_model_override: str | None = None
    # Per-call budget for the agent reply. The agent (LLM) leg is the
    # slowest part of a turn — context recall + generation — so this is
    # generous and tunable. A turn is aborted (GatewayTimeout) if the
    # gateway does not reply within it.
    timeout_ms: int = Field(12000, ge=1000, le=120000)
    # Hermes-only chat context. `session_key` (above) only scopes the
    # agent's *memory*; to answer with the context of a live chat (e.g.
    # the family Telegram group) the connector resolves that session's
    # `id` from `GET /api/sessions` and reads its recent transcript as
    # read-only history (posting exchanges back is separate, ORCH-R6E).
    # The operator picks a session in the console
    # dropdown, which persists its id and human-readable title here; both
    # are filled together (not typed by hand). The connector uses the id
    # when it is still live, else re-resolves by title (Hermes may rotate
    # the id for a new conversation of the same chat). All three fields are
    # ignored by the OpenClaw provider; when no session is picked, no
    # lookup happens (memory-only behaviour).
    hermes_session_id: str | None = None
    hermes_session_title: str | None = None
    hermes_session_source: str = "telegram"
    # How many of the selected session's newest messages are read as
    # context for each voice turn (GET /api/sessions/{id}/messages).
    # 0 disables chat context (memory-only).
    hermes_context_messages: int = Field(40, ge=0, le=500)
    # Post each voice exchange (transcribed request + Otto's answer) into
    # the chat as one message, so the family sees it and later text or
    # voice turns have it in context (ORCH-R6E). Delivered through a Hermes
    # webhook route (`deliver_only: true`, `mirror_to_session: true`) that
    # posts via the Hermes bot and mirrors the post into the chat session.
    # Off by default; needs the route URL and its HMAC secret.
    hermes_post_voice: bool = False
    hermes_webhook_url: str | None = None
    hermes_webhook_secret: str | None = None
    # Name the answer is attributed to in the posted message.
    hermes_post_assistant_name: str = "Otto"


# Default audio-understanding prompt for the Gemini backend. Editable at
# runtime via `audio_understanding.gemini.prompt` (Control Web Console).
# It must keep returning the exact JSON schema below — the orchestrator
# parses `is_intelligible_speech` / `is_directed_at_assistant` to decide
# whether to run the turn. Lives here (core) so it is the single source for
# both the config default and the console editor.
DEFAULT_GEMINI_AU_PROMPT = """You will receive a short audio clip captured by a home voice
assistant named "Otto". The clip was recorded immediately AFTER Otto's
wake phrase was detected (e.g. "OK Otto" / "Okay Otto" / "Hey Otto" /
"Otto"), so by default the foreground speaker has just chosen to address
Otto.

Analyze the clip and return ONLY a JSON object with this exact schema:

{
  "speaker": "<guessed identity or 'unknown'>",
  "heard": "<verbatim transcript>",
  "tone": "<short emotional/delivery description>",
  "background": {"type": "<broad category>", "detail": "<short detail>"},
  "actions": ["<non-verbal action>", ...],
  "scene": "<short acoustic situation>",
  "is_intelligible_speech": <true|false>,
  "is_directed_at_assistant": <true|false>
}

Rules:
- "is_intelligible_speech" is false ONLY for clear non-speech or unusable speech.
- "is_directed_at_assistant":
  * Set TRUE if the transcript contains Otto's name or wake phrase in any
    form (e.g. "Otto", "OK Otto", "Okay Otto", "Hey Otto"), even if the
    rest of the sentence sounds casual or conversational. Addressing Otto
    by name — including small talk like "Otto, how are you?" — IS directed.
  * Otherwise set TRUE if the FOREGROUND speech is a question, command,
    request, or remark a person could plausibly be making to a voice
    assistant.
  * Because the wake phrase already fired, PREFER true when uncertain.
  * Set FALSE only when the foreground audio is clearly NOT addressed to
    Otto — e.g. it is background TV/radio/music, or a separate
    human-to-human conversation — AND Otto's name/wake phrase is absent.
- Judge directedness from the FOREGROUND speaker, never from background media.
- Do NOT include any other fields.
- Do NOT wrap the JSON in markdown.
- Output the JSON object and nothing else.
"""


class GeminiAuConfig(BaseModel):
    api_key: str
    model: str = "gemini-2.5-pro"
    # Audio-understanding prompt (editable in the console). Must preserve
    # the JSON schema the orchestrator parses; see DEFAULT_GEMINI_AU_PROMPT.
    prompt: str = DEFAULT_GEMINI_AU_PROMPT
    # Per-call budget for the AU request. The default is generous to
    # absorb Gemini latency on long clips in the live Voice PE setup.
    timeout_ms: int = Field(20000, ge=1000, le=120000)


class AudioUnderstandingConfig(BaseModel):
    backend: Literal["gemini"] = "gemini"
    gemini: GeminiAuConfig | None = None


class ElevenLabsTtsConfig(BaseModel):
    api_key: str
    voice_id: str


class GeminiTtsConfig(BaseModel):
    api_key: str
    voice: str = "Aoede"


class PiperTtsConfig(BaseModel):
    voice_path: str = "/models/piper/en_US-amy-medium.onnx"


class TtsConfig(BaseModel):
    backend: Literal["elevenlabs", "gemini", "piper"] = "elevenlabs"
    elevenlabs: ElevenLabsTtsConfig | None = None
    gemini: GeminiTtsConfig | None = None
    piper: PiperTtsConfig | None = None


class VolumeThresholdsConfig(BaseModel):
    """Ambient room-loudness cut points (RMS on the int16 linear scale,
    ~0–32767) for automatic volume-profile selection.

    Ascending: a measured loudness below `quiet_max` picks the `quiet`
    profile (a calm, night-time room), below `normal_max` picks `normal`
    (a normal daytime room), and anything louder picks `loud` (a noisy,
    party room). A noisier room therefore plays back louder so the reply
    stays audible over the ambient noise.
    """
    quiet_max: float = Field(500.0, ge=0.0)
    normal_max: float = Field(2000.0, ge=0.0)


class AutoVolumeConfig(BaseModel):
    """Automatic, loudness-driven volume-profile selection (spec §13 v3).

    Three levels are auto-selected from the measured room loudness:
    `quiet` (night), `normal` (day) and `loud` (party).
    """
    enabled: bool = False
    # How often the running microphone is sampled to estimate loudness.
    measure_interval_seconds: float = Field(30.0, ge=1.0, le=600.0)
    # How often the current loudness estimate is logged / reported.
    report_interval_seconds: float = Field(30.0, ge=1.0, le=3600.0)
    thresholds: VolumeThresholdsConfig = Field(default_factory=VolumeThresholdsConfig)


class ProfileVolumesConfig(BaseModel):
    """Playback volume (0–100) for each named volume profile.

    Defaults match the built-in profile registry (`core.profiles`).
    These override the static volumes so an operator can retune how loud
    e.g. `loud` (party) actually plays.
    """
    silent: int = Field(0, ge=0, le=100)
    quiet: int = Field(20, ge=0, le=100)
    normal: int = Field(50, ge=0, le=100)
    loud: int = Field(85, ge=0, le=100)

    def volume_for(self, name: str) -> int:
        """Configured volume for a known profile name (silent/quiet/
        normal/loud). Raises AttributeError for any other name."""
        return getattr(self, name)


class PlaybackConfig(BaseModel):
    default_device: str | None = None
    default_profile: Literal["silent", "quiet", "normal", "loud"] = "normal"
    # When False, volume profiles are bypassed entirely and the active
    # playback volume is the runtime manual slider (`state.volume`).
    profile_enabled: bool = True
    profile_volumes: ProfileVolumesConfig = Field(default_factory=ProfileVolumesConfig)
    auto_volume: AutoVolumeConfig = Field(default_factory=AutoVolumeConfig)
    cooldown_seconds: float = 2.0
    # Minimum MP3 clip duration (ms) below which trailing silence is
    # padded. Short clips (e.g. a single word TTS) can be fully consumed
    # by the receiver's buffer before it transitions to PLAYING, so the
    # receiver never plays them. Default 1500 ms; 0 disables padding.
    min_clip_ms: int = Field(1500, ge=0, le=30000)


class SilenceConfig(BaseModel):
    fixed_threshold: float = 520.0
    speech_peak_threshold: float = 1500.0
    silence_ratio: float = 0.20
    silence_duration_ms: int = 1500
    smoothing_alpha: float = 0.2


class AudioConfig(BaseModel):
    ring_buffer_seconds: float = Field(8.0, ge=5.0, le=15.0)
    prebuffer_seconds: float = Field(2.5, ge=0.0, le=10.0)
    min_speech_ms: int = 300
    max_utterance_seconds: int = Field(10, ge=5, le=60)
    max_frame_ms: int = 200
    silence: SilenceConfig = Field(default_factory=SilenceConfig)


class WakeWordConfig(BaseModel):
    model_path: str = "/models/wakeword/ok_otto.onnx"
    phrase_id: str = "ok_otto"
    confidence_threshold: float = 0.5
    cooldown_seconds: float = 2.0


class RoomConfig(BaseModel):
    id: str = "default"
    name: str = "Default Room"


class ConversationConfig(BaseModel):
    enabled: bool = True
    max_consecutive_turns: int = Field(8, ge=1, le=50)


class EsphomeBridgeConfig(BaseModel):
    """ESPHome Voice PE bridge connection.

    When `host` is set, Otto connects to a Home Assistant Voice PE device
    over the ESPHome native API: the device streams microphone audio to
    Otto (server-side wake detection) and Otto drives its LED ring. See
    `docs/contracts/esphome-bridge.md`. Empty `host` = bridge disabled.

    These mirror the legacy `OTTO_ESPHOME_*` env vars; a non-empty `host`
    here takes over from the env-configured bridge on (re)load.
    """

    host: str = ""
    port: int = Field(6053, ge=1, le=65535)
    udp_port: int = Field(0, ge=0, le=65535)
    password: str = ""
    noise_psk: str = ""
    satellite_id: str = "otto_ai_assistant"


class RuntimeConfig(BaseModel):
    gateway: GatewayConfig
    # Console tab order follows field order; keep esphome next to gateway.
    esphome: EsphomeBridgeConfig = Field(default_factory=EsphomeBridgeConfig)
    audio_understanding: AudioUnderstandingConfig
    tts: TtsConfig
    playback: PlaybackConfig = Field(default_factory=PlaybackConfig)
    audio: AudioConfig = Field(default_factory=AudioConfig)
    wakeword: WakeWordConfig = Field(default_factory=WakeWordConfig)
    room: RoomConfig = Field(default_factory=RoomConfig)
    conversation: ConversationConfig = Field(default_factory=ConversationConfig)

    def required_secrets(self) -> list[str]:
        """Return the list of REQUIRED secret slot names for the
        currently selected backends. Used by /state.degraded."""
        missing: list[str] = []
        # AudioUnderstandingConfig.backend is currently Literal["gemini"];
        # no need to switch on it until another backend lands.
        if not self.audio_understanding.gemini or not self.audio_understanding.gemini.api_key:
            missing.append("audio_understanding.gemini.api_key")
        # Piper is local — no API key. Only the cloud TTS backends can
        # contribute a missing-secret slot.
        if self.tts.backend == "elevenlabs":
            if not self.tts.elevenlabs or not self.tts.elevenlabs.api_key:
                missing.append("tts.elevenlabs.api_key")
        elif self.tts.backend == "gemini":
            if not self.tts.gemini or not self.tts.gemini.api_key:
                missing.append("tts.gemini.api_key")
        if not self.gateway.gateway_token:
            missing.append("gateway.gateway_token")
        if not self.gateway.session_key:
            missing.append("gateway.session_key")
        return missing


def deep_merge(base: dict, override: dict) -> dict:
    """Recursively merge `override` into `base` (returns a new dict).

    Used by the control API's partial `/reload`: nested dicts are
    merged key-by-key, everything else (lists, scalars, None) is
    replaced wholesale by the override value.
    """
    merged = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


class ConfigStore:
    """Loads, validates, persists the runtime config JSON."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._config: RuntimeConfig | None = None

    @property
    def config(self) -> RuntimeConfig | None:
        return self._config

    def load(self) -> RuntimeConfig | None:
        if not self.path.exists():
            return None
        try:
            data = json.loads(self.path.read_text())
            self._config = RuntimeConfig.model_validate(data)
            return self._config
        except (json.JSONDecodeError, ValidationError):
            return None

    def save(self, config: RuntimeConfig) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".json.tmp")
        # Create the tmp file 0600 from the start so secrets are never
        # world-readable, even for an instant (CORE-R15).
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(json.dumps(config.model_dump(), indent=2))
        tmp.replace(self.path)
        os.chmod(self.path, 0o600)
        self._config = config

    def apply(self, payload: dict) -> RuntimeConfig:
        config = RuntimeConfig.model_validate(payload)
        self.save(config)
        return config

    def apply_partial(self, payload: dict) -> RuntimeConfig:
        """Deep-merge `payload` onto the current config and apply.

        Falls back to treating the payload as a full config when no
        base config exists yet (CORE-R74).
        """
        base = self._config or self.load()
        if base is None:
            return self.apply(payload)
        return self.apply(deep_merge(base.model_dump(), payload))
