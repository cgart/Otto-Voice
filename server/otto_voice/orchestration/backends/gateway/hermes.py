"""Hermes provider — request shape for the Hermes Gateway.

Implements ORCH-R67 / ORCH-R68. The Hermes Gateway is also
OpenAI-compatible but has a simpler header surface and no
`[VOICE_INTERCOM_API]` envelope: just bearer auth, a single
session-key header, and a body whose ``model`` is sourced from
``backend_model_override``.
"""
from __future__ import annotations

from .connector import VoiceEvent


def build_headers(
    *,
    token: str,
    session_key: str,
) -> dict[str, str]:
    """Return the Hermes-provider HTTP headers (ORCH-R67).

    No `x-openclaw-*` headers are sent; `message_channel` is ignored
    by the Hermes Gateway.
    """
    return {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "x-hermes-session-key": session_key,
    }


def build_body(
    *,
    voice_event: VoiceEvent,
    model: str,
    instruction: str,
) -> dict:
    """Return the Hermes-provider request body (ORCH-R68).

    `model` is `backend_model_override` (required for Hermes — see
    CORE-R14). Content is `voice_event.text` followed by the shared
    `[VOICE_INTERCOM_INSTRUCTION:]` block (ORCH-R6A); no
    `[VOICE_INTERCOM_API]` prefix and no OpenClaw-specific
    tool-restriction addendum.
    """
    return {
        "model": model,
        "messages": [
            {
                "role": "user",
                "content": f"{voice_event.text}\n\n{instruction}",
            }
        ],
    }
