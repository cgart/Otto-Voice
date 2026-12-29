"""Effective runtime configuration model + persistence.

The voice server starts in UNCONFIGURED. HA pushes the full config via
POST /bootstrap on first install; later starts merge only HA-owned
credentials. We persist the effective config to /config/runtime.json
(mode 0600) so restarts survive without HA being reachable.
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError

log = logging.getLogger(__name__)

_REMOVED_GATEWAY_FIELDS = frozenset({
    "gateway_provider",
    "agent_target",
    "message_channel",
    "backend_model_override",
    "model_override",
})


def _migrate_gateway_payload(
    payload: dict[str, Any],
) -> tuple[dict[str, Any], bool]:
    """Drop removed gateway fields and report only their dotted key names."""
    gateway = payload.get("gateway")
    if not isinstance(gateway, dict):
        return payload, False
    dropped = sorted(
        f"gateway.{key}" for key in _REMOVED_GATEWAY_FIELDS if key in gateway
    )
    if not dropped:
        return payload, False
    if gateway.get("gateway_provider") == "openclaw":
        log.warning("OpenClaw is no longer supported; using the Hermes connector")
    migrated = dict(payload)
    migrated["gateway"] = {
        key: value
        for key, value in gateway.items()
        if key not in _REMOVED_GATEWAY_FIELDS
    }
    log.info("Dropped obsolete gateway configuration keys: %s", ", ".join(dropped))
    return migrated, True


class GatewayConfig(BaseModel):
    """Hermes agent-gateway configuration.

    The Hermes API server selects the actual LLM server-side. See
    ORCH-R60..R69.
    """

    base_url: str
    gateway_token: str
    session_key: str
    # Per-call budget for the agent reply. The agent (LLM) leg is the
    # slowest part of a turn — context recall + generation — so this is
    # generous and tunable. A turn is aborted (GatewayTimeout) if the
    # gateway does not reply within it.
    timeout_ms: int = Field(12000, ge=1000, le=120000)
    # Hermes-only chat context. `session_key` (above) only scopes the
    # agent's *memory*; to answer with the context of a live chat (e.g.
    # the family Telegram group) the connector resolves that session's
    # `id` from `GET /api/sessions` and reads its recent transcript as
    # read-only history — the reply is spoken, never posted to the chat.
    # The operator picks a session in the console dropdown, which persists
    # its id and human-readable title here; both
    # are filled together (not typed by hand). The connector uses the id
    # when it is still live, else re-resolves by title (Hermes may rotate
    # the id for a new conversation of the same chat). When no session is
    # picked, no lookup happens (memory-only behaviour).
    hermes_session_id: str | None = None
    hermes_session_title: str | None = None
    hermes_session_source: str = "telegram"
    # How many of the selected session's newest messages are read as
    # context for each voice turn (GET /api/sessions/{id}/messages).
    # 0 disables chat context (memory-only).
    hermes_context_messages: int = Field(40, ge=0, le=500)


# Original legacy default (no ``route`` field). Captured separately so
# existing installs that have not customised their prompt can be migrated
# forward automatically.
LEGACY_GEMINI_AU_PROMPT_V1 = """You will receive a short audio clip captured by a home voice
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

# Legacy dev4 default (``route`` field present, but routing instructions were
# appended separately via ``home_routing.routing_prompt``).
LEGACY_GEMINI_AU_PROMPT_V2 = """You will receive a short audio clip captured by a home voice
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
  "is_directed_at_assistant": <true|false>,
  "route": "<home|main, only when routing instructions are given below>"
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
- "route" is optional and only required when routing instructions are
  included below; missing or invalid values are treated as "main".
- Do NOT include fields other than the ones listed above.
- Do NOT wrap the JSON in markdown.
- Output the JSON object and nothing else.
"""

# Default audio-understanding prompt for the Gemini backend. Editable at
# runtime via `audio_understanding.gemini.prompt` (Control Web Console).
#
# The routing history and rules are merged into the prompt itself. The
# only placeholder is the literal ``{history}`` token, which is replaced by
# the formatted recent-turns list before submission to Gemini.
#
# The orchestrator parses ``is_intelligible_speech`` /
# ``is_directed_at_assistant`` to decide whether to run the turn, and uses
# the ``route`` field only when home routing is enabled. Lives here (core)
# so it is the single source for both the config default and the console
# editor.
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
  "is_directed_at_assistant": <true|false>,
  "route": "<home|main>"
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
- Do NOT include fields other than the ones listed above.
- Do NOT wrap the JSON in markdown.
- Output the JSON object and nothing else.

Recent voice turns (newest last):
{history}

In addition to the analysis above, decide whether the current request is a
pure home-control command or question about the house (lights,
climate/temperature, doors/windows/locks, appliances like vacuum or sauna,
sensors, media devices in the house, scenes). Use `"route": "home"` only for
such pure home requests. For anything else, mixed requests, general knowledge,
chat, jokes, or if uncertain, use `"route": "main"`. A follow-up without its
own topic (e.g. "und im Wohnzimmer?", "die andere auch", "mach es wieder
aus") keeps the route of the most recent turn shown above; with no listed turn
decide fresh, defaulting to `"main"`. Missing or invalid `route` values are
treated as `"main"`."""


class GeminiAuConfig(BaseModel):
    api_key: str
    model: str = "gemini-2.5-pro"
    # Audio-understanding prompt (editable in the console). Must preserve
    # the JSON schema the orchestrator parses; see DEFAULT_GEMINI_AU_PROMPT.
    # The only placeholder is the literal {history} token, replaced with the
    # formatted recent-turns list before submission to Gemini.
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


DEFAULT_HOME_ROUTING_PERSONA = (
    "You are the household's friendly voice assistant. Answer in the language of the request. "
    "Keep replies to one or two short spoken sentences. Use plain text only — no markdown, "
    "lists, or emojis. Be simple and kind when the speaker is a child. If your answer ends "
    "with a question for the listener, append the literal token [VOICE_CONTINUE]. Never read "
    "out entity IDs."
)

class HomeRoutingConfig(BaseModel):
    """Optional "home routing" for voice turns.

    When enabled, Otto parses the ``route`` field returned by audio
    understanding and routes pure home-control turns to a separate
    OpenAI-compatible "home agent" endpoint instead of the main gateway
    backend. Off by default; disabled behaviour is byte-for-byte
    identical to a build without this section.

    The ``history_turns`` and ``followup_window_s`` settings still limit the
    recent-turn list inserted at the ``{history}`` placeholder in the
    audio-understanding prompt, so operators can use that context even when
    home routing itself is off.

    The bearer key for the home agent comes ONLY from the OTTO_HOME_AGENT_KEY
    environment variable and is never stored in runtime.json or logged.
    """

    enabled: bool = False
    base_url: str | None = None
    model: str = "hermes-agent"
    timeout_ms: int = Field(15000, ge=1000, le=60000)
    session_prefix: str = "voice-home-"
    session_idle_s: int = Field(7000, ge=0)
    history_turns: int = Field(4, ge=0, le=10)
    followup_window_s: int = Field(600, ge=0)
    persona: str = DEFAULT_HOME_ROUTING_PERSONA
    pass_token: str = "PASS"


class EsphomeBridgeConfig(BaseModel):
    """ESPHome Voice PE bridge connection.

    When `host` is set, Otto connects to a Home Assistant Voice PE device
    over the ESPHome native API: the device streams microphone audio to
    Otto (server-side wake detection) and Otto drives its LED ring. See
    `docs/contracts/esphome-bridge.md`. Empty `host` leaves any
    environment/default bridge settings unchanged.

    These mirror the legacy `OTTO_ESPHOME_*` env vars. With a non-empty
    `host`, each field is resolved independently on (re)load: a supplied
    runtime value wins, then the corresponding environment variable, then
    the field default. Empty strings and `udp_port=0` mean that the runtime
    value is not set; numeric defaults are distinguished from explicitly
    supplied values. The port default remains `6053` and the satellite ID
    default remains `otto_ai_assistant`.
    """

    host: str = ""
    port: int = Field(6053, ge=1, le=65535)
    udp_port: int = Field(0, ge=0, le=65535)
    mdns_timeout_s: float = Field(3.0, gt=0.0, le=60.0)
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
    home_routing: HomeRoutingConfig = Field(default_factory=HomeRoutingConfig)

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


SECRET_LEAF_NAMES = frozenset({"api_key", "gateway_token", "password", "noise_psk"})


def changed_paths(old: dict | None, new: dict) -> list[str]:
    """Return sorted dotted leaf paths that differ between two config dicts.

    Added and removed objects are reported as their leaf paths. Empty objects
    and scalar/object type changes are reported at the object path itself.
    Values are deliberately never included in the returned strings.
    """
    before = old or {}
    changed: list[str] = []

    def added_or_removed(path: str, value) -> list[str]:
        if isinstance(value, dict) and value:
            paths: list[str] = []
            for key in sorted(value):
                paths.extend(added_or_removed(f"{path}.{key}", value[key]))
            return paths
        return [path]

    for key in sorted(set(before) | set(new)):
        path = key
        if key not in before:
            changed.extend(added_or_removed(path, new[key]))
        elif key not in new:
            changed.extend(added_or_removed(path, before[key]))
        else:
            old_value = before[key]
            new_value = new[key]
            if isinstance(old_value, dict) and isinstance(new_value, dict):
                nested_old = old_value
                nested_new = new_value
                # Prefix recursive results without losing the leaf-only
                # behaviour for nested objects.
                for nested in changed_paths(nested_old, nested_new):
                    changed.append(f"{path}.{nested}")
            elif old_value != new_value:
                changed.append(path)
    return changed


def redacted_config(config: RuntimeConfig) -> tuple[dict, dict[str, bool]]:
    """Return a model dump with secret leaves nulled and their set state.

    The second return value maps each secret's dotted path to whether its
    original value was non-empty. Only the leaf names in
    ``SECRET_LEAF_NAMES`` are treated as secrets.
    """
    secrets_set: dict[str, bool] = {}

    def redact(value, prefix: str = ""):
        if not isinstance(value, dict):
            return value
        result = {}
        for key, item in value.items():
            path = f"{prefix}.{key}" if prefix else key
            if key in SECRET_LEAF_NAMES:
                secrets_set[path] = bool(item)
                result[key] = None
            else:
                result[key] = redact(item, path)
        return result

    return redact(config.model_dump()), secrets_set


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
            migrated = False
            if isinstance(data, dict):
                data, migrated = _migrate_gateway_payload(data)
            config = RuntimeConfig.model_validate(data)
            # Migration: existing installs that have not customised their
            # AU prompt get the new merged default automatically.
            gemini = config.audio_understanding.gemini
            if gemini and gemini.prompt in (
                LEGACY_GEMINI_AU_PROMPT_V1,
                LEGACY_GEMINI_AU_PROMPT_V2,
            ):
                gemini.prompt = DEFAULT_GEMINI_AU_PROMPT
                migrated = True
            if migrated:
                self.save(config)
            self._config = config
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
        payload, _ = _migrate_gateway_payload(payload)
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
