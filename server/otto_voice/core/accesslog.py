"""aiohttp access logging at DEBUG instead of INFO.

aiohttp logs every HTTP request at INFO on the ``aiohttp.access`` logger
(classified as the ``external`` subsystem by `webadmin.logbuffer`). At the
default ``OTTO_LOG_LEVEL=INFO`` that means routine requests — Docker's
``/healthz`` HEALTHCHECK, Home Assistant's ``/state`` polling, and the
Control Web Console's own ``/api/logs`` reload — keep flooding the
captured log stream.

`DebugAccessLogger` emits those lines at DEBUG instead, so the console's
level filter (e.g. "INFO+") hides them while the detail stays available
under ``OTTO_LOG_LEVEL=DEBUG``. Install it by passing
``access_log_class=DebugAccessLogger`` to every ``web.AppRunner(...)``.
"""
from __future__ import annotations

import logging

from aiohttp.web_log import AccessLogger
from aiohttp.web_request import BaseRequest
from aiohttp.web_response import StreamResponse


class DebugAccessLogger(AccessLogger):
    """`aiohttp.web_log.AccessLogger` that reports at DEBUG, not INFO.

    The parent hardcodes ``self.logger.info(...)`` in `log` and gates on
    `logging.INFO` in `enabled`; both are overridden here so the line is
    formatted and emitted as a DEBUG record. When the root logger is at
    the default INFO level the access record is therefore dropped, and
    when it is at DEBUG the console can still filter it back out.
    """

    @property
    def enabled(self) -> bool:
        # Avoid formatting the log line when it will not be emitted at
        # the current effective level.
        return self.logger.isEnabledFor(logging.DEBUG)

    def log(self, request: BaseRequest, response: StreamResponse, time: float) -> None:
        try:
            fmt_info = self._format_line(request, response, time)

            values: list[str] = []
            extra: dict[str, str | dict[str, str]] = {}
            for key, value in fmt_info:
                values.append(value)
                if isinstance(key, str):
                    extra[key] = value
                else:
                    k1, k2 = key
                    dct: dict[str, str] = extra.get(k1, {})  # type: ignore[assignment]
                    dct[k2] = value
                    extra[k1] = dct

            self.logger.debug(self._log_format % tuple(values), extra=extra)
        except Exception:  # pragma: no cover - defensive; logging must never throw
            self.logger.exception("Error in logging")


__all__ = ["DebugAccessLogger"]
