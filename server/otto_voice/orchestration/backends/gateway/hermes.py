"""Hermes provider — request shape for the Hermes Gateway.

Implements ORCH-R67 / ORCH-R68. The Hermes Gateway is also
OpenAI-compatible but has a simpler header surface and no
`[VOICE_INTERCOM_API]` envelope: just bearer auth, the session
routing headers, and a body whose ``model`` is the cosmetic
``"hermes-agent"`` identifier (the actual LLM is configured
server-side on the Hermes deployment).
"""
from __future__ import annotations

from .connector import VoiceEvent

# The Hermes API server treats the body `model` as a cosmetic
# identifier; the real LLM is selected in the deployment's
# config.yaml. "hermes-agent" is the documented default name.
HERMES_MODEL_NAME = "hermes-agent"


def build_headers(
    *,
    token: str,
    session_key: str,
) -> dict[str, str]:
    """Return the Hermes-provider HTTP headers (ORCH-R67).

    `x-hermes-session-id` carries transcript continuity (every voice
    turn lands in the same Hermes transcript) and
    `x-hermes-session-key` scopes long-term memory providers; both
    are sourced from the configured ``session_key`` so voice turns
    bind to one stable agent session. No `x-openclaw-*` headers are
    sent; `message_channel` is ignored by the Hermes Gateway.
    """
    return {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "x-hermes-session-id": session_key,
        "x-hermes-session-key": session_key,
    }


def build_body(
    *,
    voice_event: VoiceEvent,
    instruction: str,
) -> dict:
    """Return the Hermes-provider request body (ORCH-R68).

    `model` is always the literal ``"hermes-agent"`` — the Hermes API
    server selects the actual LLM server-side, so
    `backend_model_override` is not consumed by this provider.
    Content is `voice_event.text` followed by the shared
    `[VOICE_INTERCOM_INSTRUCTION:]` block (ORCH-R6A); no
    `[VOICE_INTERCOM_API]` prefix and no OpenClaw-specific
    tool-restriction addendum.
    """
    return {
        "model": HERMES_MODEL_NAME,
        "messages": [
            {
                "role": "user",
                "content": f"{voice_event.text}\n\n{instruction}",
            }
        ],
    }
