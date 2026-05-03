"""OpenClaw provider — request shape for the OpenClaw Gateway.

Implements ORCH-R63. The OpenClaw Gateway routes voice turns into an
existing OpenClaw session via per-call session-key headers and uses
the documented `[VOICE_INTERCOM_API]` envelope so the receiving
session treats it the same way as the local voice intercom flow.
"""
from __future__ import annotations

from .connector import VoiceEvent


def build_headers(
    *,
    token: str,
    session_key: str,
    message_channel: str | None,
    backend_model_override: str | None,
) -> dict[str, str]:
    """Return the OpenClaw-provider HTTP headers (ORCH-R63)."""
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "x-openclaw-session-key": session_key,
        "x-openclaw-message-channel": message_channel or "",
    }
    if backend_model_override:
        headers["x-openclaw-model"] = backend_model_override
    return headers


def build_body(
    *,
    voice_event: VoiceEvent,
    agent_target: str,
    instruction: str,
) -> dict:
    """Return the OpenClaw-provider request body (ORCH-R63).

    Wraps `voice_event.text` in the `[VOICE_INTERCOM_API]` envelope,
    appends the shared `[VOICE_INTERCOM_INSTRUCTION:]` block (ORCH-R6A),
    and adds an OpenClaw-specific addendum forbidding local OpenClaw
    TTS tooling and the legacy `NO_REPLY` pattern.
    """
    openclaw_addendum = (
        "[VOICE_INTERCOM_OPENCLAW_NOTES: Do NOT call speak.py, do NOT "
        "use exec tools for TTS, do NOT reply with NO_REPLY.]"
    )
    content = (
        f"[VOICE_INTERCOM_API] {voice_event.text}\n\n"
        f"{instruction}\n\n{openclaw_addendum}"
    )
    return {
        "model": agent_target,
        "messages": [
            {
                "role": "user",
                "content": content,
            }
        ],
    }
