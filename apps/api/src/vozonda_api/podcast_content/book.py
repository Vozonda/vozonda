"""Book Charter, section decisions and series memory (PHASE 11).

Book Adaptation does not read the book line by line. Sections get a value
score; high-value sections become episodes, low-value sections are skipped or
merged, and every decision carries a reason. A charter records what must be
covered and what must never be introduced.
"""

from __future__ import annotations

from dataclasses import replace

from .config import ContentSettings
from .errors import ContentError
from .ids import sha256_text, stable_id
from .models import (
    BookCharter,
    CoverageItem,
    EpisodePlan,
    ScriptSegment,
    Section,
    SeriesMemory,
    SourceDocument,
)


def _section_items(items: list[CoverageItem]) -> dict[str, list[CoverageItem]]:
    grouped: dict[str, list[CoverageItem]] = {}
    for item in items:
        grouped.setdefault(item.section_id, []).append(item)
    return grouped


def _value(items: list[CoverageItem]) -> float:
    weight = {"high": 3.0, "medium": 1.0, "low": 0.2}
    return sum(weight.get(item.importance, 0.5) for item in items)


def _forbidden_terms(
    source: SourceDocument,
    decisions: dict[str, dict[str, str]],
) -> list[str]:
    """Topics the series must never introduce.

    An explicit list in the source metadata wins. Otherwise every skipped or
    deferred chapter title is a topic the series decided to leave out, so the
    writer may not smuggle it back in as "extra context".
    """
    explicit = source.metadata.get("forbidden_to_introduce") or []
    terms = [str(term).strip() for term in explicit if str(term).strip()]
    for section in source.sections:
        decision = decisions.get(section.section_id, {})
        if decision.get("decision") not in ("skipped", "deferred"):
            continue
        title = section.title.strip()
        if title and len(title) >= 3 and title not in terms:
            terms.append(title)
    return terms[:20]


def build_charter(
    source: SourceDocument,
    items: list[CoverageItem],
    settings: ContentSettings,
) -> tuple[BookCharter, dict[str, dict[str, str]]]:
    """Score every section and record a reasoned decision for it."""
    grouped = _section_items(items)
    scores = {section.section_id: _value(grouped.get(section.section_id, [])) for section in source.sections}
    top = max(scores.values(), default=0.0) or 1.0
    decisions: dict[str, dict[str, str]] = {}
    selected: list[Section] = []
    skipped_statements: list[str] = []
    seen_hashes: dict[str, str] = {}

    for section in source.sections:
        score = scores.get(section.section_id, 0.0) / top
        duplicate_of = seen_hashes.get(section.content_hash) if section.content_hash else None
        if duplicate_of:
            reason = f"duplicate of section {duplicate_of}"
            for item in grouped.get(section.section_id, []):
                item.required = False
                item.coverage_status = "not_applicable"
                item.omission_reason = reason
            decisions[section.section_id] = {
                "decision": "merged_with_other_section",
                "reason": reason,
                "value_score": f"{score:.3f}",
            }
            continue
        if section.content_hash:
            seen_hashes[section.content_hash] = section.title
        if not grouped.get(section.section_id):
            decisions[section.section_id] = {
                "decision": "skipped",
                "reason": "section has no required item",
                "value_score": "0.000",
            }
            continue
        if score >= settings.book_merge_threshold:
            decision = "selected"
            reason = "high value: carries required ideas"
            selected.append(section)
        elif score >= settings.book_skip_threshold:
            decision = "merged_with_other_section"
            reason = "medium value: folded into the neighboring episode"
            selected.append(section)
        else:
            decision = "skipped"
            reason = "low value: repeats or adds no required idea"
            for item in grouped.get(section.section_id, []):
                item.required = False
                item.coverage_status = "not_applicable"
                item.omission_reason = reason
                skipped_statements.append(item.statement)
        decisions[section.section_id] = {
            "decision": decision,
            "reason": reason,
            "value_score": f"{score:.3f}",
        }

    if not selected:
        raise ContentError("book charter selected no section; check the value thresholds")

    high = [item.statement for item in items if item.importance == "high" and item.required]
    definitions = [item.statement for item in items if item.category == "definition" and item.required][:12]
    central = high[0] if high else source.title
    charter = BookCharter(
        book_id=stable_id("BOOK", source.source_id, source.content_hash),
        title=source.title,
        central_problem=central[:600],
        promise=f"A guided series through {source.title}.",
        audience=source.metadata.get("audience", "general listeners"),
        prerequisite="No prior knowledge of the book.",
        theses=high[:10],
        key_concepts=[{"statement": text[:300]} for text in definitions],
        must_cover=[item.item_id for item in items if item.required and item.importance == "high"],
        can_skip=skipped_statements[:40],
        forbidden_to_introduce=_forbidden_terms(source, decisions),
        tone=source.metadata.get("tone", ""),
        valuable_sections=[section.section_id for section in selected],
        low_value_sections=[
            section.section_id
            for section in source.sections
            if decisions[section.section_id]["decision"] == "skipped"
        ],
        section_decisions=decisions,
    )
    return charter, decisions


def empty_memory(series_id: str) -> SeriesMemory:
    return SeriesMemory(series_id=series_id)


def update_memory(
    memory: SeriesMemory,
    *,
    plan: EpisodePlan,
    segments: list[ScriptSegment],
    covered_sections: list[str],
    introduced_terms: list[str],
    source_hash: str,
) -> SeriesMemory:
    """Record what the episode covered so the next one does not repeat it."""
    covered = list(memory.covered_sections)
    for section_id in covered_sections:
        if section_id not in covered:
            covered.append(section_id)
    terms = list(memory.introduced_terms)
    for term in introduced_terms:
        if term not in terms:
            terms.append(term)
    no_repeat = list(memory.no_repeat)
    for segment in segments:
        text = segment.text.strip()
        if text and text not in no_repeat:
            no_repeat.append(text)
    # A loop that this episode picked up is resolved here; the next title is the
    # loop this episode leaves open.
    resolved = list(memory.resolved_loops)
    for loop in plan.open_loops_in:
        if loop not in resolved:
            resolved.append(loop)
    open_loops = [loop for loop in memory.open_loops if loop not in plan.open_loops_in]
    open_loops.extend(loop for loop in plan.open_loops_out if loop not in open_loops)
    return replace(
        memory,
        covered_sections=covered,
        introduced_terms=terms,
        open_loops=open_loops,
        resolved_loops=resolved,
        no_repeat=no_repeat[-400:],
        neighbor_context={**memory.neighbor_context, plan.episode_id: plan.recap_focus},
        recap_focus=plan.recap_focus,
        teaser_goal=plan.teaser_goal,
        episodes=memory.episodes
        + [
            {
                "episode_id": plan.episode_id,
                "title": plan.title,
                "section_ids": list(plan.section_ids),
                "covered_sections": list(covered_sections),
                "script_hash": sha256_text(" ".join(segment.text for segment in segments)),
                "source_hash": source_hash,
            }
        ],
    )
