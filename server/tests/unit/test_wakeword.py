import time

from otto_voice.capture.wakeword import CooldownGate, FakeWakeEngine


def test_fake_engine_emits_after_trigger():
    eng = FakeWakeEngine(satellite_id="s1", phrase_id="ok_otto")
    assert eng.feed(b"\x00" * 100) is None
    eng.trigger()
    evt = eng.feed(b"\x00" * 100)
    assert evt is not None
    assert evt.satellite_id == "s1"
    assert evt.phrase_id == "ok_otto"
    assert evt.confidence == 1.0


def test_fake_engine_resets():
    eng = FakeWakeEngine()
    eng.trigger()
    eng.reset()
    assert eng.feed(b"") is None


def test_cooldown_gate_blocks_repeat():
    gate = CooldownGate(cooldown_seconds=2.0)
    t0 = time.monotonic()
    assert gate.admit(t0) is True
    assert gate.admit(t0 + 0.5) is False
    assert gate.admit(t0 + 2.5) is True


def test_cooldown_force_block():
    gate = CooldownGate(cooldown_seconds=1.0)
    t0 = time.monotonic()
    gate.force_block(t0)
    assert gate.admit(t0 + 0.1) is False
    assert gate.admit(t0 + 1.5) is True
