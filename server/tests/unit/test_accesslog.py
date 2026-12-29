"""Tests for `otto_voice.core.accesslog` — aiohttp access lines for
successful responses are emitted at DEBUG instead of INFO so the Control
Web Console's "INFO+" level filter hides routine HTTP request noise
(healthz, /state, the console's own /api/logs reload), while error
responses stay at INFO."""
from __future__ import annotations

import logging
from types import SimpleNamespace

from otto_voice.core.accesslog import DebugAccessLogger


class _Headers:
    def __init__(self, values: dict[str, str]) -> None:
        self._values = values

    def get(self, key: str, default: str) -> str:
        return self._values.get(key, default)


def _log_once(access: DebugAccessLogger, status: int, caplog) -> logging.LogRecord:
    logger = logging.getLogger("otto_voice.test.access")
    request = SimpleNamespace(
        remote="198.51.100.50",
        method="GET",
        path_qs="/state",
        version=SimpleNamespace(major=1, minor=1),
        headers=_Headers({"Referer": "-", "User-Agent": "HomeAssistant"}),
    )
    response = SimpleNamespace(status=status, body_length=896)

    with caplog.at_level(logging.DEBUG, logger=logger.name):
        access.log(request, response, 0.5)

    records = [r for r in caplog.records if r.name == logger.name]
    assert len(records) == 1
    return records[0]


def test_success_logs_at_debug(caplog):
    logger = logging.getLogger("otto_voice.test.access")
    access = DebugAccessLogger(logger)
    record = _log_once(access, 200, caplog)

    assert record.levelno == logging.DEBUG
    assert record.levelname == "DEBUG"
    assert "GET /state HTTP/1.1" in record.getMessage()
    assert "200" in record.getMessage()
    # The default LOG_FORMAT ends with two %{...}i atoms, which exercise
    # the tuple-key branch and land in a nested `request_header` extra.
    assert record.request_header == {"Referer": "-", "User-Agent": "HomeAssistant"}


def test_error_response_logs_at_info(caplog):
    logger = logging.getLogger("otto_voice.test.access")
    access = DebugAccessLogger(logger)
    record = _log_once(access, 502, caplog)

    assert record.levelno == logging.INFO
    assert record.levelname == "INFO"
    assert "GET /state HTTP/1.1" in record.getMessage()
    assert "502" in record.getMessage()
