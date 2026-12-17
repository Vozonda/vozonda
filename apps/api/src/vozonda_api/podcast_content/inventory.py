"""Deterministic content inventory (PHASE 9).

The inventory is the coverage contract of Full Content: every important claim,
number, example, definition, step, limitation and conclusion becomes an item
with a stable id and a link back to its section and chunk. The heuristic pass
needs no model and no network, so tests and offline runs are deterministic.
"""

from __future__ import annotations

import re

from .ids import normalize_text, sha256_text, stable_id
from .models import Chunk, CoverageItem, Section, SourceDocument

_SENTENCE = re.compile(r"(?<=[.!?؟。])\s+|\n+")
_DIGIT = re.compile(r"[0-9\u06F0-\u06F9]")
_EXAMPLE = re.compile(
    r"\b(for example|for instance|e\.g\.|such as|مثال|برای نمونه|نمونه)\b", re.IGNORECASE
)
_DEFINITION = re.compile(
    r"\b(is defined as|refers to|means|definition|یعنی|تعریف|به معنی)\b", re.IGNORECASE
)
_STEP = re.compile(
    r"^(?:\d+[.)]|[-*+])\s+|(\bfirst\b|\bthen\b|\bnext\b|\bfinally\b|مرحله|سپس|در نهایت)",
    re.IGNORECASE,
)
_LIMIT = re.compile(
    r"\b(however|but|limitation|caveat|exception|unless|اما|ولی|محدودیت|استثنا|مگر)\b",
    re.IGNORECASE,
)
_CONCLUSION = re.compile(
    r"\b(in conclusion|therefore|thus|in summary|نتیجه|بنابراین|خلاصه)\b", re.IGNORECASE
)
_IMPORTANT = re.compile(r"\b(important|key|critical|مهم|کلیدی|اصلی)\b", re.IGNORECASE)
_WORD = re.compile(r"[\w\u0600-\u06FF]{4,}")


def _sentences(text: str) -> list[str]:
    return [part.strip() for part in _SENTENCE.split(text or "") if part.strip()]


def _category(sentence: str) -> str:
    if _DEFINITION.search(sentence):
        return "definition"
    if _EXAMPLE.search(sentence):
        return "example"
    if _STEP.search(sentence):
        return "step"
    if _CONCLUSION.search(sentence):
        return "conclusion"
    if _LIMIT.search(sentence):
        return "limitation"
    if _DIGIT.search(sentence):
        return "stat"
    return "claim"


def _importance(sentence: str, category: str) -> str:
    if category in ("stat", "conclusion") or _IMPORTANT.search(sentence):
        return "high"
    if len(sentence) >= 140:
        return "high"
    if category in ("example", "step", "definition"):
        return "medium"
    if len(sentence) < 45:
        return "low"
    return "medium"


def _keywords(sentence: str, limit: int = 5) -> list[str]:
    seen: list[str] = []
    for word in _WORD.findall(sentence):
        key = word.lower()
        if key not in seen:
            seen.append(key)
        if len(seen) >= limit:
            break
    return seen


def _chunk_for(section: Section, chunks: list[Chunk], sentence: str) -> str | None:
    needle = normalize_text(sentence)[:60]
    if not needle:
        return None
    for chunk in chunks:
        if chunk.section_id == section.section_id and needle in normalize_text(chunk.text):
            return chunk.chunk_id
    for chunk in chunks:
        if chunk.section_id == section.section_id:
            return chunk.chunk_id
    return None


def build_inventory(
    source: SourceDocument,
    *,
    max_items_per_section: int = 24,
) -> list[CoverageItem]:
    """Build a coverage item for each meaningful sentence of the source."""
    items: list[CoverageItem] = []
    seen: set[str] = set()

    for section in source.sections:
        section_items = 0
        for sentence in _sentences(section.body):
            clean = normalize_text(sentence)
            if len(clean) < 12:
                continue
            fingerprint = sha256_text(clean)
            if fingerprint in seen:
                continue
            seen.add(fingerprint)
            category = _category(clean)
            if len(clean) < 45 and category == "claim":
                continue
            if section_items >= max_items_per_section:
                break
            chunk_id = _chunk_for(section, source.chunks, clean)
            items.append(
                CoverageItem(
                    item_id=stable_id("COV", source.source_id, section.section_id, fingerprint),
                    source_id=source.source_id,
                    section_id=section.section_id,
                    chunk_id=chunk_id,
                    category=category,
                    importance=_importance(clean, category),
                    statement=clean,
                    evidence={
                        "section_id": section.section_id,
                        "chunk_id": chunk_id,
                        "heading_path": list(section.heading_path),
                        "quote": clean[:400],
                    },
                    required=True,
                    keywords=_keywords(clean),
                )
            )
            section_items += 1
    return items
