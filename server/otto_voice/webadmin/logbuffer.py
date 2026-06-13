"""In-memory log capture + subsystem classification.

The Control Web Console (see `server.py`) reads recent log output from
every Otto Voice subsystem. Rather than tail the rotating JSON file on
disk, the console reads a bounded in-memory ring buffer that a single
`logging.Handler` (`LogCaptureHandler`) installed on the root logger
feeds. Each captured record is tagged with the **subsystem** it came
from so the console can group / filter by "audio processing", "media
server", "gateway", etc. (WEB-R10..R19).

Raw audio bytes never reach logging anywhere in the codebase (privacy
rule in `docs/deployment.md §Logs`); this only ever sees metadata
strings, so capturing them in memory is safe.
"""
from __future__ import annotations

import logging
import threading
from collections import deque
from datetime import datetime, timezone
from typing import Any

# Ordered (logger-name prefix, subsystem label). First match wins, so
# the most specific prefixes are listed first. The gateway and
# audio-understanding backends live *under* `orchestration`, so they
# must be matched before the generic `orchestration` prefix.
_SUBSYSTEM_PREFIXES: list[tuple[str, str]] = [
    ("otto_voice.orchestration.backends.gateway", "gateway"),
    ("otto_voice.orchestration.backends.audio_understanding", "audio_understanding"),
    ("otto_voice.orchestration", "orchestration"),
    ("otto_voice.capture", "audio_processing"),
    ("otto_voice.core.ingest", "ingest"),
    ("otto_voice.media_server", "media_server"),
    ("otto_voice.webadmin", "webadmin"),
    ("otto_voice.core", "core"),
]

# Stable, ordered list of subsystem labels surfaced by the console
# (WEB-R12). "external" collects records from non-Otto loggers
# (aiohttp, asyncio, third-party SDKs) so nothing is silently dropped.
SUBSYSTEMS: list[str] = [
    "audio_processing",
    "ingest",
    "orchestration",
    "audio_understanding",
    "gateway",
    "media_server",
    "core",
    "webadmin",
    "external",
]


def subsystem_of(logger_name: str) -> str:
    """Classify a logger name into one of the `SUBSYSTEMS` labels.

    A logger matches a prefix when it is exactly the prefix or a
    dotted child of it. Anything that does not match an Otto prefix
    (third-party libraries, the bare root logger) is "external".
    """
    for prefix, label in _SUBSYSTEM_PREFIXES:
        if logger_name == prefix or logger_name.startswith(prefix + "."):
            return label
    return "external"


class LogRingBuffer:
    """Thread-safe bounded ring buffer of structured log entries.

    The buffer is written from `LogCaptureHandler.emit`, which the
    logging framework may call on any thread, so all access is guarded
    by a lock. Each entry gets a monotonically increasing `seq` used by
    the console's websocket as a cursor for incremental tailing.
    """

    def __init__(self, capacity: int = 2000) -> None:
        self.capacity = capacity
        self._buf: deque[dict[str, Any]] = deque(maxlen=capacity)
        self._lock = threading.Lock()
        self._seq = 0

    def append(self, entry: dict[str, Any]) -> dict[str, Any]:
        """Stamp `entry` with the next `seq` and store it. Returns the
        stored entry (with `seq` populated)."""
        with self._lock:
            self._seq += 1
            stored = {"seq": self._seq, **entry}
            self._buf.append(stored)
            return stored

    def last_seq(self) -> int:
        with self._lock:
            return self._seq

    def since(self, cursor: int) -> list[dict[str, Any]]:
        """Return entries with `seq` strictly greater than `cursor`,
        oldest first."""
        with self._lock:
            return [e for e in self._buf if e["seq"] > cursor]

    def tail(
        self,
        limit: int = 200,
        *,
        subsystem: str | None = None,
        min_levelno: int = 0,
    ) -> list[dict[str, Any]]:
        """Return up to `limit` most recent entries (oldest first within
        the window) optionally filtered by `subsystem` (exact match) and
        a minimum numeric level (`min_levelno`)."""
        with self._lock:
            items = list(self._buf)
        if subsystem is not None:
            items = [e for e in items if e["subsystem"] == subsystem]
        if min_levelno > 0:
            items = [e for e in items if e["levelno"] >= min_levelno]
        if limit >= 0:
            items = items[-limit:] if limit else []
        return items

    def clear(self) -> None:
        with self._lock:
            self._buf.clear()


class LogCaptureHandler(logging.Handler):
    """`logging.Handler` that appends structured entries to a
    `LogRingBuffer`. Never raises out of `emit` (a logging handler that
    throws would break the very call site it is observing)."""

    def __init__(self, buffer: LogRingBuffer) -> None:
        super().__init__()
        self.buffer = buffer

    def emit(self, record: logging.LogRecord) -> None:
        try:
            entry = {
                "ts": datetime.fromtimestamp(record.created, timezone.utc).isoformat(),
                "level": record.levelname,
                "levelno": record.levelno,
                "logger": record.name,
                "subsystem": subsystem_of(record.name),
                "message": record.getMessage(),
            }
            self.buffer.append(entry)
        except Exception:  # pragma: no cover - defensive; logging must never throw
            self.handleError(record)


def install_log_capture(buffer: LogRingBuffer, *, root: logging.Logger | None = None) -> LogCaptureHandler:
    """Attach a `LogCaptureHandler` for `buffer` to the root logger.

    Idempotent: any previously installed `LogCaptureHandler` is removed
    first, so re-running this (e.g. when the process re-builds its
    `App`) never accumulates duplicate handlers. Returns the handler so
    callers can later `removeHandler` it.
    """
    target = root if root is not None else logging.getLogger()
    for existing in list(target.handlers):
        if isinstance(existing, LogCaptureHandler):
            target.removeHandler(existing)
    handler = LogCaptureHandler(buffer)
    target.addHandler(handler)
    return handler
