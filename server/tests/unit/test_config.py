import json
from pathlib import Path

import pytest

from otto_voice.core.config import ConfigStore, RuntimeConfig


def _payload(**overrides) -> dict:
    base = {
        "gateway": {
            "base_url": "https://example",
            "gateway_token": "tok",
            "session_key": "sess",
        },
        "audio_understanding": {
            "backend": "gemini",
            "gemini": {"api_key": "K"},
        },
        "tts": {
            "backend": "elevenlabs",
            "elevenlabs": {"api_key": "K", "voice_id": "v"},
        },
        "playback": {"default_device": "Living Room speaker"},
        "room": {"id": "lr", "name": "Living Room"},
    }
    base.update(overrides)
    return base


def test_load_returns_none_when_missing(tmp_path: Path):
    store = ConfigStore(tmp_path / "runtime.json")
    assert store.load() is None


def test_apply_persists_and_returns_config(tmp_path: Path):
    store = ConfigStore(tmp_path / "runtime.json")
    cfg = store.apply(_payload())
    assert isinstance(cfg, RuntimeConfig)
    assert (tmp_path / "runtime.json").exists()
    raw = json.loads((tmp_path / "runtime.json").read_text())
    assert raw["gateway"]["session_key"] == "sess"


def test_required_secrets_detects_missing_for_elevenlabs(tmp_path: Path):
    p = _payload(tts={"backend": "elevenlabs"})
    store = ConfigStore(tmp_path / "runtime.json")
    cfg = store.apply(p)
    missing = cfg.required_secrets()
    assert "tts.elevenlabs.api_key" in missing


def test_required_secrets_detects_missing_for_gemini_au(tmp_path: Path):
    p = _payload(audio_understanding={"backend": "gemini"})
    store = ConfigStore(tmp_path / "runtime.json")
    cfg = store.apply(p)
    assert "audio_understanding.gemini.api_key" in cfg.required_secrets()


def test_required_secrets_empty_when_all_present(tmp_path: Path):
    store = ConfigStore(tmp_path / "runtime.json")
    cfg = store.apply(_payload())
    assert cfg.required_secrets() == []


def test_validation_rejects_oob_ringbuffer(tmp_path: Path):
    p = _payload()
    p["audio"] = {"ring_buffer_seconds": 60.0}
    store = ConfigStore(tmp_path / "runtime.json")
    with pytest.raises(Exception):
        store.apply(p)


def test_file_mode_is_0600(tmp_path: Path):
    store = ConfigStore(tmp_path / "runtime.json")
    store.apply(_payload())
    mode = (tmp_path / "runtime.json").stat().st_mode & 0o777
    assert mode == 0o600


def test_runtime_json_honours_esphome_udp_port(tmp_path: Path):
    store = ConfigStore(tmp_path / "runtime.json")
    cfg = store.apply(_payload(esphome={"host": "192.168.1.5", "udp_port": 6055}))
    assert cfg.esphome.udp_port == 6055


def test_esphome_udp_port_out_of_range_rejected(tmp_path: Path):
    store = ConfigStore(tmp_path / "runtime.json")
    with pytest.raises(Exception):
        store.apply(_payload(esphome={"host": "192.168.1.5", "udp_port": 70000}))
