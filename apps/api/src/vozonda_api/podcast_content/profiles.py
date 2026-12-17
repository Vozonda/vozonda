"""Episode and speaker profiles (PHASE 9 and 12).

A profile is the named, inspectable answer to "how should this episode sound":
length, tone, speakers and whether music is allowed. Profiles are data that the
CLI, API and UI select by id; the workflow never hides them in constants. A
speaker profile stays separate from the script line so the same voice can be
reused across episodes and exported for a reviewer.
"""

from __future__ import annotations

from .config import ContentSettings, pronunciation_map
from .errors import ValidationError
from .models import EpisodeProfile, SpeakerProfile

DEFAULT_PROFILE_ID = "explainer"

EPISODE_PROFILES: dict[str, EpisodeProfile] = {
    "explainer": EpisodeProfile(
        profile_id="explainer",
        label="Explainer",
        tone="calm, precise, conversational",
        target_minutes=12.0,
        words_per_minute=145,
        speaker_mode="single",
        script_style="explainer",
    ),
    "brief": EpisodeProfile(
        profile_id="brief",
        label="Brief",
        tone="fast, direct, no filler",
        target_minutes=6.0,
        words_per_minute=155,
        speaker_mode="single",
        script_style="news brief",
    ),
    "deep_dive": EpisodeProfile(
        profile_id="deep_dive",
        label="Deep dive",
        tone="patient, analytical, example heavy",
        target_minutes=24.0,
        words_per_minute=140,
        speaker_mode="single",
        script_style="long form",
    ),
    "book_series": EpisodeProfile(
        profile_id="book_series",
        label="Book series",
        tone="narrative, chapter by chapter",
        target_minutes=14.0,
        words_per_minute=145,
        speaker_mode="single",
        script_style="book adaptation",
    ),
    "dialog": EpisodeProfile(
        profile_id="dialog",
        label="Two hosts",
        tone="warm, reactive, two hosts",
        target_minutes=12.0,
        words_per_minute=150,
        speaker_mode="dialog",
        script_style="conversation",
    ),
}


def available_profiles() -> list[dict]:
    return [profile.to_dict() for profile in EPISODE_PROFILES.values()]


def episode_profile(settings: ContentSettings, mode: str = "full") -> EpisodeProfile:
    """Resolve the selected profile, falling back to the mode's default."""
    profile_id = settings.profile_id or DEFAULT_PROFILE_ID
    profile = EPISODE_PROFILES.get(profile_id)
    if profile is None:
        raise ValidationError(
            f"unknown episode profile {profile_id!r}; choose one of "
            f"{', '.join(sorted(EPISODE_PROFILES))}"
        )
    # The operator's explicit duration and language still win over the preset.
    target = settings.default_target_minutes or profile.target_minutes
    speaker_mode = settings.speaker_mode or profile.speaker_mode
    if mode == "book" and profile_id == DEFAULT_PROFILE_ID:
        profile = EPISODE_PROFILES["book_series"]
        target = settings.default_target_minutes or profile.target_minutes
    return EpisodeProfile(
        profile_id=profile.profile_id,
        label=profile.label,
        tone=profile.tone,
        target_minutes=target,
        words_per_minute=settings.script_words_per_minute or profile.words_per_minute,
        speaker_mode=speaker_mode,
        script_style=profile.script_style,
        allow_music=bool(settings.audio_music_path),
    )


def speaker_profiles(
    settings: ContentSettings,
    *,
    speaker_mode: str,
    multi_speaker_supported: bool,
    default_voice_id: str = "",
) -> list[SpeakerProfile]:
    """One profile per speaking role; dialog collapses when unsupported."""
    if speaker_mode in ("dialog", "multi", "two") and multi_speaker_supported:
        roles = [("a", "Host A", "lead"), ("b", "Host B", "co-host")]
    else:
        roles = [("solo", "Host", "narrator")]
    voices = settings.speaker_voices or {}
    profiles: list[SpeakerProfile] = []
    for speaker_id, name, role in roles:
        profiles.append(
            SpeakerProfile(
                speaker_id=speaker_id,
                display_name=name,
                role=role,
                voice_id=str(
                    voices.get(speaker_id) or settings.tts_voice or default_voice_id or ""
                ),
                speed=1.0,
                pronunciation=pronunciation_for_speaker(settings, speaker_id),
            )
        )
    return profiles


def pronunciation_for_speaker(settings: ContentSettings, speaker_id: str) -> dict[str, str]:
    """Speaker entries override content-wide entries without shared DB state."""
    merged = {
        term.lower(): (term, say)
        for term, say in pronunciation_map(settings.tts_pronunciation).items()
    }
    for term, say in pronunciation_map(settings.speaker_pronunciations.get(speaker_id, {})).items():
        merged[term.lower()] = (term, say)
    return pronunciation_map(dict(merged.values()))


def resolve_speaker_mode(
    settings: ContentSettings,
    *,
    multi_speaker_supported: bool,
) -> tuple[str, str | None]:
    """Return the effective speaker mode and why it changed, if it did."""
    requested = (settings.speaker_mode or "single").strip().lower()
    if requested in ("dialog", "multi", "two"):
        if multi_speaker_supported:
            return "dialog", None
        return (
            "single",
            "the selected TTS provider has one voice; dialogue was downgraded to a single speaker",
        )
    return "single", None
