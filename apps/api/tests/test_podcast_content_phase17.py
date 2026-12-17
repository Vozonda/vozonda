"""Phase 17: profiles, global plan, grounding, providers, mixer and benchmark."""

from __future__ import annotations

import asyncio
import io
import json
import math
import struct
import tracemalloc
import urllib.request
import wave
from dataclasses import replace
from pathlib import Path

import pytest

from vozonda_api.podcast_content import (
    BookCharter,
    ContentStore,
    EpisodePlan,
    EpisodeProfile,
    ValidationError,
    audit_coverage,
    audit_grounding,
    benchmark_renderer,
    build_charter,
    build_global_plan,
    build_inventory,
    episode_profile,
    load_settings,
    mix_music_bed,
    parse_markdown,
    parse_script_text,
    plan_full_content,
    resolve_speaker_mode,
    run_workflow,
    speaker_profiles,
    unsupported_names,
)
from vozonda_api.podcast_content.audio import fade_wav, qa_wav
from vozonda_api.podcast_content.models import ScriptSegment
from vozonda_api.podcast_content.tts_registry import (
    PROVIDERS,
    HttpTTSRenderer,
    capability_matrix,
    select_provider,
)


def _settings(tmp_path: Path, **overrides):
    base = load_settings()
    values = {
        "output_dir": tmp_path / "output",
        "db_path": tmp_path / "jobs.db",
        "dry_run_voice": True,
        "language": "en",
        "speaker_mode": "single",
        "audio_format": "wav",
        "audio_min_seconds": 0.1,
        "default_target_minutes": 5.0,
    }
    values.update(overrides)
    return replace(base, **values)


def _write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


def _document(sections: int = 2) -> str:
    parts = ["# Sample source", ""]
    for index in range(sections):
        parts.extend(
            [
                f"## Chapter {index + 1}",
                "",
                f"The key claim of chapter {index + 1} is that demand grew by {10 + index} percent in 2024.",
                "",
                f"For example, project {index + 1} cut cost by {20 + index} percent and kept quality.",
                "",
                f"However, limitation {index + 1} is that the sample stayed small and local.",
                "",
            ]
        )
    return "\n".join(parts)


class ToneRenderer:
    name = "tone-test"
    state = "local"

    def __init__(self) -> None:
        self.calls = 0

    def available(self) -> bool:
        return True

    def render(self, text: str, out_path: Path) -> None:
        self.calls += 1
        _tone_wav(out_path, seconds=0.2, amplitude=0.2)


def _tone_wav(path: Path, seconds: float, amplitude: float, frequency: float = 220.0) -> Path:
    rate = 16000
    frames = int(rate * seconds)
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        data = b"".join(
            struct.pack("<h", int(32767 * amplitude * math.sin(2 * math.pi * frequency * i / rate)))
            for i in range(frames)
        )
        handle.writeframes(data)
    return path


def _speech_then_silence(path: Path, seconds: float = 1.0) -> Path:
    rate = 16000
    frames = int(rate * seconds)
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        half = frames // 2
        speech = [
            struct.pack("<h", int(8000 * math.sin(2 * math.pi * 220 * i / rate)))
            for i in range(half)
        ]
        silence = [b"\x00\x00"] * (frames - half)
        handle.writeframes(b"".join(speech + silence))
    return path


def _rms(path: Path, start_s: float, end_s: float) -> float:
    return _rms_samples(_samples(path), start_s, end_s)


def _samples(path: Path) -> list[int]:
    with wave.open(str(path), "rb") as handle:
        raw = handle.readframes(handle.getnframes())
    return list(struct.unpack(f"<{len(raw) // 2}h", raw))


def _rms_samples(samples: list[int], start_s: float, end_s: float, rate: int = 16000) -> float:
    window = samples[int(start_s * rate) : int(end_s * rate)]
    return math.sqrt(sum(value * value for value in window) / max(1, len(window))) / 32768.0


def test_profiles_are_selectable_and_speakers_are_separate(tmp_path):
    settings = _settings(tmp_path, profile_id="brief", default_target_minutes=0.0)
    profile = episode_profile(settings, "full")
    assert isinstance(profile, EpisodeProfile)
    assert profile.profile_id == "brief"
    assert profile.target_minutes == 6.0

    speakers = speaker_profiles(settings, speaker_mode="dialog", multi_speaker_supported=True)
    assert [speaker.speaker_id for speaker in speakers] == ["a", "b"]
    assert speakers[0].to_dict()["role"] == "lead"

    with pytest.raises(ValidationError):
        episode_profile(replace(settings, profile_id="missing"), "full")


def test_dialog_downgrades_when_the_provider_has_one_voice(tmp_path):
    settings = _settings(tmp_path, speaker_mode="dialog")
    mode, note = resolve_speaker_mode(settings, multi_speaker_supported=False)
    assert mode == "single"
    assert note and "downgraded" in note
    speakers = speaker_profiles(settings, speaker_mode=mode, multi_speaker_supported=False)
    assert [speaker.speaker_id for speaker in speakers] == ["solo"]


@pytest.mark.asyncio
async def test_run_writes_global_plan_and_profiles(tmp_path):
    source = _write(tmp_path / "source.md", _document())
    settings = _settings(tmp_path, profile_id="explainer")
    manifest = await run_workflow(source, mode="full", settings=settings)

    store = ContentStore(settings.db_path, settings.output_dir)
    plan = store.read_json(manifest["run_id"], "global-plan")
    profiles = store.read_json(manifest["run_id"], "speaker-profiles")
    episode_profile_doc = store.read_json(manifest["run_id"], "episode-profile")
    assert plan["series_id"] == manifest["series_id"]
    assert plan["episode_order"] == manifest["episodes"]
    assert plan["arc"][0]["role"] == "opening"
    assert profiles[0]["speaker_id"] == "solo"
    assert episode_profile_doc["profile_id"] == "explainer"
    assert manifest["speaker_mode"] == "single"


def test_forbidden_topics_come_from_skipped_chapters(tmp_path):
    text = (
        "# Book\n\n## Rich chapter\n\nDemand grew 18 percent in 2024.\n\n"
        "For example, cost fell by 20 percent.\n\n"
        "## Acknowledgements\n\nThanks to the many readers who helped.\n"
    )
    source = parse_markdown(text, source_id="SRC-FORBID")
    items = build_inventory(source)
    charter, decisions = build_charter(source, items, _settings(tmp_path))
    assert any(
        decision["decision"] == "skipped" for decision in decisions.values()
    )
    assert "Acknowledgements" in charter.forbidden_to_introduce


def test_global_plan_separates_merged_from_dropped_sections(tmp_path):
    source = parse_markdown(_document(1), source_id="SRC-PLAN")
    charter = BookCharter(
        book_id="BOOK-1",
        title="Book",
        central_problem="p",
        promise="q",
        audience="a",
        prerequisite="r",
        section_decisions={
            "SEC-skip": {"decision": "skipped"},
            "SEC-merge": {"decision": "merged_with_other_section"},
            "SEC-keep": {"decision": "selected"},
        },
    )
    plan = EpisodePlan(
        episode_id="EP-1",
        title="Opening",
        order_index=0,
        section_ids=["SEC-merge", "SEC-keep"],
    )
    sequence = build_global_plan([plan], source=source, mode="book", charter=charter)
    assert sequence.dropped_sections == ["SEC-skip"]
    assert sequence.merged_sections == ["SEC-merge"]
    assert sequence.decision_order == ["SEC-skip", "SEC-merge", "SEC-keep"]
    assert sequence.arc[0]["role"] == "opening"


def test_episode_part_marker_follows_the_script_language(tmp_path):
    source = parse_markdown(_document(2), source_id="SRC-PARTS")
    items = build_inventory(source)
    plans = plan_full_content(
        items,
        sections=source.sections,
        source_id="SRC-PARTS",
        target_minutes=0.5,
        words_per_minute=100,
        max_episodes=6,
        language="fa",
    )
    assert len(plans) >= 2
    assert plans[1].title.endswith("(بخش 2)")
    assert "part" not in plans[1].title


def test_episode_label_numbers_are_not_hallucinations():
    segments = [ScriptSegment(speaker="solo", text="This is part 2 of the series.")]
    source = "Demand grew 18 percent in 2024."
    assert audit_coverage(segments, [], source_text=source).number_violations == ["2"]
    allowed = audit_coverage(
        segments, [], source_text=source, allowed_numbers={"2"}
    )
    assert allowed.number_violations == []
    invented = [ScriptSegment(speaker="solo", text="Revenue reached 97 million.")]
    assert audit_coverage(
        invented, [], source_text=source, allowed_numbers={"2"}
    ).number_violations == ["97"]


def test_grounding_guard_finds_an_invented_name_and_claim():
    source = "Demand grew 18 percent in 2024. The sample stayed small."
    good = [ScriptSegment(speaker="solo", text="Demand grew 18 percent in 2024.")]
    assert audit_grounding(good, source)["ok"] is True

    bad = [
        ScriptSegment(
            speaker="solo",
            text="The report says Alice proved that the market collapsed because the board ignored the warning.",
        )
    ]
    findings = audit_grounding(bad, source)
    assert "Alice" in findings["unsupported_names"]
    assert findings["ungrounded_claims"]
    assert findings["ok"] is False
    assert unsupported_names(source, "In 2024 Demand grew.", allowed={"In"}) == []


def test_script_parser_reads_pause_music_and_sfx():
    text = (
        "# intro\n"
        "Solo: Demand grew eight percent.\n"
        "[[pause:600]]\n"
        "[[music:theme]]\n"
        "solo: The second point is smaller.\n"
        "[[sfx:whoosh]]\n"
    )
    parsed = parse_script_text(text, allowed_speakers=["solo"], episode_id="EP-1")
    assert [segment.speaker for segment in parsed.segments] == ["solo", "solo"]
    assert parsed.segments[0].pause_ms == 600
    assert [directive.kind for directive in parsed.directives] == ["pause", "music", "sfx"]
    assert parsed.directives[1].value == "theme"

    with pytest.raises(ValidationError):
        parse_script_text("a: hello", allowed_speakers=["solo"])


def test_fade_and_ducking_change_edges_and_the_bed(tmp_path):
    speech = _speech_then_silence(tmp_path / "speech.wav")
    music = _tone_wav(tmp_path / "music.wav", seconds=1.0, amplitude=0.2)
    out = tmp_path / "mixed.wav"
    result = mix_music_bed(
        speech, music, out, music_db=-6.0, duck_db=-14.0, fade_ms=100, duck_window_ms=50
    )
    assert result["duration_s"] == pytest.approx(1.0, abs=0.01)
    assert qa_wav(out).ok
    mixed_samples = _samples(out)
    speech_samples = _samples(speech)
    music_only = [mixed - spoken for mixed, spoken in zip(mixed_samples, speech_samples)]
    ducked = _rms_samples(music_only, 0.1, 0.4)
    unducked = _rms_samples(music_only, 0.55, 0.8)
    assert ducked < unducked

    faded = tmp_path / "faded.wav"
    faded.write_bytes(out.read_bytes())
    fade_wav(faded, 200)
    assert _rms(faded, 0.0, 0.02) < _rms(faded, 0.4, 0.6)


def test_provider_registry_rejects_an_incompatible_language(tmp_path):
    matrix = {entry["provider_id"]: entry for entry in capability_matrix(_settings(tmp_path))}
    assert matrix["piper"]["languages"] == "any"
    assert matrix["piper"]["license"]
    assert "subprocess" in matrix["piper"]["permissions"]
    assert matrix["kokoro"]["supports_language"] is True
    settings = _settings(tmp_path, language="fa", tts_engine="kokoro")
    provider, reason = select_provider(settings)
    assert provider is None
    assert "does not support language" in reason

    settings = _settings(tmp_path, tts_engine="not-a-provider")
    provider, reason = select_provider(settings)
    assert provider is None and "unknown TTS provider" in reason
    assert PROVIDERS["piper"].multi_speaker is False


def test_http_renderer_posts_an_openai_payload(tmp_path, monkeypatch):
    fixture = _tone_wav(tmp_path / "fixture.wav", seconds=0.1, amplitude=0.1).read_bytes()
    requests = []

    def urlopen(request, *, timeout):
        requests.append(request)
        assert timeout == 60.0
        return io.BytesIO(fixture)

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    renderer = HttpTTSRenderer(
        base_url="http://127.0.0.1/v1/audio/speech",
        model="test-model",
        voice="test-voice",
        key="test-key",
        name="stub-cloud",
    )
    target = tmp_path / "cloud.wav"
    renderer.render("hello from the renderer", target)
    assert qa_wav(target).ok
    assert target.read_bytes() == fixture
    assert len(requests) == 1
    assert requests[0].get_method() == "POST"
    assert requests[0].full_url == renderer.base_url
    assert json.loads(requests[0].data) == {
        "input": "hello from the renderer", "response_format": "wav",
        "model": "test-model", "voice": "test-voice",
    }
    assert requests[0].get_header("Authorization") == "Bearer test-key"


@pytest.mark.asyncio
async def test_lint_is_reused_in_the_run_manifest(tmp_path):
    source = _write(tmp_path / "source.md", _document())
    manifest = await run_workflow(source, mode="full", settings=_settings(tmp_path))
    assert manifest["lint"]
    assert "stats" in manifest["lint"][0]
    assert "turns" in manifest["lint"][0]["stats"]
    assert manifest["lint"][0]["stats"]["dialogue_metrics"] == "not_applicable_single_speaker"
    assert not any("other speaker" in w for w in manifest["lint"][0]["warnings"])
    report = Path(manifest["report"]).read_text(encoding="utf-8")
    assert "script lint warnings" in report


def test_benchmark_reports_time_and_ram(tmp_path):
    result = benchmark_renderer(ToneRenderer(), "benchmark text", tmp_path / "bench", repeats=2)
    assert result["renderer"] == "tone-test"
    assert result["repeats"] == 2
    assert result["seconds_avg"] >= 0
    assert result["ram_peak_mb"] >= 0
    assert result["listening_checklist"]
    assert qa_wav(tmp_path / "bench" / "bench-00.wav").ok


@pytest.mark.asyncio
async def test_two_concurrent_runs_stay_under_memory_budget(tmp_path):
    first = _write(tmp_path / "first.md", _document(sections=2))
    second = _write(tmp_path / "second.md", _document(sections=3))
    settings = _settings(tmp_path)
    tracemalloc.start()
    try:
        await asyncio.gather(
            run_workflow(first, mode="full", settings=settings, run_id="mem-a"),
            run_workflow(second, mode="full", settings=settings, run_id="mem-b"),
        )
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak / 1048576 < 400, f"peak {peak / 1048576:.1f} MB"


@pytest.mark.asyncio
async def test_bilingual_source_keeps_zwnj_and_proper_nouns(tmp_path):
    text = (
        "# منبع دوزبانه\n\n"
        "## بخش اول\n\n"
        "شرکت Vozonda در سال 2024 رشد ۱۸ درصدی داشت و این روند ادامه می‌یابد.\n\n"
        "For example, Vozonda cut cost by 20 percent and kept quality.\n"
    )
    source = _write(tmp_path / "bilingual.md", text)
    settings = _settings(tmp_path, language="fa")
    manifest = await run_workflow(source, mode="full", settings=settings)
    assert manifest["status"] == "script_ready"
    store = ContentStore(settings.db_path, settings.output_dir)
    script = " ".join(seg["text"] for seg in store.read_json(manifest["run_id"], "script"))
    assert "می‌یابد" in script
    assert "Vozonda" in script
