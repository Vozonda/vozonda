"""Script text parser for speaker, pause, music and SFX markers (PHASE 14).

The stored script is the core ``{speaker, text}`` contract. A written script may
also carry stage directions, which must never be read by the voice:

    solo: Demand grew eight percent.
    [[pause:600]]
    [[music:intro-theme]]
    solo: The second point is smaller.
    [[sfx:whoosh]]

``[[pause:MS]]`` is attached to the segment before it, ``music`` and ``sfx``
become directives for the mixer. An unknown speaker is an error, so a typo in
a hand-edited script cannot silently become a third voice.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .errors import ValidationError
from .models import Directive, ScriptSegment

_MARKER = re.compile(r"^\[\[(pause|music|sfx):([^\]]*)\]\]$", re.IGNORECASE)
_SPEAKER_LINE = re.compile(r"^([A-Za-z][A-Za-z0-9_\-]*)\s*:\s*(.+)$")


@dataclass
class ParsedScript:
    segments: list[ScriptSegment] = field(default_factory=list)
    directives: list[Directive] = field(default_factory=list)

    def to_contract_lines(self) -> list[dict]:
        return [segment.to_contract_line() for segment in self.segments]

    def to_dict(self) -> dict:
        return {
            "segments": [segment.to_dict() for segment in self.segments],
            "directives": [directive.to_dict() for directive in self.directives],
        }


def parse_script_text(
    text: str,
    *,
    allowed_speakers: list[str],
    episode_id: str = "",
) -> ParsedScript:
    """Turn a written script into segments plus non-speech directives."""
    canonical = {name.lower(): name for name in allowed_speakers}
    parsed = ParsedScript()
    for line_number, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        marker = _MARKER.match(line)
        if marker:
            kind = marker.group(1).lower()
            value = marker.group(2).strip()
            if kind == "pause":
                try:
                    ms = int(value or 0)
                except ValueError as exc:
                    raise ValidationError(f"line {line_number}: pause needs milliseconds") from exc
                if parsed.segments:
                    parsed.segments[-1].pause_ms = max(parsed.segments[-1].pause_ms, ms)
                parsed.directives.append(
                    Directive(kind="pause", ms=ms, position=len(parsed.segments))
                )
                continue
            if not value:
                raise ValidationError(f"line {line_number}: {kind} needs a name")
            parsed.directives.append(
                Directive(kind=kind, value=value, position=len(parsed.segments))
            )
            continue
        match = _SPEAKER_LINE.match(line)
        if not match:
            raise ValidationError(f"line {line_number}: expected 'speaker: text' or a [[marker]]")
        speaker = canonical.get(match.group(1).lower())
        if speaker is None:
            raise ValidationError(
                f"line {line_number}: unknown speaker {match.group(1)!r}; "
                f"use one of {', '.join(allowed_speakers)}"
            )
        parsed.segments.append(
            ScriptSegment(speaker=speaker, text=match.group(2).strip(), episode_id=episode_id)
        )
    if not parsed.segments:
        raise ValidationError("script has no speaker lines")
    return parsed
