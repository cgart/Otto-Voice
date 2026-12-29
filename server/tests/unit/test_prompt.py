"""Tests for audio-understanding prompt assembly and AU prompt migration."""
from __future__ import annotations

from pathlib import Path

import pytest

from otto_voice.core.config import (
    ConfigStore,
    DEFAULT_GEMINI_AU_PROMPT,
    LEGACY_GEMINI_AU_PROMPT_V1,
    LEGACY_GEMINI_AU_PROMPT_V2,
    RuntimeConfig,
)
from otto_voice.core.prompt import (
    HistoryEntry,
    assemble_au_prompt,
)


def _config(*, prompt: str | None = None) -> RuntimeConfig:
    payload = {
        "gateway": {"base_url": "http://x", "gateway_token": "t", "session_key": "s"},
        "audio_understanding": {
            "backend": "gemini",
            "gemini": {
                "api_key": "K",
                "prompt": prompt if prompt is not None else DEFAULT_GEMINI_AU_PROMPT,
            },
        },
        "tts": {"backend": "elevenlabs", "elevenlabs": {"api_key": "K", "voice_id": "v"}},
        "playback": {"default_device": "Living Room speaker"},
        "room": {"id": "lr", "name": "Living Room"},
    }
    return RuntimeConfig.model_validate(payload)


def test_assemble_replaces_history_placeholder():
    base = "{history}"
    cfg = _config(prompt=base)
    entry = HistoryEntry(age_seconds=3, transcript="hi", route="main", assistant_reply="hello")
    assembled = assemble_au_prompt(cfg, history_entries=[entry])
    assert "route: main" in assembled
    assert "hello" in assembled
    assert "{history}" not in assembled


def test_assemble_uses_no_recent_turns_when_empty():
    base = "Recent:\n{history}\nEnd."
    cfg = _config(prompt=base)
    assembled = assemble_au_prompt(cfg)
    assert "Recent:" in assembled
    assert "(no recent turns)" in assembled
    assert "End." in assembled


def test_assemble_leaves_prompt_unchanged_without_history_token():
    base = "Just the base prompt."
    cfg = _config(prompt=base)
    assembled = assemble_au_prompt(cfg, history_entries=[
        HistoryEntry(age_seconds=1, transcript="x", route="home"),
    ])
    assert assembled == base


def test_assemble_does_not_interpret_json_braces():
    base = 'Return {"route": "home"} and {history}.'
    cfg = _config(prompt=base)
    assembled = assemble_au_prompt(cfg, history_entries=[
        HistoryEntry(age_seconds=1, transcript="x", route="home"),
    ])
    assert '{"route": "home"}' in assembled


def test_default_prompt_contains_history_placeholder():
    assert "{history}" in DEFAULT_GEMINI_AU_PROMPT


def test_default_prompt_contains_routing_rules():
    assert "Recent voice turns" in DEFAULT_GEMINI_AU_PROMPT
    assert '"route": "home"' in DEFAULT_GEMINI_AU_PROMPT
    assert '"route": "main"' in DEFAULT_GEMINI_AU_PROMPT


@pytest.mark.parametrize("legacy_prompt", [
    LEGACY_GEMINI_AU_PROMPT_V1,
    LEGACY_GEMINI_AU_PROMPT_V2,
])
def test_legacy_default_prompt_is_migrated(legacy_prompt: str, tmp_path: Path):
    store = ConfigStore(tmp_path / "runtime.json")
    cfg = _config(prompt=legacy_prompt)
    store.save(cfg)
    loaded = ConfigStore(tmp_path / "runtime.json").load()
    assert loaded is not None
    gemini = loaded.audio_understanding.gemini
    assert gemini is not None
    assert gemini.prompt == DEFAULT_GEMINI_AU_PROMPT


def test_custom_prompt_is_not_migrated(tmp_path: Path):
    custom = "My custom prompt with JSON {} braces"
    store = ConfigStore(tmp_path / "runtime.json")
    cfg = _config(prompt=custom)
    store.save(cfg)
    loaded = ConfigStore(tmp_path / "runtime.json").load()
    assert loaded is not None
    gemini = loaded.audio_understanding.gemini
    assert gemini is not None
    assert gemini.prompt == custom


def test_old_config_with_routing_prompt_loads(tmp_path: Path):
    """runtime.json files that still contain the removed routing_prompt
    key must load without error."""
    raw = {
        "gateway": {"base_url": "http://x", "gateway_token": "t", "session_key": "s"},
        "audio_understanding": {
            "backend": "gemini",
            "gemini": {"api_key": "K"},
        },
        "tts": {"backend": "elevenlabs", "elevenlabs": {"api_key": "K", "voice_id": "v"}},
        "playback": {"default_device": "Living Room speaker"},
        "room": {"id": "lr", "name": "Living Room"},
        "home_routing": {
            "routing_prompt": "old routing text that should be ignored",
        },
    }
    store = ConfigStore(tmp_path / "runtime.json")
    store.apply(raw)
    reloaded = ConfigStore(tmp_path / "runtime.json").load()
    assert reloaded is not None
    assert reloaded.audio_understanding.gemini is not None
