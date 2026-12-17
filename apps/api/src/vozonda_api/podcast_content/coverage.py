"""Coverage audit and hallucination guard (PHASE 10).

The auditor checks the script item by item. A required item is only covered
when its key terms appear in the script. The guard re-checks every number in
the script against the source, so a rewritten date or statistic fails the run
instead of passing as a successful episode.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .ids import normalize_text
from .models import BookCharter, CoverageItem, ScriptSegment

# A number with optional inner separators; a trailing sentence period is not part of it.
_DIGITS = "0-9\u0660-\u0669\u06F0-\u06F9"
_NUMBER = re.compile(rf"[{_DIGITS}]+(?:[.,:/][{_DIGITS}]+)*")
_PRODUCTION_LABEL = re.compile(
    rf"(?<!\w)(?:part|episode|بخش|قسمت)[ \t]*(?P<number>[{_DIGITS}]+)(?!\w)",
    re.IGNORECASE,
)
_DIGIT_IDENTITY = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")
_WORD = re.compile(r"[\w\u0600-\u06FF]+")
_STOP = {
    "the", "and", "for", "that", "this", "with", "from", "are", "was", "were",
    "has", "have", "not", "but", "you", "your", "they", "their", "its", "into",
    "about", "which", "when", "what", "will", "can", "also", "more", "than",
    "است", "این", "آن", "که", "را", "با", "از", "برای", "به", "در", "و", "یا",
    "یک", "هم", "اما", "تا", "بر", "می", "شود", "شده", "های", "ها", "است.",
}


def _terms(text: str) -> set[str]:
    return {
        word.lower()
        for word in _WORD.findall(text or "")
        if len(word) >= 3 and word.lower() not in _STOP
    }


def text_coverage(item: CoverageItem, script_text: str) -> float:
    """Share of the item's key terms that appear in the script."""
    key = {
        word.lower().translate(_DIGIT_IDENTITY)
        for word in (set(item.keywords) or set(list(_terms(item.statement))[:6]))
    }
    if not key:
        return 0.0
    # Keywords were chosen from the statement and may include a short function
    # word; match them against every script word, not the stopword-filtered set.
    present = {word.lower().translate(_DIGIT_IDENTITY) for word in _WORD.findall(script_text or "")}
    return len(key & present) / len(key)


@dataclass
class CoverageReport:
    total_required: int = 0
    covered: int = 0
    partial: int = 0
    missed: int = 0
    missed_items: list[str] = field(default_factory=list)
    partial_items: list[str] = field(default_factory=list)
    locations: dict[str, list[int]] = field(default_factory=dict)
    number_violations: list[str] = field(default_factory=list)

    @property
    def ratio(self) -> float:
        if not self.total_required:
            return 1.0
        return self.covered / self.total_required

    @property
    def ok(self) -> bool:
        return self.missed == 0 and self.partial == 0 and not self.number_violations

    def to_dict(self) -> dict:
        return {
            "total_required": self.total_required,
            "covered": self.covered,
            "partial": self.partial,
            "missed": self.missed,
            "ratio": round(self.ratio, 4),
            "missed_items": list(self.missed_items),
            "partial_items": list(self.partial_items),
            "locations": self.locations,
            "number_violations": list(self.number_violations),
            "ok": self.ok,
        }


def audit_coverage(
    segments: list[ScriptSegment],
    items: list[CoverageItem],
    *,
    source_text: str,
    partial_threshold: float = 0.5,
    full_threshold: float = 0.999,
    allowed_numbers: set[str] | None = None,
) -> CoverageReport:
    """Update item statuses and return a location-aware coverage report.

    ``allowed_numbers`` covers production metadata the script legitimately
    says aloud, only immediately after ``part``, ``episode``, ``بخش`` or
    ``قسمت`` (including ``part2``). The same value elsewhere is still audited.
    Thresholds must satisfy ``0 <= partial_threshold <= full_threshold <= 1``.
    """
    if not 0 <= partial_threshold <= full_threshold <= 1:
        raise ValueError("thresholds must satisfy 0 <= partial_threshold <= full_threshold <= 1")
    raw_script = "\n".join(seg.text for seg in segments)
    script_text = normalize_text(raw_script)
    report = CoverageReport()
    for item in items:
        if not item.required:
            continue
        report.total_required += 1
        ratio = text_coverage(item, script_text)
        if ratio >= full_threshold:
            item.coverage_status = "covered"
            report.covered += 1
        elif ratio >= partial_threshold:
            item.coverage_status = "partially_covered"
            report.partial += 1
            report.partial_items.append(item.item_id)
        else:
            item.coverage_status = "missed"
            report.missed += 1
            report.missed_items.append(item.item_id)
        item.covered_by_segment_ids = [
            str(idx) for idx, seg in enumerate(segments) if item.item_id in seg.coverage_item_ids
        ]
        if item.coverage_status != "missed":
            report.locations[item.item_id] = [
                int(v) for v in item.covered_by_segment_ids if str(v).isdigit()
            ]

    report.number_violations = _number_violations(source_text, raw_script, allowed_numbers)
    return report


def number_violations(source_text: str, script_text: str) -> list[str]:
    """Unsupported numbers, deduplicated by digit identity in original spelling."""
    return _number_violations(source_text, script_text)


def _number_violations(
    source_text: str,
    script_text: str,
    allowed_numbers: set[str] | None = None,
) -> list[str]:
    source_numbers = {n.translate(_DIGIT_IDENTITY) for n in _NUMBER.findall(source_text or "")}
    allowed = {str(n).strip().translate(_DIGIT_IDENTITY) for n in (allowed_numbers or ())}
    label_spans = {
        match.span("number")
        for match in _PRODUCTION_LABEL.finditer(script_text or "")
        if match.group("number").translate(_DIGIT_IDENTITY) in allowed
    }
    bad: list[str] = []
    seen: set[str] = set()
    for match in _NUMBER.finditer(script_text or ""):
        number = match.group()
        identity = number.translate(_DIGIT_IDENTITY)
        if identity not in source_numbers and identity not in seen and match.span() not in label_spans:
            bad.append(number)
            seen.add(identity)
    return bad


def missing_item_ids(report: CoverageReport) -> list[str]:
    return list(report.missed_items)


def audit_charter(
    segments: list[ScriptSegment],
    charter: BookCharter,
    items: list[CoverageItem],
) -> dict[str, list[str]]:
    """Check the script against the book charter, not only the inventory."""
    script = normalize_text(" ".join(seg.text for seg in segments))
    by_id = {item.item_id: item for item in items}
    missing = [
        item_id
        for item_id in charter.must_cover
        if item_id in by_id and text_coverage(by_id[item_id], script) < 0.5
    ]
    lowered = script.lower()
    forbidden = [
        term
        for term in charter.forbidden_to_introduce
        if term.strip() and normalize_text(term).lower() in lowered
    ]
    return {"missing_must_cover": missing, "forbidden_present": forbidden}
