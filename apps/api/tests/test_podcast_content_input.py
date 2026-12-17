import pytest

from vozonda_api.podcast_content import (
    InputError,
    build_inventory,
    chunk_source,
    parse_markdown,
)
from vozonda_api.podcast_content.ids import stable_id

DOC = """---
title: Source title
author: Writer
---

Intro paragraph before any heading.

## First chapter

The first important claim has 2019 as its date and a clear season.

- first step
- second step

## Second chapter

For example, the sample project reduced cost by 42 percent.

| Metric | Value |
| --- | --- |
| Cost | 42 |

> A quoted line keeps its place.

```python
print("kept")
```

## Third chapter

In conclusion, the result matters.
"""


def test_parse_keeps_structure_and_front_matter():
    source = parse_markdown(DOC, source_id="SRC-1")
    assert source.title == "Source title"
    assert source.metadata["author"] == "Writer"
    kinds = {kind for section in source.sections for kind in section.block_kinds}
    assert {"list", "table", "quote", "code"} <= kinds
    joined = "\n".join(section.body for section in source.sections)
    assert 'print("kept")' in joined
    assert "| Cost | 42 |" in joined
    assert source.content_hash


def test_persian_and_zwnj_are_preserved():
    text = "# فصل\n\nاین متن دارای نیم\u200cفاصله و عدد ۱۴۰۳ است.\n"
    source = parse_markdown(text, source_id="SRC-fa")
    assert "نیم\u200cفاصله" in source.sections[0].body
    assert "۱۴۰۳" in source.sections[0].body


def test_empty_source_is_rejected():
    with pytest.raises(InputError):
        parse_markdown("   \n\n", source_id="SRC-empty")


def test_section_ids_survive_an_edit_in_another_section():
    before = parse_markdown(DOC, source_id="SRC-1")
    edited = DOC.replace("The first important claim", "The first revised claim")
    after = parse_markdown(edited, source_id="SRC-1")
    first = {s.title: s.section_id for s in before.sections}
    second = {s.title: s.section_id for s in after.sections}
    assert first["Second chapter"] == second["Second chapter"]
    assert first["Third chapter"] == second["Third chapter"]


def test_chunks_link_context_and_keep_other_ids():
    source = parse_markdown(DOC, source_id="SRC-1")
    source.chunks = chunk_source(source.sections, token_budget=60, min_tokens=10, overlap=20)
    assert source.chunks
    assert any(chunk.previous_context_ref for chunk in source.chunks[1:])
    changed = parse_markdown(
        DOC.replace("The first important claim", "A completely different statement about weather."),
        source_id="SRC-1",
    )
    changed.chunks = chunk_source(changed.sections, token_budget=60, min_tokens=10, overlap=20)
    third_before = [c.chunk_id for c in source.chunks if c.heading_path[-1] == "Third chapter"]
    third_after = [c.chunk_id for c in changed.chunks if c.heading_path[-1] == "Third chapter"]
    assert third_before == third_after


def test_inventory_links_each_item_to_its_evidence():
    source = parse_markdown(DOC, source_id="SRC-1")
    source.chunks = chunk_source(source.sections, token_budget=200, min_tokens=10)
    items = build_inventory(source)
    assert items
    stat_items = [item for item in items if item.category == "stat"]
    assert stat_items
    assert all(item.evidence["quote"] for item in items)
    assert any(item.chunk_id for item in items)
    assert len({item.item_id for item in items}) == len(items)


def test_stable_id_is_readable_and_stable():
    first = stable_id("COV", "SRC-1", "text")
    assert first == stable_id("COV", "SRC-1", "text")
    assert first.startswith("COV-") and len(first) == 14
