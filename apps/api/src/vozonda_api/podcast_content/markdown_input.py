"""Markdown input adapter and source normalizer (PHASE 8).

The adapter keeps every block: headings, paragraphs, lists, tables, quotes and
code. It never drops text to make a nicer outline. Section ids are stable for
a given heading path, so editing one section leaves the ids of all other
sections untouched.
"""

from __future__ import annotations

import re
from pathlib import Path

from .errors import InputError
from .ids import sha256_text, stable_id
from .models import Section, SourceDocument

_FENCE = re.compile(r"^\s*(```+|~~~+)\s*([\w+-]*)\s*$")
_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_SETEXT = re.compile(r"^\s*(=+|-+)\s*$")
_LIST = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+\S")
_QUOTE = re.compile(r"^\s*>\s?")
_TABLE_SEP = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)+\|?\s*$")
_FRONT_MATTER = re.compile(r"^---\s*$")


def _decode(data: bytes) -> str:
    for encoding in ("utf-8-sig", "utf-8", "utf-16"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise InputError("Markdown file is not valid UTF-8 or UTF-16 text")


def load_markdown_file(path: str | Path) -> str:
    p = Path(path)
    if not p.is_file():
        raise InputError(f"Markdown input not found: {p}")
    if p.stat().st_size == 0:
        raise InputError(f"Markdown input is empty: {p}")
    return _decode(p.read_bytes())


def _split_front_matter(lines: list[str]) -> tuple[dict[str, str], list[str]]:
    if not lines or not _FRONT_MATTER.match(lines[0]):
        return {}, lines
    for idx in range(1, len(lines)):
        if _FRONT_MATTER.match(lines[idx]):
            meta: dict[str, str] = {}
            for raw in lines[1:idx]:
                if ":" in raw:
                    key, _, value = raw.partition(":")
                    meta[key.strip()] = value.strip().strip("\"'")
            return meta, lines[idx + 1 :]
    return {}, lines


def _is_table_start(lines: list[str], i: int) -> bool:
    return (
        i + 1 < len(lines)
        and "|" in lines[i]
        and bool(_TABLE_SEP.match(lines[i + 1]))
    )


def _block_kind(lines: list[str], i: int) -> str:
    if _FENCE.match(lines[i]):
        return "code"
    if _QUOTE.match(lines[i]):
        return "quote"
    if _LIST.match(lines[i]):
        return "list"
    if _is_table_start(lines, i):
        return "table"
    return "paragraph"


def parse_markdown(
    text: str,
    *,
    source_id: str,
    title: str = "",
    metadata: dict | None = None,
) -> SourceDocument:
    """Turn Markdown into sections without losing any structural block."""
    if text is None or not str(text).strip():
        raise InputError("Markdown source is empty")
    raw = str(text).replace("\r\n", "\n").replace("\r", "\n")
    lines = raw.split("\n")
    front, lines = _split_front_matter(lines)

    resolved_title = (title or front.get("title") or "").strip()
    sections: list[Section] = []
    heading_stack: list[tuple[int, str]] = []
    seen_paths: dict[tuple[str, ...], int] = {}

    current_title = resolved_title or "Introduction"
    current_level = 0
    current_path: list[str] = [current_title]
    current_body: list[str] = []
    current_kinds: list[str] = []
    current_parent: str | None = None
    order = 0

    def flush() -> None:
        nonlocal order, current_body, current_kinds, current_parent
        body = "\n".join(current_body).strip()
        if not body:
            current_body = []
            current_kinds = []
            return
        key = tuple(current_path)
        occurrence = seen_paths.get(key, 0)
        seen_paths[key] = occurrence + 1
        path_key = current_path + ([f"#{occurrence + 1}"] if occurrence else [])
        section_id = stable_id("SEC", source_id, *path_key)
        parent_id = None
        if len(current_path) > 1:
            parent_path = current_path[:-1]
            parent_id = stable_id("SEC", source_id, *parent_path)
        sections.append(
            Section(
                section_id=section_id,
                source_id=source_id,
                order_index=order,
                level=current_level,
                title=current_path[-1],
                heading_path=list(path_key),
                body=body,
                block_kinds=sorted(set(current_kinds)),
                content_hash=sha256_text(body),
                word_count=len(body.split()),
                parent_id=parent_id,
            )
        )
        order += 1
        current_body = []
        current_kinds = []
        current_parent = parent_id

    i = 0
    while i < len(lines):
        line = lines[i]
        if not line.strip() and not current_body:
            i += 1
            continue

        heading_level = 0
        heading_text = ""
        match = _HEADING.match(line)
        if match:
            heading_level = len(match.group(1))
            heading_text = match.group(2).strip()
        elif (
            line.strip()
            and i + 1 < len(lines)
            and _SETEXT.match(lines[i + 1])
            and not _LIST.match(line)
            and "|" not in line
        ):
            heading_level = 1 if lines[i + 1].strip().startswith("=") else 2
            heading_text = line.strip()

        if heading_level and heading_text:
            flush()
            while heading_stack and heading_stack[-1][0] >= heading_level:
                heading_stack.pop()
            heading_stack.append((heading_level, heading_text))
            current_level = heading_level
            current_path = [h for _, h in heading_stack]
            if not resolved_title and heading_level == 1:
                resolved_title = heading_text
            i += 1
            continue

        kind = _block_kind(lines, i)
        if kind == "code":
            fence_match = _FENCE.match(line)
            assert fence_match is not None  # _block_kind classified this fence.
            fence = fence_match.group(1)
            block = [line]
            i += 1
            while i < len(lines):
                block.append(lines[i])
                if lines[i].strip().startswith(fence[0] * len(fence)):
                    i += 1
                    break
                i += 1
            current_body.extend(block)
            current_kinds.append("code")
            continue

        if kind == "table":
            while i < len(lines) and "|" in lines[i] and lines[i].strip():
                current_body.append(lines[i])
                i += 1
            current_kinds.append("table")
            continue

        current_body.append(line)
        current_kinds.append(kind)
        i += 1

    flush()
    if not sections:
        raise InputError("Markdown source has no text")
    if not resolved_title:
        resolved_title = sections[0].title

    body_text = "\n\n".join(s.body for s in sections if s.body)
    merged_meta = dict(front)
    merged_meta.update(metadata or {})
    return SourceDocument(
        source_id=source_id,
        title=resolved_title,
        text=body_text,
        content_hash=sha256_text(body_text),
        sections=sections,
        metadata=merged_meta,
    )
