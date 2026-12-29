"""Audio-understanding prompt assembly.

All text sent to the Gemini audio-understanding model is assembled here from
configurable pieces. This keeps the AU prompt editable in the web console and
makes the final text unit-testable.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

from .config import RuntimeConfig

log = logging.getLogger(__name__)


@dataclass
class HistoryEntry:
    """One recent voice turn used as routing context."""

    age_seconds: int
    transcript: str
    route: str
    assistant_reply: str = ""


def format_history_block(entries: list[HistoryEntry]) -> str:
    """Turn recent voice turns into the text that replaces {history}."""
    if not entries:
        return "(no recent turns)"
    lines: list[str] = []
    for entry in entries:
        snippet = (entry.assistant_reply or "(no reply)")[:200]
        lines.append(
            f'- {entry.age_seconds}s ago: user "{entry.transcript}" '
            f'-> assistant "{snippet}" (route: {entry.route})'
        )
    return "\n".join(lines)


def assemble_au_prompt(
    config: RuntimeConfig,
    history_entries: list[HistoryEntry] | None = None,
) -> str:
    """Build the complete prompt sent to the audio-understanding model.

    The text is ``audio_understanding.gemini.prompt`` with the literal
    ``{history}`` token replaced by the formatted recent-turns list. If the
    prompt does not contain ``{history}``, nothing is added.

    Placeholders are substituted with plain ``str.replace``; ``str.format`` is
    never used because prompts may contain JSON braces.
    """
    gemini = config.audio_understanding.gemini
    prompt = gemini.prompt if gemini is not None else ""
    history_block = format_history_block(history_entries or [])
    prompt = prompt.replace("{history}", history_block)
    log.debug("assembled AU prompt:\n%s", prompt)
    return prompt
