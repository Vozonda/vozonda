"""Package exports of the podcast content layer."""

from .audio import PiperRenderer, assemble_episode, fade_wav, mix_music_bed, qa_wav, render_episode
from .bench import benchmark_renderer
from .book import build_charter, empty_memory, update_memory
from .chunker import chunk_source
from .config import ContentSettings, as_public_dict, load_settings
from .coverage import CoverageReport, audit_coverage, number_violations
from .errors import (
    AudioError,
    ContentError,
    CoverageError,
    InputError,
    ProviderError,
    ProviderUnknown,
    ValidationError,
)
from .grounding import audit_grounding, ungrounded_claims, unsupported_names
from .inventory import build_inventory
from .llm import LLMClient
from .markdown_input import load_markdown_file, parse_markdown
from .models import (
    BookCharter,
    Chunk,
    CoverageItem,
    Directive,
    EpisodePlan,
    EpisodeProfile,
    GlobalPlan,
    ScriptSegment,
    Section,
    SeriesMemory,
    SourceDocument,
    SpeakerProfile,
)
from .planner import build_global_plan, plan_book_episodes, plan_full_content
from .profiles import (
    EPISODE_PROFILES,
    available_profiles,
    episode_profile,
    resolve_speaker_mode,
    speaker_profiles,
)
from .script_parser import ParsedScript, parse_script_text
from .scriptwriter import lint_episode, revise_for_coverage, validate_script, write_episode
from .store import ContentStore
from .tts_registry import (
    PROVIDERS,
    capability_matrix,
    create_renderer,
    select_provider,
)
from .workflows import run_workflow

__all__ = [
    "EPISODE_PROFILES",
    "PROVIDERS",
    "AudioError",
    "BookCharter",
    "Chunk",
    "ContentError",
    "ContentSettings",
    "ContentStore",
    "CoverageError",
    "CoverageItem",
    "CoverageReport",
    "Directive",
    "EpisodePlan",
    "EpisodeProfile",
    "GlobalPlan",
    "InputError",
    "LLMClient",
    "ParsedScript",
    "PiperRenderer",
    "ProviderError",
    "ProviderUnknown",
    "ScriptSegment",
    "Section",
    "SeriesMemory",
    "SourceDocument",
    "SpeakerProfile",
    "ValidationError",
    "as_public_dict",
    "assemble_episode",
    "audit_coverage",
    "audit_grounding",
    "available_profiles",
    "benchmark_renderer",
    "build_charter",
    "build_global_plan",
    "build_inventory",
    "capability_matrix",
    "chunk_source",
    "create_renderer",
    "empty_memory",
    "episode_profile",
    "fade_wav",
    "lint_episode",
    "load_markdown_file",
    "load_settings",
    "mix_music_bed",
    "number_violations",
    "parse_markdown",
    "parse_script_text",
    "plan_book_episodes",
    "plan_full_content",
    "qa_wav",
    "render_episode",
    "resolve_speaker_mode",
    "revise_for_coverage",
    "run_workflow",
    "select_provider",
    "speaker_profiles",
    "ungrounded_claims",
    "unsupported_names",
    "update_memory",
    "validate_script",
    "write_episode",
]
