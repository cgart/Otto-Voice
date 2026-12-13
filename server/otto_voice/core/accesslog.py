"""aiohttp access logging at DEBUG (except error responses).

aiohttp logs every HTTP request at INFO on the ``aiohttp.access`` logger
(classified as the ``external`` subsystem by `webadmin.logbuffer`). At the
default ``OTTO_LOG_LEVEL=INFO`` that means routine requests — Docker's
``/healthz`` HEALTHCHECK, Home Assistant's ``/state`` polling, and the
Control Web Console's own ``/api/logs`` reload — keep flooding the
captured log stream.

`DebugAccessLogger` drops successful responses to DEBUG so the console's
level filter (e.g. "INFO+") hides them, while error responses (status
``>= 400``) stay at INFO so misconfigured clients and server errors
remain visible in the default view. Install it by passing
``access_log_class=DebugAccessLogger`` to every ``web.AppRunner(...)``.
"""
from __future__ import annotations

import logging

from aiohttp.web_log import AccessLogger
from aiohttp.web_request import BaseRequest
from aiohttp.web_response import StreamResponse


class DebugAccessLogger(AccessLogger):
    """`aiohttp.web_log.AccessLogger` that reports successes at DEBUG.

    The parent hardcodes ``self.logger.info(...)`` in `log`. Here the
    emitted level follows the response status: errors (``>= 400``) are
    logged at INFO, everything else at DEBUG. `enabled` is inherited from
    the parent and still gates on `logging.INFO`, so error lines survive
    even when the root logger is at the default INFO level (the line is
    formatted but discarded for the DEBUG-only successes — the trade-off
    aiohttp itself made before it grew the `enabled` fast-path).
    """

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

            message = self._log_format % tuple(values)
            if response.status >= 400:
                self.logger.info(message, extra=extra)
            else:
                self.logger.debug(message, extra=extra)
        except Exception:  # pragma: no cover - defensive; logging must never throw
            self.logger.exception("Error in logging")


__all__ = ["DebugAccessLogger"]
