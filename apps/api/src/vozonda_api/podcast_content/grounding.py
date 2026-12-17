"""Grounding guard for names, relationships and conclusions (PHASE 10).

The coverage guard already compares numbers. This guard covers the other three
things a writer invents:

* a **name** that never appears in the source (a person, company or place);
* a **relationship** that needs a name or an entity the source does not have;
* a **conclusion** stated with a causal connective (because, therefore,
  proves, since) whose content is not in the source.

The checks are deterministic and conservative: quoted source sentences pass,
and a sentence is only reported when most of its content words are absent from
the source. A finding fails the run, because a listener cannot tell an invented
name from a real one.
"""

from __future__ import annotations

import re

from .ids import normalize_text
from .models import ScriptSegment

_SENTENCE_SPLIT = re.compile(r"(?<=[.!?؟])\s+|\n+")
_LATIN_WORD = re.compile(r"[A-Za-z][A-Za-z'\-]{1,}")
_WORD = re.compile(r"[\w\u0600-\u06FF]+")
_CAUSAL = re.compile(
    r"\b(because|therefore|thus|hence|since|proves?|proved|shows? that|"
    r"means that|as a result|leads? to|causes?|caused|due to)\b"
    r"|(چون|بنابراین|در نتیجه|نشان می‌دهد|ثابت می‌کند|باعث|منجر به|زیرا)",
    re.IGNORECASE,
)
_STOP = {
    "the", "and", "for", "that", "this", "with", "from", "are", "was", "were",
    "has", "have", "had", "not", "but", "you", "your", "they", "their", "its",
    "into", "about", "which", "when", "what", "will", "would", "can", "could",
    "also", "more", "than", "then", "there", "here", "these", "those", "been",
    "being", "does", "did", "one", "two", "our", "his", "her", "him", "she",
    "he", "it", "we", "them", "all", "any", "some", "such", "very",
    "است", "این", "آن", "که", "را", "با", "از", "برای", "به", "در", "و", "یا",
    "یک", "هم", "اما", "تا", "بر", "می", "شود", "شده", "های", "ها", "بود",
    "کرد", "کند", "شود.", "نیز", "چون", "زیرا", "بنابراین", "نتیجه",
}
_MIN_CLAIM_WORDS = 3
_MAX_FINDINGS = 20


def _sentences(text: str) -> list[str]:
    return [part.strip() for part in _SENTENCE_SPLIT.split(text or "") if part.strip()]


def _content_words(text: str) -> set[str]:
    return {
        word.lower()
        for word in _WORD.findall(text or "")
        if len(word) >= 4 and word.lower() not in _STOP
    }


def unsupported_names(
    source_text: str,
    script_text: str,
    *,
    allowed: set[str] | None = None,
) -> list[str]:
    """Capitalised words in the script that the source never mentions.

    Sentence-initial words are skipped: a sentence may legitimately start with
    a common capitalised word. Only tokens after the first word are considered.
    """
    source_lower = {word.lower() for word in _LATIN_WORD.findall(source_text or "")}
    allow: set[str] = set()
    for name in allowed or set():
        allow.add(name.lower())
        allow.update(word.lower() for word in _LATIN_WORD.findall(name))
    found: list[str] = []
    for sentence in _sentences(script_text):
        words = _LATIN_WORD.findall(sentence)
        for word in words[1:]:
            if len(word) < 3 or not word[0].isupper():
                continue
            lowered = word.lower()
            if lowered in source_lower or lowered in allow:
                continue
            if word not in found:
                found.append(word)
    return found[:_MAX_FINDINGS]


def ungrounded_claims(
    source_text: str,
    script_text: str,
    *,
    allowed: set[str] | None = None,
) -> list[str]:
    """Causal sentences whose content words are mostly absent from the source."""
    source_words = _content_words(source_text)
    source_normalized = normalize_text(source_text or "").lower()
    allow: set[str] = set()
    for name in allowed or set():
        allow.add(name.lower())
        allow.update(word.lower() for word in _WORD.findall(name))
    source_words |= allow
    findings: list[str] = []
    for sentence in _sentences(script_text):
        if not _CAUSAL.search(sentence):
            continue
        if normalize_text(sentence).lower() in source_normalized:
            continue
        words = _content_words(sentence)
        if len(words) < _MIN_CLAIM_WORDS:
            continue
        present = len(words & source_words)
        if present / len(words) < 0.5:
            findings.append(sentence[:220])
    return findings[:_MAX_FINDINGS]


def audit_grounding(
    segments: list[ScriptSegment],
    source_text: str,
    *,
    allowed: set[str] | None = None,
) -> dict:
    """Names, relationships and causal conclusions, checked against the source."""
    script_text = " ".join(segment.text for segment in segments)
    names = unsupported_names(source_text, script_text, allowed=allowed)
    claims = ungrounded_claims(source_text, script_text, allowed=allowed)
    return {
        "unsupported_names": names,
        "ungrounded_claims": claims,
        "ok": not names and not claims,
    }
