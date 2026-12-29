"""Runtime-parameter introspection + secret redaction.

The Control Web Console lets an operator switch *any* `RuntimeConfig`
parameter at runtime (WEB-R30..R39). Rather than hand-maintain a list
of controls, the console derives a flat list of parameter descriptors
straight from the Pydantic model, so a new config field automatically
shows up in the UI. Each descriptor carries enough metadata (type,
enum options, numeric bounds, default, secret flag) for the front end
to render an appropriate input and for the server to keep secrets out
of the read-only `GET /api/config` view.
"""
from __future__ import annotations

import types
from typing import Any, Literal, Union, get_args, get_origin

from pydantic import BaseModel
from pydantic_core import PydanticUndefined

# Both spellings of an optional/union annotation must be recognised:
# ``Optional[T]`` / ``Union[...]`` (origin ``typing.Union``) and the
# PEP 604 ``T | None`` syntax the config uses (origin
# ``types.UnionType``).
_UNION_ORIGINS = (Union, types.UnionType)

# Field names whose values are secrets. They are masked in the
# read-only config view but remain writable (so an operator can rotate
# a key from the console). Matched by leaf field name, which is unique
# enough across the Otto config tree. `session_key` is deliberately NOT
# here: it is a session *routing* key (e.g. "telegram:<chat-id>"), not a
# credential, so the console shows it normally.
SECRET_FIELD_NAMES: frozenset[str] = frozenset({"api_key", "gateway_token"})

_SCALAR_TYPES: dict[type, str] = {int: "int", float: "float", str: "str", bool: "bool"}

# annotated_types constraint attribute -> descriptor key.
_CONSTRAINTS: tuple[tuple[str, str], ...] = (
    ("ge", "minimum"),
    ("gt", "exclusive_minimum"),
    ("le", "maximum"),
    ("lt", "exclusive_maximum"),
)

# Per-parameter operator metadata, keyed by dotted RuntimeConfig path:
#   help     — what the setting configures (shown as a "?" tooltip)
#   provider — "openclaw" / "hermes" when the setting only affects that
#              gateway provider, else None (used by both → no highlight).
# Kept here (the console's consumer) rather than in core.config so the
# operator-facing copy lives next to the UI that renders it.
PARAM_META: dict[str, dict[str, Any]] = {
    "gateway.gateway_provider": {"provider": None, "help": (
        "Which upstream agent gateway to talk to. 'openclaw' uses the OpenClaw "
        "Gateway; 'hermes' uses the Hermes Gateway (the LLM is chosen server-side).")},
    "gateway.base_url": {"provider": None, "help": (
        "Base URL of the agent gateway; the connector POSTs to "
        "<base_url>/v1/chat/completions.")},
    "gateway.gateway_token": {"provider": None, "help": (
        "Bearer token authenticating the voice server to the gateway. Secret.")},
    "gateway.session_key": {"provider": None, "help": (
        "Channel-scoped routing key (e.g. 'telegram:<chat-id>:<thread-id>'). Scopes the "
        "agent's memory, and for Hermes its chat_id:thread_id suffix auto-resolves the "
        "live chat session whose history is the context of voice turns (no manual pick "
        "needed). Not a credential — shown normally.")},
    "gateway.agent_target": {"provider": "openclaw", "help": (
        "OpenClaw agent/model identifier sent as the request 'model' field "
        "(e.g. 'openclaw/default'). Hermes ignores this and uses a fixed agent.")},
    "gateway.message_channel": {"provider": "openclaw", "help": (
        "Channel-context label sent to OpenClaw as x-openclaw-message-channel "
        "(e.g. 'telegram'). It does not route sessions, and Hermes ignores it.")},
    "gateway.backend_model_override": {"provider": "openclaw", "help": (
        "Optional LLM override sent to OpenClaw as x-openclaw-model. Hermes selects "
        "the LLM server-side, so it is ignored there.")},
    "gateway.timeout_ms": {"provider": None, "help": (
        "Per-call budget (ms) for the agent reply before the turn is aborted with a "
        "gateway timeout. Raise it if the agent's replies (context recall + LLM "
        "generation) routinely take longer.")},
    "gateway.hermes_session_id": {"provider": "hermes", "widget": "hermes_session", "help": (
        "Manual fallback session pick. Normally the live session is resolved "
        "automatically from gateway.session_key; use this only when that key isn't a "
        "Telegram chat key. Click ↻ to load sessions and pick one by name (Otto stores "
        "its id + title and reads that chat's recent messages as context; replies are "
        "spoken only, never posted to the chat).")},
    "gateway.hermes_session_title": {"provider": "hermes", "hidden": True, "help": (
        "Human-readable title of the picked Hermes session. Set automatically with "
        "the dropdown; used to re-find the session if Hermes rotates its id.")},
    "gateway.hermes_session_source": {"provider": "hermes", "help": (
        "Source filter for the Hermes session lookup (GET /api/sessions?source=...). "
        "Default 'telegram'.")},
    "gateway.hermes_context_messages": {"provider": "hermes", "help": (
        "How many of the selected chat session's newest messages Otto reads as context "
        "for each voice turn. 0 disables chat context (memory only).")},
    "audio_understanding.backend": {"provider": None, "help": (
        "Audio-understanding backend. v1 supports 'gemini' (full multimodal "
        "analysis of the captured clip).")},
    "audio_understanding.gemini.api_key": {"provider": None, "help": (
        "Google Gemini API key used for audio understanding. Secret.")},
    "audio_understanding.gemini.model": {"provider": None, "help": (
        "Gemini model used to analyse the audio clip (e.g. 'gemini-2.5-pro').")},
    "audio_understanding.gemini.prompt": {"provider": None, "widget": "textarea", "help": (
        "Prompt sent to Gemini for each captured clip. It MUST keep returning the same "
        "JSON schema including the optional 'route' field. Use the literal token {history} "
        "to insert the recent voice-turn list; if it is absent, the prompt is sent "
        "unchanged. JSON braces elsewhere are literal text, never format fields.")},
    "audio_understanding.gemini.timeout_ms": {"provider": None, "help": (
        "Per-call budget (ms) for the Gemini audio-understanding request before "
        "the turn is aborted.")},
    "tts.backend": {"provider": None, "help": (
        "Text-to-speech backend for the spoken reply: 'elevenlabs', 'gemini', or "
        "'piper' (Piper runs locally, no API key).")},
    "tts.elevenlabs.api_key": {"provider": None, "help": (
        "ElevenLabs API key (used when tts.backend is 'elevenlabs'). Secret.")},
    "tts.elevenlabs.voice_id": {"provider": None, "help": (
        "ElevenLabs voice ID to synthesize with.")},
    "tts.gemini.api_key": {"provider": None, "help": (
        "Google Gemini API key for Gemini TTS (used when tts.backend is 'gemini'). "
        "Secret.")},
    "tts.gemini.voice": {"provider": None, "help": "Gemini TTS voice name (e.g. 'Aoede')."},
    "tts.piper.voice_path": {"provider": None, "help": (
        "Filesystem path to the local Piper ONNX voice model (used when tts.backend "
        "is 'piper').")},
    "playback.default_device": {"provider": None, "help": (
        "Friendly name of the Chromecast/Nest device replies play on by default. "
        "Overridable at runtime via the output-device control.")},
    "playback.default_profile": {"provider": None, "help": (
        "Fallback volume profile (silent/quiet/normal/loud) used before the operator "
        "picks one at runtime or the first room-loudness sample arrives.")},
    "playback.profile_enabled": {"provider": None, "help": (
        "When on, playback volume comes from a volume profile (manual pick or "
        "auto-selected). Turn OFF to bypass profiles entirely and let the runtime "
        "volume slider set the playback volume directly.")},
    "playback.profile_volumes.silent": {"provider": None, "help": (
        "Playback volume (0-100) for the 'silent' profile (default 0).")},
    "playback.profile_volumes.quiet": {"provider": None, "help": (
        "Playback volume (0-100) for the 'quiet' (night) profile (default 20).")},
    "playback.profile_volumes.normal": {"provider": None, "help": (
        "Playback volume (0-100) for the 'normal' (day) profile (default 50).")},
    "playback.profile_volumes.loud": {"provider": None, "help": (
        "Playback volume (0-100) for the 'loud' (party) profile (default 85).")},
    "playback.auto_volume.enabled": {"provider": None, "help": (
        "Automatically choose one of three levels from the measured room loudness: "
        "quiet (night), normal (day) or loud (party). When OFF, the operator's "
        "selected profile stays active. Ignored when playback.profile_enabled is off.")},
    "playback.auto_volume.measure_interval_seconds": {"provider": None, "help": (
        "How often (s, 1-600) the running microphone is sampled to estimate room "
        "loudness. Larger saves CPU.")},
    "playback.auto_volume.report_interval_seconds": {"provider": None, "help": (
        "How often (s, 1-3600) the current loudness estimate is logged / reported "
        "to the console. Independent of the measure interval.")},
    "playback.auto_volume.thresholds.quiet_max": {"provider": None, "help": (
        "Ambient loudness (RMS) below which the 'quiet' (night) profile is "
        "auto-selected. Between this and normal_max selects 'normal' (day).")},
    "playback.auto_volume.thresholds.normal_max": {"provider": None, "help": (
        "Ambient loudness (RMS) below which the 'normal' (day) profile is "
        "auto-selected; louder rooms select 'loud' (party). Must be >= quiet_max.")},
    "playback.cooldown_seconds": {"provider": None, "help": (
        "Quiet period (s) after a reply finishes during which new wake words are "
        "ignored.")},
    "playback.min_clip_ms": {"provider": None, "help": (
        "Minimum MP3 clip duration (ms) below which trailing silence is padded. "
        "Short clips (< ~1 s) can finish before the receiver reaches PLAYING and "
        "play nothing; padding ensures they are audible. 0 disables padding.")},
    "audio.ring_buffer_seconds": {"provider": None, "help": (
        "Length (s) of the rolling pre-wake audio buffer (5-15). Larger keeps more "
        "speech from before the wake word.")},
    "audio.prebuffer_seconds": {"provider": None, "help": (
        "How much pre-wake audio (s) is prepended to the captured clip so nothing "
        "said just before the trigger is lost.")},
    "audio.min_speech_ms": {"provider": None, "help": (
        "Minimum speech duration (ms) for a capture to count as a real utterance.")},
    "audio.max_utterance_seconds": {"provider": None, "help": (
        "Hard cap (s, 5-60) on a single capture before it is force-ended.")},
    "audio.max_frame_ms": {"provider": None, "help": (
        "Maximum accepted audio frame size (ms) from the satellite.")},
    "audio.silence.fixed_threshold": {"provider": None, "help": (
        "Energy level below which audio is treated as silence (fixed component of "
        "end-pointing).")},
    "audio.silence.speech_peak_threshold": {"provider": None, "help": (
        "Energy peak marking confirmed speech, enabling the dynamic relative "
        "silence threshold.")},
    "audio.silence.silence_ratio": {"provider": None, "help": (
        "Fraction of the post-speech peak energy below which audio counts as "
        "silence.")},
    "audio.silence.silence_duration_ms": {"provider": None, "help": (
        "Continuous silence (ms) that ends the capture.")},
    "audio.silence.smoothing_alpha": {"provider": None, "help": (
        "EMA smoothing factor for the energy envelope (0-1); higher reacts faster.")},
    "wakeword.model_path": {"provider": None, "help": (
        "Filesystem path to the openWakeWord ONNX model.")},
    "wakeword.phrase_id": {"provider": None, "help": (
        "Identifier of the wake phrase in the model (e.g. 'ok_otto').")},
    "wakeword.confidence_threshold": {"provider": None, "help": (
        "Minimum wake-word confidence (0-1) required to trigger a capture.")},
    "wakeword.cooldown_seconds": {"provider": None, "help": (
        "Minimum gap (s) between accepted wake-word triggers.")},
    "room.id": {"provider": None, "help": (
        "Stable identifier for this room/satellite, included in voice-event "
        "metadata.")},
    "room.name": {"provider": None, "help": (
        "Human-friendly room name surfaced to the agent for context.")},
    "conversation.enabled": {"provider": None, "help": (
        "Whether conversation mode is allowed: a [VOICE_CONTINUE] marker in the "
        "reply re-opens the mic without a new wake word.")},
    "conversation.max_consecutive_turns": {"provider": None, "help": (
        "Maximum back-to-back conversation-mode turns (1-50) before a new wake word "
        "is required.")},
    "esphome.host": {"provider": None, "help": (
        "IP/hostname of the Home Assistant Voice PE device. Otto connects to it over "
        "the ESPHome native API and drives its mic + LED ring. EMPTY keeps "
        "the environment/default bridge settings. Setting this activates runtime "
        "configuration on the next reload; unset fields fall back to the legacy "
        "OTTO_ESPHOME_* env vars.")},
    "esphome.port": {"provider": None, "help": (
        "ESPHome native API port on the device (default 6053).")},
    "esphome.mdns_timeout_s": {"provider": None, "help": (
        "Seconds to wait for an mDNS-only answer for .local satellite names "
        "before falling back to normal DNS (default 3). Refreshed on every "
        "connection attempt.")},
    "esphome.udp_port": {"provider": None, "help": (
        "Local UDP port the bridge listens on for audio from the ESPHome device. "
        "0 (default) uses OTTO_ESPHOME_UDP_PORT when set, otherwise lets the OS pick "
        "an ephemeral port. Set a fixed port (e.g. 6055, outside the OS ephemeral "
        "range) when the device is behind a firewall rule.")},
    "esphome.password": {"provider": None, "help": (
        "Legacy ESPHome API password (usually empty; modern devices use noise_psk). "
        "Leave empty to keep the server's current/environment value.")},
    "esphome.noise_psk": {"provider": None, "help": (
        "Base64 Noise pre-shared key — must EQUAL the device's api.encryption.key, "
        "or the bridge's handshake fails (HANDSHAKESTATE_READ_FAILED) and no audio "
        "streams. Leave empty to keep the server's current/environment value.")},
    "esphome.satellite_id": {"provider": None, "help": (
        "Logical satellite id Otto uses for this device's audio stream "
        "(default 'otto_ai_assistant').")},
    "home_routing.enabled": {"provider": None, "help": (
        "Route pure home-control requests to a separate home agent endpoint "
        "instead of the main gateway backend. Off by default.")},
    "home_routing.base_url": {"provider": None, "help": (
        "Base URL of the home agent endpoint. Requests go to "
        "{base_url}/v1/chat/completions and {base_url}/api/sessions. The bearer "
        "key comes from the OTTO_HOME_AGENT_KEY environment variable, not runtime.json.")},
    "home_routing.model": {"provider": None, "help": (
        "Value sent as the request body 'model' field to the home agent endpoint.")},
    "home_routing.timeout_ms": {"provider": None, "help": (
        "Per-call budget (ms) for the home agent reply before the turn falls back "
        "to the main gateway backend.")},
    "home_routing.session_prefix": {"provider": None, "help": (
        "Prefix used when Otto creates a fresh home-agent session id.")},
    "home_routing.session_idle_s": {"provider": None, "help": (
        "A listed existing session must have been active within this many seconds "
        "to be reused.")},
    "home_routing.history_turns": {"provider": None, "help": (
        "How many previous voice turns are given to the audio-understanding step "
        "as routing context.")},
    "home_routing.followup_window_s": {"provider": None, "help": (
        "Previous turns older than this (seconds) are ignored when deciding "
        "whether a follow-up keeps the previous route.")},
    "home_routing.persona": {"provider": None, "widget": "textarea", "help": (
        "System persona sent to the home agent. Plain text, no markdown. Edit to "
        "tune the spoken style and language behaviour.")},
    "home_routing.pass_token": {"provider": None, "help": (
        "If the home agent replies with exactly this token (case-insensitive, ignoring "
        "trailing punctuation), Otto falls back to the main gateway backend.")},
}


def _unwrap_optional(annotation: Any) -> tuple[Any, bool]:
    """Collapse `Optional[T]` / `T | None` to `(T, True)`.

    Non-optional annotations and unions with more than one non-None
    member are returned unchanged as `(annotation, False)`.
    """
    if get_origin(annotation) in _UNION_ORIGINS:
        non_none = [a for a in get_args(annotation) if a is not type(None)]
        if len(non_none) == 1:
            return non_none[0], True
    return annotation, False


def describe_parameters(model_cls: type[BaseModel], *, prefix: str = "") -> list[dict[str, Any]]:
    """Return a flat list of parameter descriptors for `model_cls`.

    Nested Pydantic models are recursed into with a dotted `path`
    prefix (e.g. ``audio.silence.fixed_threshold``); `Literal` fields
    become ``type == "enum"`` with an `options` list; scalar fields
    carry numeric bounds from their Pydantic `Field(...)` constraints
    and a `default` when one is defined.
    """
    out: list[dict[str, Any]] = []
    for name, field in model_cls.model_fields.items():
        path = f"{prefix}{name}"
        annotation, optional = _unwrap_optional(field.annotation)

        if isinstance(annotation, type) and issubclass(annotation, BaseModel):
            out.extend(describe_parameters(annotation, prefix=f"{path}."))
            continue

        desc: dict[str, Any] = {
            "path": path,
            "optional": optional,
            "secret": name in SECRET_FIELD_NAMES,
        }
        if get_origin(annotation) is Literal:
            desc["type"] = "enum"
            desc["options"] = list(get_args(annotation))
        else:
            desc["type"] = _SCALAR_TYPES.get(annotation, "str")

        for meta in field.metadata:
            for attr, key in _CONSTRAINTS:
                value = getattr(meta, attr, None)
                if value is not None:
                    desc[key] = value

        if field.default is not PydanticUndefined:
            desc["default"] = field.default

        # Attach operator metadata (help text + provider scope) when this
        # path is registered; non-None values only, so "used by both"
        # (provider=None) leaves no provider key on the descriptor.
        for key, value in PARAM_META.get(path, {}).items():
            if value is not None:
                desc[key] = value

        out.append(desc)
    return out


def redact(value: Any, *, secret_names: frozenset[str] = SECRET_FIELD_NAMES, mask: str = "***") -> Any:
    """Return a deep copy of `value` with secret leaves masked.

    A dict key whose name is in `secret_names` and whose value is
    truthy is replaced with `mask`; empty/unset secrets are left as-is
    so the console can still show that a key is missing.
    """
    if isinstance(value, dict):
        return {
            k: (mask if (k in secret_names and v) else redact(v, secret_names=secret_names, mask=mask))
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [redact(v, secret_names=secret_names, mask=mask) for v in value]
    return value


def nest_path(path: str, value: Any) -> dict[str, Any]:
    """Turn a dotted `path` + `value` into a nested dict.

    ``nest_path("tts.backend", "piper")`` -> ``{"tts": {"backend":
    "piper"}}``. Used by `POST /api/config` so a generic UI can set a
    single leaf parameter without resending the whole config tree.
    """
    parts = path.split(".")
    root: dict[str, Any] = {}
    cursor = root
    for part in parts[:-1]:
        cursor[part] = {}
        cursor = cursor[part]
    cursor[parts[-1]] = value
    return root
