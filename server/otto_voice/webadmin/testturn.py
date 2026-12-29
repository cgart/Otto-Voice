"""Test-message detection-format template.

The Control Web Console's test-message flow lets an operator type a
message and inject it as if the audio-understanding (Gemini) stage had
produced it, so the turn runs through the *real* state machine
(`Orchestrator.inject_understanding`). The simulated detection result is
built from a JSON template — the same shape Gemini is instructed to
return — with a placeholder marking where the typed message goes. The
operator edits the message and, if they want, the template too.

This module owns the default template + placeholder and the (pure)
substitution helper. It is plain string/JSON handling — no dependency on
the orchestration package — so it respects the `webadmin → core only`
layering. The rendered string is parsed into the canonical
`AudioUnderstanding` by the caller (`main.App._on_test_turn`).
"""
from __future__ import annotations

import json

# Token in the template that is replaced by the operator's message.
TEST_TEXT_PLACEHOLDER = "[text]"

# Default detection-format template. Mirrors the JSON schema Gemini is
# asked to return (see the audio-understanding backend's PROMPT). The
# defaults describe an intelligible utterance directed at the assistant,
# so a plain message goes straight through; the operator can flip
# `is_directed_at_assistant` to false, change tone/scene, etc.
DEFAULT_TEST_TEMPLATE = """{
  "speaker": "unknown",
  "heard": "[text]",
  "tone": "neutral",
  "background": {"type": "quiet", "detail": ""},
  "actions": [],
  "scene": "home",
  "is_intelligible_speech": true,
  "is_directed_at_assistant": true,
  "route": "main"
}"""


def render_test_template(text: str, template: str | None = None) -> str:
    """Substitute `text` into `template` at `TEST_TEXT_PLACEHOLDER`.

    The message is JSON-string-escaped before substitution so quotes,
    backslashes, and newlines in the typed text cannot break the
    surrounding JSON. Returns the rendered JSON string; the caller
    validates it against the `AudioUnderstanding` schema.
    """
    tmpl = template if template is not None else DEFAULT_TEST_TEMPLATE
    escaped = json.dumps(text)[1:-1]  # drop the surrounding quotes
    return tmpl.replace(TEST_TEXT_PLACEHOLDER, escaped)
