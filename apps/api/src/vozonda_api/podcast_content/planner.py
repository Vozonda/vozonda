"""Episode planning for the two modes (PHASE 10 and PHASE 11).

Full Content never drops a required item to fit the episode count: when the
content does not fit, the planner makes more episodes up to the configured
maximum and fails loudly instead of summarizing. Book Adaptation plans only
the sections the charter selected.
"""

from __future__ import annotations

from .errors import ContentError
from .ids import stable_id
from .models import BookCharter, CoverageItem, EpisodePlan, GlobalPlan, Section, SourceDocument


def _item_words(item: CoverageItem) -> int:
    return max(24, int(len(item.statement.split()) * 1.35) + 16)


def _episode_id(source_id: str, mode: str, index: int) -> str:
    return stable_id("EP", source_id, mode, str(index), width=8)


def _new_plan(
    *, source_id: str, mode: str, index: int, title: str, goal: str, target_words: int
) -> EpisodePlan:
    return EpisodePlan(
        episode_id=_episode_id(source_id, mode, index),
        title=title,
        order_index=index,
        goal=goal,
        target_words=target_words,
    )


def plan_full_content(
    items: list[CoverageItem],
    *,
    sections: list[Section],
    source_id: str,
    target_minutes: float,
    words_per_minute: int,
    max_episodes: int,
    speaker_mode: str = "single",
    language: str = "en",
) -> list[EpisodePlan]:
    """Assign every required item to an episode, in source order."""
    capacity = max(120, int(target_minutes * words_per_minute))
    required = [item for item in items if item.required]
    if not required:
        raise ContentError("content inventory has no required items")

    section_titles = {section.section_id: section.title for section in sections}
    plans: list[EpisodePlan] = []
    plan = _new_plan(
        source_id=source_id,
        mode="full",
        index=0,
        title="Episode 1",
        goal="Cover the source from the start.",
        target_words=capacity,
    )
    used = 0
    for item in required:
        need = _item_words(item)
        if plan.coverage_item_ids and used + need > capacity:
            plans.append(plan)
            index = len(plans)
            plan = _new_plan(
                source_id=source_id,
                mode="full",
                index=index,
                title=f"Episode {index + 1}",
                goal=f"Continue the source after {section_titles.get(item.section_id, 'the previous part')}.",
                target_words=capacity,
            )
            used = 0
        plan.coverage_item_ids.append(item.item_id)
        if item.section_id not in plan.section_ids:
            plan.section_ids.append(item.section_id)
        for keyword in item.keywords[:3]:
            if keyword not in plan.required_terms:
                plan.required_terms.append(keyword)
        item.planned_episode_id = plan.episode_id
        used += need
    plans.append(plan)

    if len(plans) > max_episodes:
        raise ContentError(
            f"source needs {len(plans)} episodes at the current target length, "
            f"above the configured maximum of {max_episodes}; raise "
            "VOZONDA_CONTENT_MAX_EPISODES or VOZONDA_CONTENT_TARGET_MINUTES"
        )
    for index, plan in enumerate(plans):
        plan.title = _episode_title(plan, section_titles, index, language)
    _link_open_loops(plans)
    return plans


def _episode_title(
    plan: EpisodePlan, section_titles: dict[str, str], index: int, language: str = "en"
) -> str:
    """Name the episode after its first chapter, and localize the part marker.

    The title is spoken in the intro, so it follows the script language instead
    of mixing an English ``part 2`` into a Persian episode.
    """
    first = section_titles.get(plan.section_ids[0]) if plan.section_ids else ""
    persian = (language or "").lower().startswith("fa")
    if not first:
        return f"قسمت {index + 1}" if persian else f"Episode {index + 1}"
    if index == 0:
        return first
    return f"{first} (بخش {index + 1})" if persian else f"{first} (part {index + 1})"


def plan_book_episodes(
    *,
    selected_sections: list[Section],
    items: list[CoverageItem],
    source_id: str,
    target_minutes: float,
    words_per_minute: int,
    max_episodes: int,
) -> list[EpisodePlan]:
    """Group selected chapters into episodes; every must-cover item is assigned."""
    capacity = max(120, int(target_minutes * words_per_minute))
    by_section: dict[str, list[CoverageItem]] = {}
    for item in items:
        if item.required and item.coverage_status != "not_applicable":
            by_section.setdefault(item.section_id, []).append(item)

    plans: list[EpisodePlan] = []
    plan = _new_plan(
        source_id=source_id,
        mode="book",
        index=0,
        title="Episode 1",
        goal="Open the book's central argument.",
        target_words=capacity,
    )
    used = 0
    for section in selected_sections:
        section_items = by_section.get(section.section_id, [])
        if not section_items:
            continue
        need = sum(_item_words(item) for item in section_items)
        if plan.coverage_item_ids and used + need > capacity:
            plans.append(plan)
            index = len(plans)
            plan = _new_plan(
                source_id=source_id,
                mode="book",
                index=index,
                title=f"Episode {index + 1}",
                goal=f"Continue with {section.title}.",
                target_words=capacity,
            )
            used = 0
        plan.section_ids.append(section.section_id)
        for item in section_items:
            plan.coverage_item_ids.append(item.item_id)
            item.planned_episode_id = plan.episode_id
        used += need
    if plan.coverage_item_ids:
        plans.append(plan)
    if not plans:
        raise ContentError("book charter selected no section with required material")
    if len(plans) > max_episodes:
        raise ContentError(
            f"book needs {len(plans)} episodes, above the configured maximum of {max_episodes}"
        )
    for index, plan in enumerate(plans):
        titles = [s.title for s in selected_sections if s.section_id in plan.section_ids]
        plan.title = titles[0] if titles else f"Episode {index + 1}"
        if index + 1 < len(plans):
            plan.teaser_goal = plans[index + 1].title
        if index > 0:
            plan.recap_focus = plans[index - 1].title
    _link_open_loops(plans)
    return plans


def _link_open_loops(plans: list[EpisodePlan]) -> None:
    """Each episode closes the loop it opened and opens the next one."""
    pending: list[str] = []
    for index, plan in enumerate(plans):
        plan.open_loops_in = list(pending)
        pending = [plans[index + 1].title] if index + 1 < len(plans) else []
        plan.open_loops_out = list(pending)


def build_global_plan(
    plans: list[EpisodePlan],
    *,
    source: SourceDocument,
    mode: str = "full",
    charter: BookCharter | None = None,
) -> GlobalPlan:
    """The series arc above the per-episode plans.

    It records the order, the role of each episode, the section decisions in
    order and which sections the charter dropped. A later episode can be
    rewritten without losing the reason the series exists in this shape.
    """
    decisions = charter.section_decisions if charter else {}
    dropped = [
        section_id
        for section_id, decision in decisions.items()
        if decision.get("decision") in ("skipped", "deferred")
    ]
    merged = [
        section_id
        for section_id, decision in decisions.items()
        if decision.get("decision") == "merged_with_other_section"
    ]
    arc: list[dict] = []
    for index, plan in enumerate(plans):
        if index == 0:
            role = "opening"
        elif index == len(plans) - 1:
            role = "closing"
        else:
            role = "body"
        arc.append(
            {
                "episode_id": plan.episode_id,
                "title": plan.title,
                "order_index": plan.order_index,
                "role": role,
                "section_ids": list(plan.section_ids),
                "open_loops_in": list(plan.open_loops_in),
                "open_loops_out": list(plan.open_loops_out),
                "recap_focus": plan.recap_focus,
                "teaser_goal": plan.teaser_goal,
            }
        )
    series_id = (
        charter.book_id
        if charter is not None
        else stable_id("SERIES", source.source_id, mode)
    )
    return GlobalPlan(
        series_id=series_id,
        title=source.title,
        mode=mode,
        episode_order=[plan.episode_id for plan in plans],
        arc=arc,
        dropped_sections=dropped,
        merged_sections=merged,
        decision_order=list(decisions.keys()),
    )
