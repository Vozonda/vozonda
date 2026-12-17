"""Text preparation for speech synthesis.

The TTS engine reads digits badly and gives flat prosody to a sentence with no
final punctuation. This module turns numbers into spoken words and makes sure
every utterance ends with a stop, so the voice reads a full sentence instead of
a fragment.
"""

from __future__ import annotations

import re

_FA_DIGITS = "۰۱۲۳۴۵۶۷۸۹"
_AR_DIGITS = "٠١٢٣٤٥٦٧٨٩"
_ONES = ["", "یک", "دو", "سه", "چهار", "پنج", "شش", "هفت", "هشت", "نه"]
_TEENS = [
    "ده",
    "یازده",
    "دوازده",
    "سیزده",
    "چهارده",
    "پانزده",
    "شانزده",
    "هفده",
    "هجده",
    "نوزده",
]
_TENS = ["", "", "بیست", "سی", "چهل", "پنجاه", "شصت", "هفتاد", "هشتاد", "نود"]
_HUNDREDS = [
    "",
    "صد",
    "دویست",
    "سیصد",
    "چهارصد",
    "پانصد",
    "ششصد",
    "هفتصد",
    "هشتصد",
    "نهصد",
]
_SCALES = ["", "هزار", "میلیون", "میلیارد", "تریلیون"]

_STOPS = ".!?؟…:؛"


def _below_thousand(value: int) -> str:
    parts: list[str] = []
    hundreds, rest = divmod(value, 100)
    if hundreds:
        parts.append(_HUNDREDS[hundreds])
    if 10 <= rest < 20:
        parts.append(_TEENS[rest - 10])
    else:
        tens, ones = divmod(rest, 10)
        if tens:
            parts.append(_TENS[tens])
        if ones:
            parts.append(_ONES[ones])
    return " و ".join(parts)


def fa_number(value: int) -> str:
    """Spell a non-negative integer in Persian words."""
    if value == 0:
        return "صفر"
    if value < 0:
        return "منفی " + fa_number(-value)
    groups: list[str] = []
    scale = 0
    while value:
        value, chunk = divmod(value, 1000)
        if chunk:
            words = _below_thousand(chunk)
            if scale:
                # "هزار" is spoken, not "یک هزار".
                words = _SCALES[scale] if chunk == 1 else f"{words} {_SCALES[scale]}"
            groups.append(words)
        scale += 1
    return " و ".join(reversed(groups))


def _ascii_digits(text: str) -> str:
    table = {ord(ch): str(i) for i, ch in enumerate(_FA_DIGITS)}
    table.update({ord(ch): str(i) for i, ch in enumerate(_AR_DIGITS)})
    return text.translate(table)


def normalize_for_tts(text: str, language: str = "fa") -> str:
    """Make one utterance speakable: digits as words, one final stop."""
    cleaned = _ascii_digits(text)
    cleaned = cleaned.replace("٪", " درصد ").replace("%", " درصد ")
    # 1,234 and 1٬234 are read as one number, not as a list.
    cleaned = re.sub(r"(?<=\d)[,\u066c\u060c](?=\d{3}\b)", "", cleaned)
    if language.startswith("fa"):
        cleaned = re.sub(r"\d+", lambda m: fa_number(int(m.group(0))), cleaned)
    cleaned = re.sub(r"[ \t\u00a0]+", " ", cleaned).strip()
    if cleaned and cleaned[-1] not in _STOPS:
        cleaned += "."
    return cleaned
