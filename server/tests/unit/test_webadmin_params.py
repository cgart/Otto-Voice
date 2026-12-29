"""Tests for `otto_voice.webadmin.params` — parameter introspection,
secret redaction, dotted-path nesting (WEB-R30..R39)."""
from __future__ import annotations

from pydantic import BaseModel, Field

from otto_voice.core.config import RuntimeConfig
from otto_voice.webadmin.params import (
    SECRET_FIELD_NAMES,
    describe_parameters,
    nest_path,
    redact,
)


def _by_path(params: list[dict]) -> dict[str, dict]:
    return {p["path"]: p for p in params}


def test_describe_runtime_config_covers_every_section():
    params = _by_path(describe_parameters(RuntimeConfig))
    # Top-level sections all recursed into (dotted paths present).
    assert "gateway.base_url" in params
    assert "audio.silence.fixed_threshold" in params  # nested-in-nested
    assert "conversation.max_consecutive_turns" in params


def test_describe_enum_field_lists_options():
    params = _by_path(describe_parameters(RuntimeConfig))
    tts = params["tts.backend"]
    assert tts["type"] == "enum"
    assert tts["options"] == ["elevenlabs", "gemini", "piper"]
    assert tts["default"] == "elevenlabs"


def test_default_profile_is_a_profile_dropdown():
    # playback.default_profile renders as an enum (dropdown) with the four
    # profile names — same options as the Live-controls profile picker.
    params = _by_path(describe_parameters(RuntimeConfig))
    dp = params["playback.default_profile"]
    assert dp["type"] == "enum"
    assert dp["options"] == ["silent", "quiet", "normal", "loud"]
    assert dp["default"] == "normal"


def test_describe_numeric_constraints_and_default():
    params = _by_path(describe_parameters(RuntimeConfig))
    mu = params["audio.max_utterance_seconds"]
    assert mu["type"] == "int"
    assert mu["minimum"] == 5 and mu["maximum"] == 60 and mu["default"] == 10


def test_esphome_mdns_timeout_constraints_and_default():
    params = _by_path(describe_parameters(RuntimeConfig))
    timeout = params["esphome.mdns_timeout_s"]
    assert timeout["type"] == "float"
    assert timeout["exclusive_minimum"] == 0.0
    assert timeout["maximum"] == 60.0
    assert timeout["default"] == 3.0
    assert "mDNS" in timeout["help"]


def test_describe_bool_and_float_types():
    params = _by_path(describe_parameters(RuntimeConfig))
    assert params["conversation.enabled"]["type"] == "bool"
    assert params["audio.silence.smoothing_alpha"]["type"] == "float"


def test_describe_optional_scalar_and_secret_flags():
    params = _by_path(describe_parameters(RuntimeConfig))
    # `playback.default_device: str | None = None` (PEP 604 union).
    dev = params["playback.default_device"]
    assert dev["optional"] is True and dev["default"] is None
    # Optional nested model is recursed into; its api_key is a secret.
    key = params["audio_understanding.gemini.api_key"]
    assert key["secret"] is True
    # Required field has no `default` key.
    assert "default" not in params["gateway.base_url"]


def test_secret_field_names_are_the_documented_set():
    # session_key is a routing key, not a credential, so it is NOT secret.
    assert SECRET_FIELD_NAMES == frozenset({"api_key", "gateway_token"})


def test_session_key_is_not_secret():
    params = _by_path(describe_parameters(RuntimeConfig))
    assert params["gateway.session_key"]["secret"] is False
    assert params["gateway.gateway_token"]["secret"] is True


class _Weird(BaseModel):
    """Exercises the fallback type and the multi-member union branch."""

    raw: bytes = b""              # unmapped scalar type -> "str"
    either: int | str = 0         # union with >1 non-None member -> not optional


def test_describe_fallback_type_and_multi_member_union():
    params = _by_path(describe_parameters(_Weird))
    assert params["raw"]["type"] == "str"
    either = params["either"]
    assert either["type"] == "str"
    assert either["optional"] is False


class _Ranged(BaseModel):
    """A single Interval constraint should yield only the bounds that are
    set, exercising both the present and absent constraint branches."""

    v: float = Field(1.0, ge=0.0)  # only a lower bound


def test_describe_partial_constraint_only_sets_present_bound():
    params = _by_path(describe_parameters(_Ranged))
    v = params["v"]
    assert v["minimum"] == 0.0
    assert "maximum" not in v


def test_redact_masks_secrets_recursively_in_dicts_and_lists():
    data = {
        "api_key": "secret",          # secret + truthy -> masked
        "gateway_token": "",          # secret + falsy -> kept
        "nested": {"gateway_token": "S"},
        "session_key": "telegram:1",  # NOT a secret -> passthrough
        "list": [{"api_key": "L"}, "plain"],
        "n": 5,                        # non-secret scalar passthrough
    }
    out = redact(data)
    assert out["api_key"] == "***"
    assert out["gateway_token"] == ""
    assert out["nested"]["gateway_token"] == "***"
    assert out["session_key"] == "telegram:1"
    assert out["list"][0]["api_key"] == "***"
    assert out["list"][1] == "plain"
    assert out["n"] == 5
    # Original is untouched (deep copy).
    assert data["api_key"] == "secret"


def test_every_parameter_has_help_text():
    params = describe_parameters(RuntimeConfig)
    assert params, "expected parameters"
    for p in params:
        assert p.get("help"), p["path"]


def test_openclaw_specific_params_are_flagged_others_are_not():
    params = _by_path(describe_parameters(RuntimeConfig))
    # OpenClaw-only settings carry a provider tag.
    for path in ("gateway.agent_target", "gateway.message_channel", "gateway.backend_model_override"):
        assert params[path]["provider"] == "openclaw", path
    # Settings used by both providers carry no provider key (no highlight).
    for path in ("gateway.session_key", "gateway.base_url", "gateway.gateway_provider"):
        assert "provider" not in params[path], path


def test_metadata_only_attaches_to_known_paths():
    """Models without PARAM_META entries get no help/provider keys."""
    params = _by_path(describe_parameters(_Weird))
    assert "help" not in params["raw"] and "provider" not in params["raw"]


def test_nest_path_builds_nested_dict():
    assert nest_path("tts.backend", "piper") == {"tts": {"backend": "piper"}}
    assert nest_path("a.b.c", 1) == {"a": {"b": {"c": 1}}}
    assert nest_path("flat", 2) == {"flat": 2}
