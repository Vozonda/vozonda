"""Stable identifiers and content hashes.

Identifiers are content-addressed: the id of a section or chunk depends on
what it contains and where it sits, not on the order of processing. Editing
one section therefore leaves every other id untouched (PHASE 9 requirement).
"""

from __future__ import annotations

import hashlib
import re

_WS = re.compile(r"\s+")


def normalize_text(text: str) -> str:
    """Collapse runs of whitespace so cosmetic edits do not change a hash."""
    return _WS.sub(" ", str(text or "")).strip()


def sha256_text(text: str) -> str:
    return hashlib.sha256(normalize_text(text).encode("utf-8")).hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def stable_id(prefix: str, *parts: str, width: int = 10) -> str:
    """``SEC-1a2b3c4d5e``: readable prefix plus a digest of the parts."""
    digest = hashlib.sha256("\x1f".join(str(p) for p in parts).encode("utf-8")).hexdigest()
    return f"{prefix}-{digest[:width]}"


def slug_file(title: str, fallback: str = "episode", max_len: int = 48) -> str:
    """Filesystem-safe name from a title; never used as a stable identity."""
    safe = re.sub(r"[^0-9A-Za-z\u0600-\u06FF]+", "-", str(title or "")).strip("-")
    safe = safe[:max_len].strip("-")
    return safe or fallback
