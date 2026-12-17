"""Speech-only pronunciation, speaker scoping and resume. No models or network."""

import array
import asyncio
import math
import wave
from dataclasses import replace

import pytest

from vozonda_api.podcast_content import audio, workflows
from vozonda_api.podcast_content.config import as_public_dict, load_settings
from vozonda_api.podcast_content.errors import ValidationError
from vozonda_api.podcast_content.models import ScriptSegment, SpeakerProfile
from vozonda_api.podcast_content.profiles import speaker_profiles
from vozonda_api.podcast_content.store import ContentStore
from vozonda_api.pronunciation import apply_pronunciations


class RecordingRenderer:
    name = "pronunciation-test"
    state = "local"

    def __init__(self):
        self.texts = []

    def available(self):
        return True

    def render(self, text, out_path):
        self.texts.append(text)
        with wave.open(str(out_path), "wb") as handle:
            handle.setnchannels(1)
            handle.setsampwidth(2)
            handle.setframerate(16000)
            handle.writeframes(array.array(
                "h", (int(3000 * math.sin(i / 10)) for i in range(4000)),
            ).tobytes())


@pytest.fixture
def configured(tmp_path, monkeypatch):
    monkeypatch.delenv("VOZONDA_CONTENT_TTS_PRONUNCIATION", raising=False)
    monkeypatch.delenv("VOZONDA_CONTENT_SPEAKER_PRONUNCIATIONS", raising=False)
    settings = replace(
        load_settings(), output_dir=tmp_path / "output", db_path=tmp_path / "jobs.db",
        language="en", llm_state="simulated", dry_run_voice=False, speaker_mode="single",
        default_target_minutes=12, audio_format="wav", audio_min_seconds=0.1,
        audio_fade_ms=0, tts_pronunciation={}, speaker_pronunciations={},
    )
    return settings, ContentStore(settings.db_path, settings.output_dir)


def test_profile_merges_content_dictionary_and_speaker_override(configured):
    settings, _ = configured
    settings = replace(
        settings, tts_pronunciation={"API": "global", "other": "shared"},
        speaker_pronunciations={"a": {"api": "host a"}},
    )
    profiles = speaker_profiles(settings, speaker_mode="dialog", multi_speaker_supported=True)
    assert profiles[0].pronunciation == {"api": "host a", "other": "shared"}
    assert profiles[1].pronunciation == {"API": "global", "other": "shared"}
    assert settings.tts_pronunciation["API"] == "global"


def test_speech_only_longest_first_non_cascading_and_number_override():
    profile = SpeakerProfile("a", "Host", "lead", pronunciation={
        "API": "interface", "API server": "API service", "۱۲": "دوازده",
    })
    segments = [ScriptSegment("a", "API server API ۱۲"), ScriptSegment("b", "API")]
    before = [s.to_dict() for s in segments]
    units = audio.build_render_units(segments, speakers=[profile], language="fa")
    assert units[0].text == "API service interface دوازده."
    assert units[1].text == "API."
    assert [s.to_dict() for s in segments] == before


@pytest.mark.parametrize("text", ["نامدار", "نام‌ها", "نامِ", "نامَ", "نام\u200dها"])
def test_persian_dictionary_does_not_rewrite_partial_or_already_marked_word(text):
    entries = [{"term": "نام", "say": "نامِ", "match_case": False}]
    assert apply_pronunciations(text, entries) == text
    assert apply_pronunciations("نام خوب", entries) == "نامِ خوب"


@pytest.mark.parametrize("dictionary", [
    [], {"": "say"}, {"term": ""}, {"term": 1}, {1: "say"},
    {"a" * 101: "say"}, {"term": "a" * 101}, {f"term{i}": "say" for i in range(501)},
])
def test_invalid_dictionary_fails_instead_of_silent_fallback(configured, dictionary):
    settings, _ = configured
    with pytest.raises(ValidationError, match="pronunciation"):
        replace(settings, tts_pronunciation=dictionary)
    with pytest.raises(ValidationError, match="pronunciation"):
        replace(settings, speaker_pronunciations={"solo": dictionary})


@pytest.mark.parametrize("raw", ["not json", "[]", '{"term": 2}'])
def test_invalid_environment_dictionary_is_actionable(configured, monkeypatch, raw):
    monkeypatch.setenv("VOZONDA_CONTENT_TTS_PRONUNCIATION", raw)
    with pytest.raises(ValidationError):
        load_settings()


def test_environment_roundtrip_and_public_settings(configured, monkeypatch):
    monkeypatch.setenv("VOZONDA_CONTENT_TTS_PRONUNCIATION", '{"API":"ای پی آی"}')
    monkeypatch.setenv("VOZONDA_CONTENT_SPEAKER_PRONUNCIATIONS", '{"solo":{"API":"اِی پی آی"}}')
    settings = load_settings()
    assert settings.tts_pronunciation == {"API": "ای پی آی"}
    assert as_public_dict(settings)["speaker_pronunciations"] == {"solo": {"API": "اِی پی آی"}}


@pytest.mark.parametrize("async_driver", [False, True])
def test_render_artifact_and_only_changed_speaker_cache_invalidates(configured, async_driver):
    settings, store = configured
    renderer = RecordingRenderer()
    segments = [ScriptSegment("a", "API."), ScriptSegment("b", "API.")]
    profiles = [
        SpeakerProfile("a", "A", "lead", pronunciation={"API": "first"}),
        SpeakerProfile("b", "B", "host", pronunciation={"API": "second"}),
    ]

    def render(speakers):
        kwargs = {
            "run_id": "dictionary", "episode_id": "episode", "segments": segments,
            "renderer": renderer, "settings": settings, "store": store,
            "revision": "one", "speakers": speakers,
        }
        return asyncio.run(audio.render_episode_async(**kwargs)) if async_driver else audio.render_episode(**kwargs)

    render(profiles)
    assert renderer.texts == ["first.", "second."]
    _, cached = render(profiles)
    assert cached["reused"] == 2
    profiles[1].pronunciation = {"API": "third"}
    _, changed = render(profiles)
    assert renderer.texts == ["first.", "second.", "third."]
    assert (changed["rendered"], changed["reused"]) == (1, 1)
    plan = store.read_json("dictionary", changed["speech_plan"])
    assert plan["units"][1]["text"] == "third."
    assert plan["units"][1]["source_texts"] == ["API."]
    assert plan["units"][1]["source_indexes"] == [1]
    # Even a policy edit that leaves speech unchanged invalidates that speaker.
    profiles[1].pronunciation["unused"] = "explicit policy edit"
    _, edited = render(profiles)
    assert (edited["rendered"], edited["reused"]) == (1, 1)


@pytest.mark.asyncio
async def test_workflow_resume_changes_audio_not_paid_script_or_source(configured, tmp_path, monkeypatch):
    settings, store = configured
    source = tmp_path / "source.md"
    original = "# Source\n\nThe project improved delivery and reduced waste in 2020.\n"
    source.write_text(original, encoding="utf-8")
    renderer = RecordingRenderer()
    first = await workflows.run_workflow(source, settings=settings, store=store, renderer=renderer)
    script = store.read_json(first["run_id"], "script")
    stages = store.stages(first["run_id"])
    before = len(renderer.texts)

    async def forbidden(**kwargs):
        pytest.fail("pronunciation changes must not regenerate paid scripts")

    monkeypatch.setattr(workflows, "write_episode", forbidden)
    changed_settings = replace(settings, tts_pronunciation={"project": "programme"})
    changed = await workflows.run_workflow(
        source, settings=changed_settings, store=store, renderer=renderer, resume=True,
    )
    assert changed["audio_status"] == "done"
    assert len(renderer.texts) > before
    assert any("programme" in text for text in renderer.texts[before:])
    assert source.read_text(encoding="utf-8") == original
    assert store.read_json(first["run_id"], "script") == script
    assert changed["coverage"] == first["coverage"]
    assert store.stages(first["run_id"])["script"]["signature"] == stages["script"]["signature"]
    assert store.stages(first["run_id"])["audio"]["signature"] != stages["audio"]["signature"]
    assert changed["speakers"][0]["pronunciation"] == {"project": "programme"}
    plan = store.read_json(first["run_id"], changed["audio"][0]["speech_plan"])
    assert "programme" in plan["units"][0]["text"]
    assert "programme" not in " ".join(plan["units"][0]["source_texts"])
    after = len(renderer.texts)
    cached = await workflows.run_workflow(
        source, settings=changed_settings, store=store, renderer=renderer, resume=True,
    )
    assert cached["audio_status"] == "cached"
    assert len(renderer.texts) == after
    store.artifact_path(first["run_id"], cached["audio"][0]["speech_plan"]).unlink()
    rebuilt = await workflows.run_workflow(
        source, settings=changed_settings, store=store, renderer=renderer, resume=True,
    )
    assert rebuilt["audio_status"] == "done"
    assert store.read_json(first["run_id"], rebuilt["audio"][0]["speech_plan"])["units"]
    assert len(renderer.texts) == after, "missing speech plan must rebuild from valid audio segments"


def test_direct_renderer_resolves_settings_without_workflow_profiles(configured):
    settings, store = configured
    settings = replace(settings, tts_pronunciation={"API": "shared"}, speaker_pronunciations={
        "b": {"API": "second"},
    })
    renderer = RecordingRenderer()
    audio.render_episode(
        run_id="direct", episode_id="episode", store=store, renderer=renderer,
        settings=settings, revision="one",
        segments=[ScriptSegment("a", "API."), ScriptSegment("b", "API.")],
    )
    assert renderer.texts == ["shared.", "second."]
