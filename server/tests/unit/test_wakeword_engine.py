"""OpenWakeWordEngine tests with the openwakeword SDK mocked.

Production code does ``from openwakeword.model import Model`` lazily
inside ``__init__``. We pre-install a fake ``openwakeword.model`` module
so the import succeeds and we control the score the predictor returns.
"""
from __future__ import annotations

import sys
from types import ModuleType
from unittest.mock import MagicMock

import numpy as np
import pytest

from otto_voice.capture.wakeword import CooldownGate, FakeWakeEngine, OpenWakeWordEngine


@pytest.fixture
def fake_oww_module(monkeypatch):
    """Install a fake openwakeword.model.Model that we can program."""
    fake_model_class = MagicMock(name="Model")

    def _factory(wakeword_models, inference_framework="tflite"):
        instance = MagicMock(name="ModelInstance")
        # Pretend it loaded one model with a key derived from the path
        key = wakeword_models[0].rsplit("/", 1)[-1].rsplit(".", 1)[0]
        instance.models = {key: object()}
        instance.inference_framework = inference_framework
        instance._scripted_score = 0.0
        instance._reset_calls = 0

        def _predict(_arr):
            return {key: instance._scripted_score}

        def _reset():
            instance._reset_calls += 1
            instance._scripted_score = 0.0

        instance.predict = MagicMock(side_effect=_predict)
        instance.reset = MagicMock(side_effect=_reset)
        return instance

    fake_model_class.side_effect = _factory

    fake_pkg = ModuleType("openwakeword")
    fake_model_mod = ModuleType("openwakeword.model")
    fake_model_mod.Model = fake_model_class  # type: ignore[attr-defined]
    fake_pkg.model = fake_model_mod  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "openwakeword", fake_pkg)
    monkeypatch.setitem(sys.modules, "openwakeword.model", fake_model_mod)
    return fake_model_class


def _make_engine(fake_oww_module, *, threshold: float = 0.5):
    engine = OpenWakeWordEngine(
        satellite_id="sat1",
        model_path="/models/wakeword/ok_otto.onnx",
        phrase_id="ok_otto",
        confidence_threshold=threshold,
    )
    return engine


def test_engine_init_loads_model_and_picks_first_key(fake_oww_module):
    """@req CAP-R22 @req CAP-R27: load the model, key on the first model
    name, and select the onnx framework for a .onnx model path."""
    engine = _make_engine(fake_oww_module)
    assert engine.satellite_id == "sat1"
    assert engine.phrase_id == "ok_otto"
    fake_oww_module.assert_called_once_with(
        wakeword_models=["/models/wakeword/ok_otto.onnx"],
        inference_framework="onnx",
    )


def test_engine_init_selects_tflite_framework_for_tflite_model(fake_oww_module):
    """@req CAP-R27: a non-.onnx model path selects the tflite framework
    (openWakeWord's default), so .tflite models still load."""
    OpenWakeWordEngine(
        satellite_id="sat1",
        model_path="/models/wakeword/ok_otto.tflite",
        phrase_id="ok_otto",
        confidence_threshold=0.5,
    )
    fake_oww_module.assert_called_once_with(
        wakeword_models=["/models/wakeword/ok_otto.tflite"],
        inference_framework="tflite",
    )


def test_engine_feed_below_threshold_returns_none(fake_oww_module, tone_pcm16):
    engine = _make_engine(fake_oww_module, threshold=0.9)
    engine._model._scripted_score = 0.1  # type: ignore[attr-defined]
    assert engine.feed(tone_pcm16(40)) is None


def test_engine_feed_above_threshold_emits_event_and_resets(fake_oww_module, tone_pcm16):
    engine = _make_engine(fake_oww_module, threshold=0.5)
    engine._model._scripted_score = 0.8  # type: ignore[attr-defined]
    evt = engine.feed(tone_pcm16(40))
    assert evt is not None
    assert evt.satellite_id == "sat1"
    assert evt.phrase_id == "ok_otto"
    assert evt.confidence == pytest.approx(0.8)
    # The engine's internal model.reset must have been called once.
    assert engine._model._reset_calls == 1  # type: ignore[attr-defined]


def test_engine_feed_empty_pcm_short_circuits(fake_oww_module):
    engine = _make_engine(fake_oww_module)
    assert engine.feed(b"") is None
    # No predict / reset calls happened
    assert engine._model.predict.called is False  # type: ignore[attr-defined]


def test_engine_reset_proxies_to_model(fake_oww_module):
    engine = _make_engine(fake_oww_module)
    engine.reset()
    assert engine._model._reset_calls == 1  # type: ignore[attr-defined]


def test_engine_feed_score_missing_key_uses_zero(fake_oww_module, tone_pcm16):
    """If the model dict doesn't contain our key, score defaults to 0."""
    engine = _make_engine(fake_oww_module)
    # Force predict to return a dict that doesn't contain our key
    engine._model.predict = MagicMock(return_value={"some_other_key": 0.99})  # type: ignore[attr-defined]
    assert engine.feed(tone_pcm16(40)) is None


# -------------------- CooldownGate -----------------------------------------


def test_cooldown_gate_property_returns_configured_seconds():
    gate = CooldownGate(cooldown_seconds=1.5)
    assert gate.cooldown_seconds == 1.5


def test_cooldown_gate_admit_uses_monotonic_when_now_none():
    gate = CooldownGate(cooldown_seconds=0.0)  # never blocks
    assert gate.admit() is True
    assert gate.admit() is True


def test_cooldown_gate_force_block_uses_monotonic_when_now_none():
    gate = CooldownGate(cooldown_seconds=10.0)
    gate.force_block()
    # admit() right after should be blocked
    assert gate.admit() is False


# -------------------- FakeWakeEngine ---------------------------------------


def test_fake_wake_engine_default_init_values():
    eng = FakeWakeEngine()
    assert eng.satellite_id == "test"
    assert eng.phrase_id == "ok_otto"
    assert eng.feed(b"") is None


def test_engine_feed_near_miss_logs_debug(fake_oww_module, tone_pcm16, caplog):
    """@req CAP-R28: a sub-threshold score above the near-miss floor is
    logged at DEBUG so an operator can watch the score stream and tune the
    threshold."""
    import logging as _logging

    engine = _make_engine(fake_oww_module, threshold=0.9)
    engine._model._scripted_score = 0.42  # type: ignore[attr-defined]
    with caplog.at_level(_logging.DEBUG, logger="otto_voice.capture.wakeword"):
        assert engine.feed(tone_pcm16(40)) is None
    msgs = [r.getMessage() for r in caplog.records]
    assert any("near-miss" in m and "confidence=0.420" in m for m in msgs)
