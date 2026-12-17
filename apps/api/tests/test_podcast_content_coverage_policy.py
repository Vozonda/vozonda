"""Deterministic coverage thresholds, numeric grounding and bounded repair."""

from dataclasses import replace

import pytest

from vozonda_api.podcast_content import coverage
from vozonda_api.podcast_content.config import load_settings
from vozonda_api.podcast_content.coverage import audit_coverage, number_violations
from vozonda_api.podcast_content.models import CoverageItem, EpisodePlan, ScriptSegment
from vozonda_api.podcast_content.scriptwriter import revise_for_coverage


def _item(item_id="claim", *, required=True, statement="Alpha beta gamma delta."):
    return CoverageItem(
        item_id=item_id,
        source_id="source",
        section_id="section",
        category="claim",
        importance="high",
        statement=statement,
        keywords=["alpha", "beta", "gamma", "delta"],
        required=required,
    )


def _segments(*texts):
    return [ScriptSegment(speaker="solo", text=text, episode_id="episode") for text in texts]


@pytest.mark.parametrize("label", ["part 2", "part2", "EPISODE 2", "episode2", "بخش ۲", "قسمت ٢"])
def test_only_explicit_allowed_production_labels_are_exempt(label):
    segments = _segments(f"Welcome to {label}.")
    assert audit_coverage(segments, [], source_text="").number_violations
    assert audit_coverage(segments, [], source_text="", allowed_numbers={"2"}).ok


@pytest.mark.parametrize("text", [
    "Revenue grew 2 percent.",
    "The year was 2.",
    "There were 2 episodes.",
    "counterpart2", "subepisode2", "particular 2", "بخشی ۲", "قسمتی ٢",
    "part 2.5", "part2/3", "episode 2:30", "episode 2nd",
])
def test_allowed_episode_value_does_not_exempt_statistics_or_other_numbers(text):
    expected = number_violations("", text)
    assert expected
    assert audit_coverage(
        _segments(text), [], source_text="", allowed_numbers={"2", "2.5", "2/3", "2:30"}
    ).number_violations == expected


@pytest.mark.parametrize("texts", [
    ("This is part2. Revenue grew ۲ percent.",),
    ("Revenue grew ۲ percent. This is part2.",),
    ("This is part2.", "Revenue grew ۲ percent."),
])
def test_exemption_is_per_occurrence_not_per_numeric_value(texts):
    report = audit_coverage(_segments(*texts), [], source_text="", allowed_numbers={"٢"})
    assert report.number_violations == ["۲"]
    assert not report.ok


def test_labels_do_not_span_unrelated_segments():
    report = audit_coverage(
        _segments("We close this episode", "2 percent growth."),
        [], source_text="", allowed_numbers={"2"},
    )
    assert report.number_violations == ["2"]


@pytest.mark.parametrize("source_digits", ["2024", "۲۰۲۴", "٢٠٢٤"])
@pytest.mark.parametrize("script_digits", ["2024", "۲۰۲۴", "٢٠٢٤"])
def test_number_identity_is_independent_of_digit_alphabet(source_digits, script_digits):
    assert number_violations(f"Year {source_digits}.", f"Year {script_digits}.") == []


def test_violations_preserve_first_original_spelling_and_numeric_separators():
    assert number_violations("18.5", "۱۸.۵ ٢.٥ 2.5 ۲.۵ ٩٧ 97 ۹۷") == ["٢.٥", "٩٧"]
    assert number_violations("2024", "٢٠٢٥ ۲۰۲۵ 2025") == ["٢٠٢٥"]


@pytest.mark.parametrize("allowed", [{"2"}, {"۲"}, {"٢"}])
def test_allowed_number_identity_is_independent_of_digit_alphabet(allowed):
    assert audit_coverage(
        _segments("part2. بخش ۲. قسمت ٢."), [], source_text="", allowed_numbers=allowed,
    ).number_violations == []


def test_numeric_coverage_keywords_use_the_same_digit_identity():
    item = _item(statement="Demand rose in ۲۰۲۴.")
    item.keywords = ["demand", "۲۰۲۴"]
    report = audit_coverage(_segments("Demand rose in ٢٠٢٤."), [item], source_text=item.statement)
    assert report.ok
    assert item.coverage_status == "covered"


def test_partial_required_items_do_not_pass_the_default_policy():
    item = _item()
    report = audit_coverage(_segments("Alpha beta."), [item], source_text=item.statement)
    assert report.partial_items == [item.item_id]
    assert report.missed == 0
    assert report.covered == 0
    assert report.ratio == 0
    assert item.coverage_status == "partially_covered"
    assert not report.ok
    assert report.to_dict()["ok"] is False


@pytest.mark.parametrize(("partial", "full", "status"), [
    (0.5, 0.999, "partially_covered"),
    (0.5, 0.75, "covered"),
    (0.8, 1.0, "missed"),
    (0.75, 1.0, "partially_covered"),
    (0.75, 0.75, "covered"),
    (0.0, 1.0, "partially_covered"),
])
def test_configurable_thresholds_and_inclusive_boundaries(partial, full, status):
    item = _item()
    report = audit_coverage(
        _segments("Alpha beta gamma."), [item], source_text=item.statement,
        partial_threshold=partial, full_threshold=full,
    )
    assert item.coverage_status == status
    assert report.ok is (status == "covered")


@pytest.mark.parametrize(("partial", "full"), [
    (-0.1, 0.999), (0.5, 1.1), (0.8, 0.7), (1.1, 1.0), (0.0, -0.1),
    (float("nan"), 1.0), (0.5, float("nan")),
    (float("-inf"), 1.0), (0.5, float("inf")),
])
def test_invalid_thresholds_fail_before_mutating_items(partial, full):
    item = _item()
    with pytest.raises(ValueError, match="thresholds"):
        audit_coverage(
            _segments(item.statement), [item], source_text=item.statement,
            partial_threshold=partial, full_threshold=full,
        )
    assert item.coverage_status == "pending"


def test_optional_items_do_not_block_coverage():
    item = _item(required=False)
    report = audit_coverage([], [item], source_text=item.statement)
    assert report.total_required == 0
    assert report.ratio == 1.0
    assert report.ok


def test_revision_repairs_partial_and_missed_items_and_forwards_policy(tmp_path, monkeypatch):
    partial = _item()
    missed = _item("missing", statement="Epsilon zeta eta theta.")
    missed.keywords = ["epsilon", "zeta", "eta", "theta"]
    other = _item("other", statement="Other episode only.")
    other.keywords = ["other", "only"]
    items = [partial, missed, other]
    plan = EpisodePlan(
        episode_id="episode", title="part2", order_index=1,
        coverage_item_ids=[partial.item_id, missed.item_id],
    )
    source = f"{partial.statement} {missed.statement} {other.statement}"
    segments = _segments("Welcome to part2. Alpha beta.")
    policy = {"source_text": source, "partial_threshold": 0.4, "full_threshold": 0.75,
              "allowed_numbers": {"۲"}}
    report = audit_coverage(segments, items[:2], **policy)
    assert report.partial_items == [partial.item_id]
    assert report.missed_items == [missed.item_id]
    calls = []

    def recording_audit(segments, items, **kwargs):
        calls.append(kwargs)
        return audit_coverage(segments, items, **kwargs)

    monkeypatch.setattr(coverage, "audit_coverage", recording_audit)
    settings = replace(load_settings(), speaker_mode="single")
    revised, after = revise_for_coverage(segments, report, items, plan, settings, **policy)
    assert calls == [policy]
    assert len(segments) == 1
    assert len(revised) == 3
    assert {segment.text for segment in revised[1:]} == {partial.statement, missed.statement}
    assert all(segment.episode_id == plan.episode_id for segment in revised)
    assert after.total_required == 2
    assert after.covered == 2
    assert after.partial == after.missed == 0
    assert after.number_violations == []
    assert after.ok
    assert other.coverage_status == "pending"


def test_revision_does_not_launder_a_statistic_equal_to_episode_number():
    item = _item()
    segments = _segments("This is part2. Alpha beta. Revenue rose ۲ percent.")
    policy = {"source_text": item.statement, "allowed_numbers": {"2"}}
    report = audit_coverage(segments, [item], **policy)
    plan = EpisodePlan(episode_id="episode", title="part2", order_index=1,
                       coverage_item_ids=[item.item_id])
    revised, after = revise_for_coverage(segments, report, [item], plan, load_settings(), **policy)
    assert len(revised) == 2
    assert after.covered == 1
    assert after.number_violations == ["۲"]
    assert not after.ok


def test_revision_zero_rounds_preserves_partial_report():
    item = _item()
    segments = _segments("Alpha beta.")
    report = audit_coverage(segments, [item], source_text=item.statement)
    plan = EpisodePlan(episode_id="episode", title="Overview", order_index=0,
                       coverage_item_ids=[item.item_id])
    revised, after = revise_for_coverage(
        segments, report, [item], plan, load_settings(), source_text=item.statement, max_rounds=0,
    )
    assert revised == segments
    assert after is report
    assert not after.ok
