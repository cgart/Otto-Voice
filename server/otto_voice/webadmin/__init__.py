"""`otto_voice.webadmin` — Control Web Console.

A self-contained operator console (HTTP, default port 8768) for
inspecting per-subsystem log output and switching any runtime
parameter, exposing the same controls as the Home Assistant custom
integration plus full-config and log visibility. See `README.md`
(`WEB-R*` requirements) and `docs/contracts/control-web-console.md`.
"""
from __future__ import annotations

from .logbuffer import (
    SUBSYSTEMS,
    LogCaptureHandler,
    LogRingBuffer,
    install_log_capture,
    subsystem_of,
)
from .params import SECRET_FIELD_NAMES, describe_parameters, nest_path, redact
from .server import WebAdminServer

__all__ = [
    "SUBSYSTEMS",
    "SECRET_FIELD_NAMES",
    "LogRingBuffer",
    "LogCaptureHandler",
    "WebAdminServer",
    "install_log_capture",
    "subsystem_of",
    "describe_parameters",
    "redact",
    "nest_path",
]
