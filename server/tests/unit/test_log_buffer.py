"""Tests for `otto_voice.webadmin.logbuffer` — subsystem classification,
the in-memory ring buffer, the capture handler, and idempotent install
(WEB-R10..R19)."""
from __future__ import annotations

import logging

import pytest

from otto_voice.webadmin.logbuffer import (
    SUBSYSTEMS,
    LogCaptureHandler,
    LogRingBuffer,
    install_log_capture,
    subsystem_of,
)


@pytest.mark.parametrize(
    "logger_name,expected",
    [
        ("otto_voice.orchestration.backends.gateway.hermes", "gateway"),
        ("otto_voice.orchestration.backends.gateway", "gateway"),
        ("otto_voice.orchestration.backends.audio_understanding.gemini", "audio_understanding"),
        ("otto_voice.orchestration.orchestrator", "orchestration"),
        ("otto_voice.capture.wakeword", "audio_processing"),
        ("otto_voice.core.ingest", "ingest"),
        ("otto_voice.media_server.server", "media_server"),
        ("otto_voice.webadmin.server", "webadmin"),
        ("otto_voice.core.api", "core"),
        ("otto_voice.core", "core"),  # exact-prefix match
        ("aiohttp.access", "external"),
        ("", "external"),
    ],
)
def test_subsystem_classification(logger_name, expected):
    assert subsystem_of(logger_name) == expected


def test_subsystems_list_has_no_duplicates_and_includes_external():
    assert len(SUBSYSTEMS) == len(set(SUBSYSTEMS))
    assert "external" in SUBSYSTEMS
    assert "gateway" in SUBSYSTEMS and "media_server" in SUBSYSTEMS


def _entry(seq_logger="otto_voice.core.api", level="INFO", levelno=20, msg="m"):
    return {
        "ts": "2026-06-13T00:00:00+00:00",
        "level": level,
        "levelno": levelno,
        "logger": seq_logger,
        "subsystem": subsystem_of(seq_logger),
        "message": msg,
    }


def test_ring_buffer_append_assigns_increasing_seq():
    buf = LogRingBuffer(capacity=5)
    a = buf.append(_entry())
    b = buf.append(_entry())
    assert a["seq"] == 1 and b["seq"] == 2
    assert buf.last_seq() == 2


def test_ring_buffer_eviction_bounded_by_capacity():
    buf = LogRingBuffer(capacity=3)
    for _ in range(5):
        buf.append(_entry())
    # Only the last 3 remain; seq keeps climbing.
    remaining = buf.tail(100)
    assert len(remaining) == 3
    assert [e["seq"] for e in remaining] == [3, 4, 5]
    assert buf.last_seq() == 5


def test_ring_buffer_since_cursor():
    buf = LogRingBuffer()
    buf.append(_entry())
    buf.append(_entry())
    third = buf.append(_entry())
    assert [e["seq"] for e in buf.since(1)] == [2, 3]
    assert buf.since(third["seq"]) == []


def test_ring_buffer_tail_filters_by_subsystem_and_level():
    buf = LogRingBuffer()
    buf.append(_entry("otto_voice.core.api", "INFO", 20))
    buf.append(_entry("otto_voice.media_server.server", "ERROR", 40))
    buf.append(_entry("otto_voice.media_server.server", "DEBUG", 10))

    media = buf.tail(100, subsystem="media_server")
    assert len(media) == 2

    errors = buf.tail(100, min_levelno=40)
    assert len(errors) == 1 and errors[0]["levelno"] == 40

    media_errors = buf.tail(100, subsystem="media_server", min_levelno=30)
    assert len(media_errors) == 1


def test_ring_buffer_tail_limit_window_and_zero():
    buf = LogRingBuffer()
    for _ in range(10):
        buf.append(_entry())
    assert len(buf.tail(3)) == 3
    assert buf.tail(0) == []          # limit 0 -> empty window
    assert len(buf.tail(-1)) == 10    # negative -> no windowing


def test_ring_buffer_clear():
    buf = LogRingBuffer()
    buf.append(_entry())
    buf.clear()
    assert buf.tail(10) == []
    # seq is not reset, so cursors stay monotonic across clears.
    assert buf.last_seq() == 1


def test_capture_handler_emit_appends_structured_entry():
    buf = LogRingBuffer()
    handler = LogCaptureHandler(buf)
    record = logging.LogRecord(
        name="otto_voice.media_server.server",
        level=logging.WARNING,
        pathname=__file__,
        lineno=1,
        msg="hi %s",
        args=("there",),
        exc_info=None,
    )
    handler.emit(record)
    entries = buf.tail(10)
    assert len(entries) == 1
    e = entries[0]
    assert e["subsystem"] == "media_server"
    assert e["level"] == "WARNING" and e["levelno"] == 30
    assert e["message"] == "hi there"
    assert e["logger"] == "otto_voice.media_server.server"
    assert e["ts"].endswith("+00:00")


def test_install_log_capture_is_idempotent_and_preserves_other_handlers():
    fake_root = logging.getLogger("otto_voice_test_install_root")
    fake_root.handlers.clear()
    # A pre-existing non-capture handler must be left untouched (the
    # install loop only strips prior LogCaptureHandlers).
    keep = logging.NullHandler()
    fake_root.addHandler(keep)
    buf = LogRingBuffer()
    h1 = install_log_capture(buf, root=fake_root)
    h2 = install_log_capture(buf, root=fake_root)
    capture_handlers = [h for h in fake_root.handlers if isinstance(h, LogCaptureHandler)]
    assert len(capture_handlers) == 1
    assert h1 not in fake_root.handlers and h2 in fake_root.handlers
    assert keep in fake_root.handlers  # non-capture handler preserved
    fake_root.handlers.clear()


def test_install_log_capture_routes_real_logger_records():
    fake_root = logging.getLogger("otto_voice")  # real subsystem prefix
    buf = LogRingBuffer()
    handler = install_log_capture(buf, root=fake_root)
    prev_level = fake_root.level
    fake_root.setLevel(logging.INFO)
    try:
        logging.getLogger("otto_voice.capture.silence").info("frame done")
        msgs = [e["message"] for e in buf.tail(50)]
        assert "frame done" in msgs
        assert any(e["subsystem"] == "audio_processing" for e in buf.tail(50))
    finally:
        fake_root.removeHandler(handler)
        fake_root.setLevel(prev_level)
