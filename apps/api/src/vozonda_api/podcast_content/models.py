"""Data contracts of the content layer.

Plain dataclasses with ``to_dict``/``from_dict`` so they serialize into the
artifact store and the SQLite tables without a schema framework, and stay
readable next to the core's dict-based job payloads.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

COVERAGE_STATUSES = ("pending", "covered", "partially_covered", "missed", "planned_for_later_episode", "not_applicable")
SECTION_DECISIONS = ("selected", "partially_selected", "skipped", "merged_with_other_section", "deferred")
IMPORTANCE = ("high", "medium", "low")


def _drop_none(d: dict) -> dict:
    return {k: v for k, v in d.items() if v is not None}


@dataclass
class Section:
    section_id: str
    source_id: str
    order_index: int
    level: int
    title: str
    heading_path: list[str]
    body: str
    block_kinds: list[str] = field(default_factory=list)
    content_hash: str = ""
    word_count: int = 0
    parent_id: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> Section:
        return cls(**d)


@dataclass
class Chunk:
    chunk_id: str
    source_id: str
    section_id: str
    order_index: int
    content_hash: str
    token_count: int
    heading_path: list[str]
    text: str
    previous_context_ref: str | None = None
    next_section_goal: str = ""
    processing_status: str = "pending"

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> Chunk:
        return cls(**d)


@dataclass
class SourceDocument:
    source_id: str
    title: str
    text: str
    content_hash: str
    sections: list[Section]
    chunks: list[Chunk] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "source_id": self.source_id,
            "title": self.title,
            "text": self.text,
            "content_hash": self.content_hash,
            "sections": [s.to_dict() for s in self.sections],
            "chunks": [c.to_dict() for c in self.chunks],
            "metadata": self.metadata,
        }


@dataclass
class CoverageItem:
    item_id: str
    source_id: str
    section_id: str
    category: str
    importance: str
    statement: str
    evidence: dict[str, Any] = field(default_factory=dict)
    required: bool = True
    planned_episode_id: str | None = None
    coverage_status: str = "pending"
    covered_by_segment_ids: list[str] = field(default_factory=list)
    omission_reason: str | None = None
    keywords: list[str] = field(default_factory=list)
    chunk_id: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> CoverageItem:
        known = set(cls.__annotations__)
        return cls(**{k: v for k, v in d.items() if k in known})


@dataclass
class BookCharter:
    book_id: str
    title: str
    central_problem: str
    promise: str
    audience: str
    prerequisite: str
    theses: list[str] = field(default_factory=list)
    key_concepts: list[dict[str, str]] = field(default_factory=list)
    must_cover: list[str] = field(default_factory=list)
    can_skip: list[str] = field(default_factory=list)
    forbidden_to_introduce: list[str] = field(default_factory=list)
    tone: str = ""
    valuable_sections: list[str] = field(default_factory=list)
    low_value_sections: list[str] = field(default_factory=list)
    section_decisions: dict[str, dict[str, str]] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> BookCharter:
        known = set(cls.__annotations__)
        return cls(**{k: v for k, v in d.items() if k in known})


@dataclass
class EpisodePlan:
    episode_id: str
    title: str
    order_index: int
    goal: str = ""
    coverage_item_ids: list[str] = field(default_factory=list)
    section_ids: list[str] = field(default_factory=list)
    required_terms: list[str] = field(default_factory=list)
    open_loops_in: list[str] = field(default_factory=list)
    open_loops_out: list[str] = field(default_factory=list)
    recap_focus: str = ""
    teaser_goal: str = ""
    target_words: int = 0
    source_pack_ids: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> EpisodePlan:
        known = set(cls.__annotations__)
        return cls(**{k: v for k, v in d.items() if k in known})


@dataclass
class EpisodeProfile:
    """How one episode sounds and how long it runs.

    A profile is data, not code: the workflow, API, CLI and UI all pass an id
    and the run records the resolved profile next to its manifest.
    """

    profile_id: str
    label: str
    tone: str
    target_minutes: float
    words_per_minute: int
    speaker_mode: str
    script_style: str = "explainer"
    allow_music: bool = False

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> EpisodeProfile:
        known = set(cls.__annotations__)
        return cls(**{k: v for k, v in d.items() if k in known})


@dataclass
class SpeakerProfile:
    """One speaking role, separate from the script line that happens to use it."""

    speaker_id: str
    display_name: str
    role: str
    voice_id: str = ""
    speed: float = 1.0
    pronunciation: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> SpeakerProfile:
        known = set(cls.__annotations__)
        return cls(**{k: v for k, v in d.items() if k in known})


@dataclass
class Directive:
    """A non-speech instruction parsed from the script (pause, music, sfx)."""

    kind: str
    value: str = ""
    ms: int = 0
    position: int = 0

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class GlobalPlan:
    """The series-level arc, above the per-episode plans."""

    series_id: str
    title: str
    mode: str
    episode_order: list[str] = field(default_factory=list)
    arc: list[dict[str, Any]] = field(default_factory=list)
    dropped_sections: list[str] = field(default_factory=list)
    merged_sections: list[str] = field(default_factory=list)
    decision_order: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> GlobalPlan:
        known = set(cls.__annotations__)
        return cls(**{k: v for k, v in d.items() if k in known})


@dataclass
class SeriesMemory:
    series_id: str
    covered_sections: list[str] = field(default_factory=list)
    introduced_terms: list[str] = field(default_factory=list)
    used_examples: list[str] = field(default_factory=list)
    open_loops: list[str] = field(default_factory=list)
    resolved_loops: list[str] = field(default_factory=list)
    no_repeat: list[str] = field(default_factory=list)
    neighbor_context: dict[str, str] = field(default_factory=dict)
    recap_focus: str = ""
    teaser_goal: str = ""
    pending_for_next: list[str] = field(default_factory=list)
    episodes: list[dict[str, Any]] = field(default_factory=list)
    updated_at: float = 0.0

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> SeriesMemory:
        known = set(cls.__annotations__)
        return cls(**{k: v for k, v in d.items() if k in known})


@dataclass
class ScriptSegment:
    """One utterance, already compatible with the core script contract."""

    speaker: str
    text: str
    episode_id: str = ""
    coverage_item_ids: list[str] = field(default_factory=list)
    pause_ms: int = 0
    kind: str = "speech"

    def to_contract_line(self) -> dict[str, Any]:
        return {"speaker": self.speaker, "text": self.text}

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class RenderSignature:
    text_hash: str
    prompt_id: str
    prompt_hash: str
    provider: str
    model: str
    revision: str
    voice_id: str
    language: str
    speed: float
    style: str
    adapter_version: str
    postprocess: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)

    def digest(self) -> str:
        import hashlib
        import json

        # The script revision is bookkeeping for the manifest, not a property of
        # the audio: including it would invalidate every segment when one line
        # changes. The cache key is the utterance, voice and post-processing.
        payload = {k: v for k, v in asdict(self).items() if k != "revision"}
        data = json.dumps(payload, sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(data.encode("utf-8")).hexdigest()


@dataclass
class AudioQa:
    ok: bool
    duration_s: float
    mean_volume_db: float | None
    max_volume_db: float | None
    clipped: bool
    silence: bool
    problems: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)
