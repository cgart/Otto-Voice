"""Tests for `otto_voice.core.accesslog` — aiohttp access lines are
emitted at DEBUG instead of INFO so the Control Web Console's "INFO+"
level filter hides routine HTTP request noise (healthz, /state, the
console's own /api/logs reload)."""
from __future__ import annotations

import logging
from types import SimpleNamespace

from otto_voice.core.accesslog import DebugAccessLogger


class _Headers:
    def __init__(self, values: dict[str, str]) -> None:
        self._values = values

    def get(self, key: str, default: str) -> str:
        return self._values.get(key, default)


def test_enabled_follows_debug_level():
    logger = logging.getLogger("aiohttp.access")
    access = DebugAccessLogger(logger)
    root = logging.getLogger()
    original = root.level
    try:
        root.setLevel(logging.INFO)
        assert access.enabled is False
        root.setLevel(logging.DEBUG)
        assert access.enabled is True
    finally:
        root.setLevel(original)


def test_log_emits_debug_record(caplog):
    logger = logging.getLogger("otto_voice.test.access")
    access = DebugAccessLogger(logger)

    request = SimpleNamespace(
        remote="192.168.1.50",
        method="GET",
        path_qs="/state",
        version=SimpleNamespace(major=1, minor=1),
        headers=_Headers({"Referer": "-", "User-Agent": "HomeAssistant"}),
    )
    response = SimpleNamespace(status=200, body_length=896)

    with caplog.at_level(logging.DEBUG, logger=logger.name):
        access.log(request, response, 0.5)

    records = [r for r in caplog.records if r.name == logger.name]
    assert len(records) == 1
    record = records[0]
    assert record.levelno == logging.DEBUG
    assert record.levelname == "DEBUG"
    assert "GET /state HTTP/1.1" in record.getMessage()
    assert "200" in record.getMessage()
    # The default LOG_FORMAT ends with two %{...}i atoms, which exercise
    # the tuple-key branch and land in a nested `request_header` extra.
    assert record.request_header == {"Referer": "-", "User-Agent": "HomeAssistant"}
