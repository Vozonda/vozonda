"""Script writing, contract validation and bounded revision (PHASE 12).

The script is the core contract: a list of ``{"speaker", "text"}`` lines.
The simulated writer is deterministic and grounded: every line is built from
a source item and every required item is named. The external writer follows
the mode's versioned prompt and must pass the same validation.
"""

from __future__ import annotations

from collections.abc import Callable

from .config import ContentSettings
from .coverage import CoverageReport
from .errors import ValidationError
from .llm import LLMClient, speaker_names
from .models import CoverageItem, EpisodePlan, ScriptSegment
from .prompts import episode_prompt, system_prompt

_MAX_LINE_CHARS = 900


def validate_script(lines: list[dict], allowed_speakers: list[str]) -> list[ScriptSegment]:
    """Check the core script contract and convert it to segments."""
    if not isinstance(lines, list) or not lines:
        raise ValidationError("script is empty")
    canonical = {name.lower(): name for name in allowed_speakers}
    segments: list[ScriptSegment] = []
    for index, line in enumerate(lines):
        if not isinstance(line, dict):
            raise ValidationError(f"script line {index} is not an object")
        raw_speaker = str(line.get("speaker", "")).strip()
        text = str(line.get("text", "")).strip()
        if not raw_speaker:
            raise ValidationError(f"script line {index} has no speaker")
        speaker = canonical.get(raw_speaker.lower())
        if speaker is None:
            raise ValidationError(f"script line {index} uses unknown speaker {raw_speaker!r}")
        if not text:
            raise ValidationError(f"script line {index} has no text")
        if len(text) > _MAX_LINE_CHARS:
            raise ValidationError(f"script line {index} is longer than {_MAX_LINE_CHARS} characters")
        segments.append(
            ScriptSegment(
                speaker=speaker,
                text=text,
                episode_id=str(line.get("episode_id", "")),
                coverage_item_ids=[str(v) for v in line.get("coverage_item_ids", [])],
                pause_ms=int(line.get("pause_ms", 0) or 0),
            )
        )
    return segments


def _writer(settings: ContentSettings) -> Callable[[], str]:
    names = speaker_names(settings)
    counter = {"i": 0}

    def next_speaker() -> str:
        speaker = names[counter["i"] % len(names)]
        counter["i"] += 1
        return speaker

    return next_speaker


def simulated_episode_lines(
    plan: EpisodePlan,
    items: list[CoverageItem],
    settings: ContentSettings,
) -> list[dict]:
    """Deterministic, grounded script: one line per required item."""
    pick = _writer(settings)
    by_id = {item.item_id: item for item in items}
    lang = settings.language
    if lang.startswith("fa"):
        intro = f"در این قسمت درباره {plan.title} صحبت می‌کنیم."
        outro = f"این پایان {plan.title} بود. در قسمت بعد ادامه می‌دهیم."
    else:
        intro = f"In this episode we cover {plan.title}."
        outro = f"That closes {plan.title}. We continue in the next episode."

    lines: list[dict] = [{"speaker": pick(), "text": intro, "coverage_item_ids": []}]
    for item_id in plan.coverage_item_ids:
        item = by_id.get(item_id)
        if item is None:
            continue
        if lang.startswith("fa"):
            text = f"{item.statement}"
        else:
            text = f"{item.statement}"
        lines.append(
            {
                "speaker": pick(),
                "text": text,
                "coverage_item_ids": [item.item_id],
                "pause_ms": 120,
            }
        )
    lines.append({"speaker": pick(), "text": outro, "coverage_item_ids": []})
    return lines


async def write_episode(
    *,
    mode: str,
    plan: EpisodePlan,
    items: list[CoverageItem],
    settings: ContentSettings,
    llm: LLMClient,
    must_cover: list[str] | None = None,
    can_skip: list[str] | None = None,
    forbidden: list[str] | None = None,
    no_repeat: list[str] | None = None,
) -> list[ScriptSegment]:
    """Write one episode through the mode's prompt, then validate the contract."""
    speakers = speaker_names(settings)
    by_id = {item.item_id: item for item in items}
    statement_lines = [
        by_id[item_id].statement for item_id in plan.coverage_item_ids if item_id in by_id
    ]
    # Charter must_cover stores inventory ids, not source prose. Book writers
    # need this episode's actual source pack, including non-high-priority items;
    # other episodes' ids must never be spoken or invite invented context.
    if mode == "book":
        must_cover = list(dict.fromkeys(statement_lines))
    prompt = episode_prompt(
        mode,
        target_words=plan.target_words,
        language=settings.language,
        speakers=speakers,
        goal=plan.goal,
        items=statement_lines,
        must_cover=must_cover,
        can_skip=can_skip,
        forbidden=forbidden,
        no_repeat=no_repeat,
    )
    raw = await llm.call_json(
        task=f"{mode}_episode",
        prompt=prompt,
        system=system_prompt(mode),
        fallback=lambda: {"lines": simulated_episode_lines(plan, items, settings)},
        validate=_validate_lines,
    )
    lines = raw["lines"]
    segments = validate_script(lines, speakers)
    for segment in segments:
        segment.episode_id = plan.episode_id
    return segments


def _validate_lines(value: object) -> dict:
    if not isinstance(value, dict) or not isinstance(value.get("lines"), list):
        raise ValidationError("model answer must be an object with a lines array")
    return value


def lint_episode(lines: list[dict]) -> dict:
    """Reuse the core's deterministic Script Lint instead of a private copy.

    The core metric is written for two hosts. A monologue has no second
    speaker to react to, so the two dialogue-only warnings are dropped and the
    report says why instead of flagging a host for not answering himself.
    """
    from vozonda_api.script_lint import lint_script

    report = lint_script(lines)
    speakers = {str(line.get("speaker", "")).strip().lower() for line in lines}
    speakers.discard("")
    if len(speakers) <= 1:
        report["stats"]["dialogue_metrics"] = "not_applicable_single_speaker"
        report["warnings"] = [
            warning
            for warning in report["warnings"]
            if "other speaker" not in warning and "reactions" not in warning
        ]
    return report


def revise_for_coverage(
    segments: list[ScriptSegment],
    report: CoverageReport,
    items: list[CoverageItem],
    plan: EpisodePlan,
    settings: ContentSettings,
    *,
    source_text: str = "",
    max_rounds: int = 2,
    partial_threshold: float = 0.5,
    full_threshold: float = 0.999,
    allowed_numbers: set[str] | None = None,
) -> tuple[list[ScriptSegment], CoverageReport]:
    """Append grounded lines for missed or partial items, then re-audit."""
    from .coverage import audit_coverage

    by_id = {item.item_id: item for item in items}
    # Only this episode's items belong to this report. Auditing the whole
    # inventory here would mark another episode's material as missed and copy
    # it into this episode.
    plan_items = [
        by_id[item_id] for item_id in plan.coverage_item_ids if item_id in by_id
    ]
    result = list(segments)
    current = report
    for _round in range(max_rounds):
        incomplete = list(dict.fromkeys([*current.missed_items, *current.partial_items]))
        if not incomplete:
            break
        additions: list[ScriptSegment] = []
        for item_id in incomplete:
            if item_id not in plan.coverage_item_ids:
                continue
            item = by_id.get(item_id)
            if item is None:
                continue
            additions.append(
                ScriptSegment(
                    speaker="solo" if settings.speaker_mode == "single" else "a",
                    text=item.statement,
                    episode_id=plan.episode_id,
                    coverage_item_ids=[item.item_id],
                )
            )
        if not additions:
            break
        result.extend(additions)
        current = audit_coverage(
            result,
            plan_items,
            source_text=source_text,
            partial_threshold=partial_threshold,
            full_threshold=full_threshold,
            allowed_numbers=allowed_numbers,
        )
    return result, current
