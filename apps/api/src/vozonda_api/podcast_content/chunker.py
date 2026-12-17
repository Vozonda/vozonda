"""Semantic chunking with context links (PHASE 9).

Chunks split at paragraph boundaries first and sentence boundaries second.
Each chunk carries the heading path, the hash of its own text, a link to the
previous context and the goal of the next section, so an episode writer can
keep continuity across chunk and section borders.
"""

from __future__ import annotations

import re

from .ids import sha256_text, stable_id
from .models import Chunk, Section

_SENTENCE_SPLIT = re.compile(r"(?<=[.!?؟。])\s+|\n+")


def estimate_tokens(text: str) -> int:
    """Cheap language-neutral estimate used for the chunk budget."""
    stripped = (text or "").strip()
    if not stripped:
        return 0
    return max(1, round(len(stripped) / 4))


def _sentences(paragraph: str) -> list[str]:
    return [part.strip() for part in _SENTENCE_SPLIT.split(paragraph) if part.strip()]


def _split_long(text: str, budget: int) -> list[str]:
    """Split one paragraph that is over budget at sentence, then word, borders."""
    if estimate_tokens(text) <= budget:
        return [text]
    out: list[str] = []
    buffer: list[str] = []
    for sentence in _sentences(text):
        candidate = " ".join(buffer + [sentence])
        if buffer and estimate_tokens(candidate) > budget:
            out.append(" ".join(buffer))
            buffer = [sentence]
        else:
            buffer.append(sentence)
    if buffer:
        out.append(" ".join(buffer))
    final: list[str] = []
    for piece in out:
        if estimate_tokens(piece) <= budget:
            final.append(piece)
            continue
        words = piece.split()
        step = max(1, int(budget * 3.5))
        final.extend(" ".join(words[i : i + step]) for i in range(0, len(words), step))
    return final


def _tail_context(previous: str, overlap: int) -> str:
    if not previous or overlap <= 0:
        return ""
    words = previous.split()
    take = max(1, min(len(words), overlap // 6))
    return " ".join(words[-take:])


def chunk_source(
    sections: list[Section],
    *,
    token_budget: int = 1200,
    min_tokens: int = 120,
    overlap: int = 120,
    next_goal_chars: int = 160,
) -> list[Chunk]:
    """Chunk every section and link each chunk to its neighbors."""
    chunks: list[Chunk] = []
    previous_chunk: Chunk | None = None

    for s_index, section in enumerate(sections):
        paragraphs = [p.strip() for p in re.split(r"\n\s*\n", section.body) if p.strip()]
        pieces: list[tuple[str, str]] = []
        for paragraph in paragraphs:
            for part in _split_long(paragraph, token_budget):
                pieces.append((part, paragraph))

        buffer: list[str] = []
        buffer_tokens = 0
        local_index = 0
        next_goal = ""
        if s_index + 1 < len(sections):
            next_goal = sections[s_index + 1].title[:next_goal_chars]

        def flush(section: Section = section, next_goal: str = next_goal) -> None:
            nonlocal buffer, buffer_tokens, local_index, previous_chunk
            if not buffer:
                return
            text = "\n\n".join(buffer).strip()
            if not text:
                buffer = []
                buffer_tokens = 0
                return
            digest = sha256_text(text)
            chunk = Chunk(
                chunk_id=stable_id("CHK", section.source_id, section.section_id, str(local_index), digest),
                source_id=section.source_id,
                section_id=section.section_id,
                order_index=len(chunks),
                content_hash=digest,
                token_count=estimate_tokens(text),
                heading_path=list(section.heading_path),
                text=text,
                previous_context_ref=previous_chunk.chunk_id if previous_chunk else None,
                next_section_goal=next_goal,
            )
            chunks.append(chunk)
            previous_chunk = chunk
            local_index += 1
            buffer = []
            buffer_tokens = 0

        for text, _paragraph in pieces:
            tokens = estimate_tokens(text)
            if buffer and buffer_tokens + tokens > token_budget:
                flush()
                carry = _tail_context(previous_chunk.text if previous_chunk else "", overlap)
                if carry:
                    buffer.append(carry)
                    buffer_tokens = estimate_tokens(carry)
            buffer.append(text)
            buffer_tokens += tokens
            if buffer_tokens >= token_budget:
                flush()
        if buffer and (buffer_tokens >= min_tokens or not chunks):
            flush()
        elif buffer:
            # A trailing short piece belongs to the previous chunk of this section.
            same_section = bool(chunks and chunks[-1].section_id == section.section_id)
            joined = (
                (chunks[-1].text + "\n\n" + "\n\n".join(buffer)).strip()
                if same_section
                else "\n\n".join(buffer)
            )
            if same_section:
                chunks[-1].text = joined
                chunks[-1].content_hash = sha256_text(joined)
                chunks[-1].token_count = estimate_tokens(joined)
            buffer = []
            buffer_tokens = 0
    return chunks
