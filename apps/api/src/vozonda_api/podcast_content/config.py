"""Settings for the podcast content layer.

Every value is user-adjustable through ``VOZONDA_*`` environment variables (or
the repository ``.env``), with documented defaults. No path, model id, budget
or duration is hardcoded in the workflow code.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from ..env import env
from ..envfile import load_env_file
from ..pronunciation import validate_entries
from .errors import ValidationError

_REPO_ROOT = Path(__file__).resolve().parents[5]

# Provider status vocabulary for the offline-first contract:
#   local      - runs fully on this machine, no network
#   simulated  - an external service replaced by the local simulator
#   external   - a real remote service, needs credentials and network
PROVIDER_STATES = ("local", "simulated", "external")


def _int(name: str, default: int) -> int:
    raw = env(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        return int(str(raw).strip())
    except ValueError:
        return default


def _float(name: str, default: float) -> float:
    raw = env(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        return float(str(raw).strip())
    except ValueError:
        return default


def _bool(name: str, default: bool) -> bool:
    raw = env(name)
    if raw is None or not str(raw).strip():
        return default
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


def _path(name: str, default: Path) -> Path:
    raw = env(name)
    return Path(str(raw).strip()).expanduser() if raw and str(raw).strip() else default


def _json_dict(name: str) -> dict:
    """A JSON object of extra HTTP headers; malformed input is ignored, not fatal."""
    raw = env(name)
    if raw is None or not str(raw).strip():
        return {}
    try:
        value = json.loads(str(raw))
    except json.JSONDecodeError:
        return {}
    if not isinstance(value, dict):
        return {}
    return {str(key): str(item) for key, item in value.items()}


def pronunciation_map(raw: object) -> dict[str, str]:
    """Validate explicit speech spellings using the core dictionary contract."""
    if not isinstance(raw, dict) or any(
        not isinstance(term, str) or not isinstance(say, str) for term, say in raw.items()
    ):
        raise ValidationError("pronunciation must be a JSON object of term-to-speech strings")
    entries = validate_entries([
        {"term": term, "say": say, "match_case": False} for term, say in raw.items()
    ])
    if entries is None:
        raise ValidationError("pronunciation allows up to 500 entries of 1..100 characters")
    return {entry["term"]: entry["say"] for entry in entries}


def _pronunciation_json(name: str) -> dict:
    raw = env(name)
    try:
        value = json.loads(raw) if raw and raw.strip() else {}
    except json.JSONDecodeError as exc:
        raise ValidationError(f"{name} must contain a JSON object") from exc
    if not isinstance(value, dict):
        raise ValidationError(f"{name} must contain a JSON object")
    return value


@dataclass(frozen=True)
class ContentSettings:
    """Resolved settings for one process."""

    input_dir: Path
    output_dir: Path
    log_dir: Path
    db_path: Path
    token_budget: int
    min_tokens: int
    context_overlap: int
    max_episodes: int
    min_coverage_ratio: float
    max_audit_rounds: int
    max_revision_rounds: int
    script_words_per_minute: int
    default_target_minutes: float
    llm_state: str
    llm_timeout_s: float
    llm_retries: int
    llm_max_tokens: int
    llm_base: str
    llm_model: str
    llm_key_env: str
    llm_headers: dict
    language: str
    speaker_mode: str
    audio_target_lufs: float
    audio_target_dbfs: float
    audio_pause_ms: int
    audio_sample_rate: int
    audio_format: str
    audio_min_seconds: float
    tts_engine: str
    tts_state: str
    piper_model: str
    piper_binary: str
    piper_length_scale: float
    piper_sentence_silence: float
    piper_noise_scale: float
    piper_noise_w: float
    dry_run_voice: bool
    book_skip_threshold: float
    book_merge_threshold: float
    extra: dict = field(default_factory=dict)
    profile_id: str = "explainer"
    tts_voice: str = ""
    tts_http_base: str = ""
    tts_http_key_env: str = ""
    tts_http_model: str = ""
    audio_fade_ms: int = 1200
    audio_duck_db: float = -18.0
    audio_music_db: float = -24.0
    audio_music_path: str = ""
    speaker_voices: dict = field(default_factory=dict)
    tts_pronunciation: dict[str, str] = field(default_factory=dict)
    speaker_pronunciations: dict[str, dict[str, str]] = field(default_factory=dict)
    localtext2voice_shared_dir: str = ""
    localtext2voice_voice_config: dict = field(default_factory=dict)
    localtext2voice_speaker_configs: dict[str, dict] = field(default_factory=dict)
    disabled_tts_providers: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.disabled_tts_providers, tuple) or any(
            not isinstance(provider, str) or not provider or provider != provider.strip().lower()
            for provider in self.disabled_tts_providers
        ):
            raise ValidationError("disabled TTS providers must be a tuple of lowercase provider ids")
        if not isinstance(self.localtext2voice_voice_config, dict):
            raise ValidationError("LocalText2Voice voice_config must be a JSON object")
        if not isinstance(self.localtext2voice_speaker_configs, dict) or any(
            not isinstance(key, str) or not isinstance(value, dict)
            for key, value in self.localtext2voice_speaker_configs.items()
        ):
            raise ValidationError("LocalText2Voice speaker configs must map speaker ids to JSON objects")
        pronunciation_map(self.tts_pronunciation)
        if not isinstance(self.speaker_pronunciations, dict):
            raise ValidationError("speaker pronunciations must be a JSON object")
        for speaker, entries in self.speaker_pronunciations.items():
            if not isinstance(speaker, str) or not speaker.strip():
                raise ValidationError("speaker pronunciation keys must be nonempty speaker ids")
            pronunciation_map(entries)

    @property
    def llm_is_local(self) -> bool:
        return self.llm_state in ("local", "simulated")


def _provider_state(name: str, default: str) -> str:
    raw = (env(name) or default).strip().lower()
    return raw if raw in PROVIDER_STATES else default


def load_settings() -> ContentSettings:
    load_env_file()
    db_raw = env("DB")
    return ContentSettings(
        input_dir=_path("CONTENT_INPUT", _REPO_ROOT / "input"),
        output_dir=_path("CONTENT_OUTPUT", _REPO_ROOT / "output"),
        log_dir=_path("CONTENT_LOGS", _REPO_ROOT / "logs"),
        db_path=Path(db_raw).expanduser() if db_raw else _REPO_ROOT / "data" / "jobs.db",
        token_budget=_int("CONTENT_TOKEN_BUDGET", 1200),
        min_tokens=_int("CONTENT_MIN_TOKENS", 120),
        context_overlap=_int("CONTENT_CONTEXT_OVERLAP", 120),
        max_episodes=_int("CONTENT_MAX_EPISODES", 24),
        min_coverage_ratio=_float("CONTENT_MIN_COVERAGE", 0.9),
        max_audit_rounds=_int("CONTENT_MAX_AUDIT_ROUNDS", 3),
        max_revision_rounds=_int("CONTENT_MAX_REVISIONS", 2),
        script_words_per_minute=_int("CONTENT_WPM", 145),
        default_target_minutes=_float("CONTENT_TARGET_MINUTES", 0.0),
        llm_state=_provider_state("CONTENT_LLM_STATE", "simulated"),
        llm_timeout_s=_float("CONTENT_LLM_TIMEOUT", 120.0),
        llm_retries=_int("CONTENT_LLM_RETRIES", 2),
        llm_max_tokens=_int("CONTENT_LLM_MAX_TOKENS", 4096),
        llm_base=(env("CONTENT_LLM_BASE") or "").strip(),
        llm_model=(env("CONTENT_LLM_MODEL") or "").strip(),
        llm_key_env=(env("CONTENT_LLM_KEY_ENV") or "").strip(),
        llm_headers=_json_dict("CONTENT_LLM_HEADERS"),
        language=(env("CONTENT_LANGUAGE") or "fa").strip().lower(),
        speaker_mode=(env("CONTENT_SPEAKER_MODE") or "single").strip().lower(),
        audio_target_lufs=_float("CONTENT_AUDIO_LUFS", -16.0),
        audio_target_dbfs=_float("CONTENT_AUDIO_TARGET_DBFS", -20.0),
        audio_pause_ms=_int("CONTENT_AUDIO_PAUSE_MS", 350),
        audio_sample_rate=_int("CONTENT_AUDIO_SAMPLE_RATE", 24000),
        audio_format=(env("CONTENT_AUDIO_FORMAT") or "mp3").strip().lower(),
        audio_min_seconds=_float("CONTENT_AUDIO_MIN_SECONDS", 1.0),
        tts_engine=(env("CONTENT_TTS_ENGINE") or "piper").strip().lower(),
        tts_state=_provider_state("CONTENT_TTS_STATE", "local"),
        piper_model=(env("CONTENT_PIPER_MODEL") or "").strip(),
        piper_binary=(env("CONTENT_PIPER_BINARY") or "piper").strip(),
        piper_length_scale=_float("CONTENT_PIPER_LENGTH_SCALE", 1.05),
        piper_sentence_silence=_float("CONTENT_PIPER_SENTENCE_SILENCE", 0.25),
        piper_noise_scale=_float("CONTENT_PIPER_NOISE_SCALE", 0.5),
        piper_noise_w=_float("CONTENT_PIPER_NOISE_W", 0.6),
        dry_run_voice=_bool("CONTENT_DRY_RUN_VOICE", False),
        book_skip_threshold=_float("CONTENT_BOOK_SKIP_THRESHOLD", 0.25),
        book_merge_threshold=_float("CONTENT_BOOK_MERGE_THRESHOLD", 0.6),
        extra=json.loads(env("CONTENT_EXTRA") or "{}"),
        profile_id=(env("CONTENT_PROFILE") or "explainer").strip().lower(),
        tts_voice=(env("CONTENT_TTS_VOICE") or "").strip(),
        tts_http_base=(env("CONTENT_TTS_HTTP_BASE") or "").strip(),
        tts_http_key_env=(env("CONTENT_TTS_HTTP_KEY_ENV") or "").strip(),
        tts_http_model=(env("CONTENT_TTS_HTTP_MODEL") or "").strip(),
        audio_fade_ms=_int("CONTENT_AUDIO_FADE_MS", 1200),
        audio_duck_db=_float("CONTENT_AUDIO_DUCK_DB", -18.0),
        audio_music_db=_float("CONTENT_AUDIO_MUSIC_DB", -24.0),
        audio_music_path=(env("CONTENT_AUDIO_MUSIC") or "").strip(),
        speaker_voices=_json_dict("CONTENT_SPEAKER_VOICES"),
        tts_pronunciation=_pronunciation_json("CONTENT_TTS_PRONUNCIATION"),
        speaker_pronunciations=_pronunciation_json("CONTENT_SPEAKER_PRONUNCIATIONS"),
        localtext2voice_shared_dir=(env("CONTENT_LOCALTEXT2VOICE_SHARED_DIR") or "").strip(),
        localtext2voice_voice_config=_pronunciation_json("CONTENT_LOCALTEXT2VOICE_VOICE_CONFIG"),
        localtext2voice_speaker_configs=_pronunciation_json("CONTENT_LOCALTEXT2VOICE_SPEAKER_CONFIGS"),
        disabled_tts_providers=tuple(dict.fromkeys(
            provider.strip().lower()
            for provider in (env("CONTENT_DISABLED_TTS_PROVIDERS") or "").split(",")
            if provider.strip()
        )),
    )


def as_public_dict(s: ContentSettings) -> dict:
    """Settings minus anything sensitive, for the API and the run manifest."""
    return {
        "input_dir": str(s.input_dir),
        "output_dir": str(s.output_dir),
        "token_budget": s.token_budget,
        "min_tokens": s.min_tokens,
        "context_overlap": s.context_overlap,
        "max_episodes": s.max_episodes,
        "min_coverage_ratio": s.min_coverage_ratio,
        "max_audit_rounds": s.max_audit_rounds,
        "language": s.language,
        "speaker_mode": s.speaker_mode,
        "llm_state": s.llm_state,
        "llm_base": s.llm_base,
        "llm_model": s.llm_model,
        "llm_key_env": s.llm_key_env,
        "tts_engine": s.tts_engine,
        "disabled_tts_providers": list(s.disabled_tts_providers),
        "tts_state": s.tts_state,
        "piper_model": s.piper_model,
        "audio_target_lufs": s.audio_target_lufs,
        "audio_target_dbfs": s.audio_target_dbfs,
        "audio_pause_ms": s.audio_pause_ms,
        "piper_length_scale": s.piper_length_scale,
        "audio_format": s.audio_format,
        "dry_run_voice": s.dry_run_voice,
        "profile_id": s.profile_id,
        "tts_voice": s.tts_voice,
        "tts_pronunciation": s.tts_pronunciation,
        "speaker_pronunciations": s.speaker_pronunciations,
        "tts_http_model": s.tts_http_model,
        "audio_fade_ms": s.audio_fade_ms,
        "audio_duck_db": s.audio_duck_db,
        "audio_music_db": s.audio_music_db,
    }
