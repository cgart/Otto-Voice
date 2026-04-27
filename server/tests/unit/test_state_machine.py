import pytest

from otto_voice.core.state import IllegalTransition, RuntimeState, StateMachine


def test_initial_state_is_unconfigured():
    sm = StateMachine()
    assert sm.state == RuntimeState.UNCONFIGURED


def test_unconfigured_to_idle():
    sm = StateMachine()
    sm.transition(RuntimeState.IDLE)
    assert sm.state == RuntimeState.IDLE


def test_idle_to_wake_to_capture_to_processing_to_responding_to_cooldown_to_idle():
    sm = StateMachine()
    sm.transition(RuntimeState.IDLE)
    for s in [
        RuntimeState.WAKE_HIT,
        RuntimeState.CAPTURING,
        RuntimeState.PROCESSING,
        RuntimeState.RESPONDING,
        RuntimeState.COOLDOWN,
        RuntimeState.IDLE,
    ]:
        sm.transition(s)
    assert sm.state == RuntimeState.IDLE


def test_illegal_transition_raises():
    sm = StateMachine()
    sm.transition(RuntimeState.IDLE)
    with pytest.raises(IllegalTransition):
        sm.transition(RuntimeState.RESPONDING)


def test_error_reachable_from_each_op_state():
    for entry in [
        RuntimeState.WAKE_HIT,
        RuntimeState.CAPTURING,
        RuntimeState.PROCESSING,
        RuntimeState.RESPONDING,
    ]:
        sm = StateMachine()
        sm.transition(RuntimeState.IDLE)
        # Walk down to the entry state
        path = [
            RuntimeState.WAKE_HIT,
            RuntimeState.CAPTURING,
            RuntimeState.PROCESSING,
            RuntimeState.RESPONDING,
        ]
        for s in path[: path.index(entry) + 1]:
            sm.transition(s)
        sm.transition(RuntimeState.ERROR, reason="test")
        assert sm.state == RuntimeState.ERROR
        sm.transition(RuntimeState.IDLE)
        assert sm.state == RuntimeState.IDLE


def test_can_accept_wake_only_in_idle_unmuted():
    sm = StateMachine()
    assert not sm.can_accept_wake()  # UNCONFIGURED
    sm.transition(RuntimeState.IDLE)
    assert sm.can_accept_wake()
    sm.set_muted(True)
    assert not sm.can_accept_wake()
    sm.set_muted(False)
    sm.transition(RuntimeState.WAKE_HIT)
    assert not sm.can_accept_wake()


def test_snapshot_reflects_recorded_understanding():
    sm = StateMachine()
    sm.transition(RuntimeState.IDLE)
    sm.record_understanding("hi otto", "Alex", "kitchen")
    snap = sm.snapshot()
    assert snap.last_transcript == "hi otto"
    assert snap.last_speaker == "Alex"
    assert snap.last_scene_summary == "kitchen"


def test_listener_is_called_on_change():
    sm = StateMachine()
    seen = []
    sm.add_listener(lambda s: seen.append(s.state))
    sm.transition(RuntimeState.IDLE)
    sm.set_muted(True)
    assert RuntimeState.IDLE in seen
