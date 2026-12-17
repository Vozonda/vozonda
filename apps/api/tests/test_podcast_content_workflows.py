import re
import wave
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from vozonda_api.podcast_content import (
    BookCharter,
    ContentStore,
    ProviderUnknown,
    ValidationError,
    audit_coverage,
    build_charter,
    build_inventory,
    chunk_source,
    empty_memory,
    load_settings,
    number_violations,
    parse_markdown,
    plan_book_episodes,
    plan_full_content,
    qa_wav,
    revise_for_coverage,
    run_workflow,
    update_memory,
    validate_script,
)
from vozonda_api.podcast_content.llm import LLMClient
from vozonda_api.podcast_content.models import ScriptSegment


def _settings(tmp_path: Path, **overrides):
    base = load_settings()
    values = {
        "output_dir": tmp_path / "output",
        "db_path": tmp_path / "content.db",
        "dry_run_voice": True,
        "language": "en",
        "speaker_mode": "single",
        "audio_format": "wav",
        "audio_min_seconds": 0.1,
        "default_target_minutes": 10.0,
    }
    values.update(overrides)
    return replace(base, **values)


def _write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


def _document(sections: int = 4) -> str:
    parts = ["# Sample source", ""]
    for index in range(sections):
        parts.extend(
            [
                f"## Chapter {index + 1}",
                "",
                f"The key claim of chapter {index + 1} is that demand grew by {10 + index} percent in 2020.",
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
        import math
        import struct

        self.calls += 1
        out_path.parent.mkdir(parents=True, exist_ok=True)
        rate = 16000
        frames = int(rate * 0.25)
        with wave.open(str(out_path), "wb") as handle:
            handle.setnchannels(1)
            handle.setsampwidth(2)
            handle.setframerate(rate)
            data = b"".join(
                struct.pack("<h", int(6000 * math.sin(2 * math.pi * 220 * i / rate)))
                for i in range(frames)
            )
            handle.writeframes(data)


def _silent_wav(path: Path, seconds: float = 0.3) -> Path:
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(16000)
        handle.writeframes(b"\x00\x00" * int(16000 * seconds))
    return path


@pytest.mark.asyncio
async def test_full_content_run_covers_every_required_item(tmp_path):
    source = _write(tmp_path / "source.md", _document())
    settings = _settings(tmp_path)
    manifest = await run_workflow(source, mode="full", settings=settings)

    assert manifest["status"] == "script_ready"
    assert manifest["audio_status"] == "skipped"
    assert manifest["llm_state"] == "simulated"
    assert manifest["simulated_llm"] is True
    assert manifest["inventory_items"] > 0
    for report in manifest["coverage"]:
        assert report["missed"] == 0
        assert report["total_required"] == report["covered"]
        assert report["number_violations"] == []
    assert Path(manifest["report"]).is_file()


@pytest.mark.asyncio
async def test_long_content_becomes_more_episodes(tmp_path):
    source = _write(tmp_path / "long.md", _document(sections=8))
    settings = _settings(tmp_path, default_target_minutes=0.5, max_episodes=80)
    manifest = await run_workflow(source, mode="full", settings=settings)
    assert len(manifest["episodes"]) > 1


@pytest.mark.asyncio
async def test_book_mode_records_reasons_and_series_memory(tmp_path):
    text = _document(sections=3) + "\n## Appendix\n\nA short remark.\n"
    source = _write(tmp_path / "book.md", text)
    settings = _settings(tmp_path, book_skip_threshold=0.25, book_merge_threshold=0.6)
    manifest = await run_workflow(source, mode="book", settings=settings)
    store = ContentStore(settings.db_path, settings.output_dir)
    charter = store.read_json(manifest["run_id"], "book-charter")
    decisions = store.read_json(manifest["run_id"], "book-decisions")
    memory = store.read_json(manifest["run_id"], "series-memory")

    assert charter["must_cover"]
    assert all("reason" in value for value in decisions.values())
    assert memory["episodes"]
    assert memory["covered_sections"]
    assert manifest["status"] == "script_ready"


@pytest.mark.asyncio
async def test_audio_run_caches_segments_on_resume(tmp_path):
    source = _write(tmp_path / "source.md", _document(sections=3))
    settings = _settings(tmp_path, dry_run_voice=False, audio_format="wav")
    first_renderer = ToneRenderer()
    first = await run_workflow(source, mode="full", settings=settings, renderer=first_renderer)
    assert first["status"] == "done"
    assert first["audio_status"] == "done"
    assert first_renderer.calls > 0
    assert all(Path(item["path"]).is_file() for item in first["audio"])

    second_renderer = ToneRenderer()
    second = await run_workflow(
        source, mode="full", settings=settings, renderer=second_renderer, resume=True
    )
    assert second["status"] == "done"
    assert second["audio_status"] == "cached"
    assert second_renderer.calls == 0


def test_coverage_revision_adds_missing_item():
    source = parse_markdown(_document(sections=1), source_id="SRC-1")
    source.chunks = chunk_source(source.sections)
    items = build_inventory(source)
    plans = plan_full_content(
        items,
        sections=source.sections,
        source_id="SRC-1",
        target_minutes=10,
        words_per_minute=145,
        max_episodes=5,
    )
    segments = [ScriptSegment(speaker="solo", text="An unrelated welcome.", episode_id=plans[0].episode_id)]
    report = audit_coverage(segments, items, source_text=source.text)
    assert report.missed > 0
    revised, after = revise_for_coverage(
        segments, report, items, plans[0], _settings(Path.cwd()), source_text=source.text
    )
    assert after.missed == 0
    assert len(revised) > len(segments)


def test_script_contract_rejects_unknown_speaker():
    with pytest.raises(ValidationError):
        validate_script([{"speaker": "narrator", "text": "Hello"}], ["solo"])


def test_number_guard_catches_changed_stat():
    assert number_violations("cost fell 42 percent in 2020", "cost fell 43 percent") == ["43"]
    assert number_violations("cost fell 42 percent", "cost fell 42 percent") == []


def test_assembly_accepts_segments_of_different_lengths(tmp_path):
    from vozonda_api.podcast_content.audio import concat_wavs

    first = tmp_path / "first.wav"
    second = tmp_path / "second.wav"
    ToneRenderer().render("one", first)
    with wave.open(str(second), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(16000)
        handle.writeframes(b"\x10\x00" * 8000)
    out = concat_wavs([first, second], tmp_path / "joined.wav")
    assert qa_wav(out).duration_s > qa_wav(first).duration_s


def test_audio_qa_rejects_silence_and_accepts_tone(tmp_path):
    silent = qa_wav(_silent_wav(tmp_path / "silent.wav"))
    assert not silent.ok
    assert silent.silence
    tone_path = tmp_path / "tone.wav"
    ToneRenderer().render("hello", tone_path)
    tone = qa_wav(tone_path)
    assert tone.ok
    assert tone.duration_s > 0


@pytest.mark.asyncio
async def test_read_timeout_is_unknown_and_not_retried(tmp_path, monkeypatch):
    settings = _settings(tmp_path, llm_state="local", llm_retries=2, llm_timeout_s=1)
    monkeypatch.setenv("VOZONDA_CONTENT_LLM_BASE", "http://127.0.0.1:9/v1")
    monkeypatch.setenv("VOZONDA_CONTENT_LLM_MODEL", "test-model")
    calls = {"count": 0}

    async def handler(request):
        calls["count"] += 1
        raise httpx.ReadTimeout("timeout", request=request)

    client = LLMClient(settings, transport=httpx.MockTransport(handler))

    async def no_sleep(_seconds):
        return None

    client._sleep = no_sleep
    with pytest.raises(ProviderUnknown):
        await client.call_json(
            task="episode",
            prompt="p",
            system="s",
            validate=lambda value: value,
        )
    assert calls["count"] == 1


@pytest.mark.asyncio
async def test_known_server_error_is_retried(tmp_path, monkeypatch):
    settings = _settings(tmp_path, llm_state="local", llm_retries=1)
    monkeypatch.setenv("VOZONDA_CONTENT_LLM_BASE", "http://127.0.0.1:9/v1")
    monkeypatch.setenv("VOZONDA_CONTENT_LLM_MODEL", "test-model")
    calls = {"count": 0}

    async def handler(request):
        calls["count"] += 1
        if calls["count"] == 1:
            return httpx.Response(503, json={"error": "busy"})
        return httpx.Response(
            200, json={"choices": [{"message": {"content": '{"ok": true}'}}]}
        )

    client = LLMClient(settings, transport=httpx.MockTransport(handler))

    async def no_sleep(_seconds):
        return None

    client._sleep = no_sleep
    result = await client.call_json(
        task="episode",
        prompt="p",
        system="s",
        validate=lambda value: value,
    )
    assert result == {"ok": True}
    assert calls["count"] == 2


@pytest.mark.asyncio
async def test_gateway_headers_and_error_body_are_configurable(tmp_path, monkeypatch):
    settings = _settings(
        tmp_path,
        llm_state="external",
        llm_retries=0,
        llm_key_env="TEST_CONTENT_KEY",
        llm_headers={"User-Agent": "client/1.0", "x-app": "cli"},
    )
    monkeypatch.setenv("VOZONDA_CONTENT_LLM_BASE", "http://127.0.0.1:9/v1")
    monkeypatch.setenv("VOZONDA_CONTENT_LLM_MODEL", "test-model")
    monkeypatch.setenv("TEST_CONTENT_KEY", "secret-value")
    seen = {}

    async def handler(request):
        seen["user_agent"] = request.headers.get("user-agent")
        seen["app"] = request.headers.get("x-app")
        seen["authorization"] = request.headers.get("authorization")
        return httpx.Response(400, json={"error": {"code": "blocked", "message": "boom"}})

    client = LLMClient(settings, transport=httpx.MockTransport(handler))
    with pytest.raises(Exception) as excinfo:
        await client.call_json(task="t", prompt="p", system="s", validate=lambda v: v)
    assert seen["user_agent"] == "client/1.0"
    assert seen["app"] == "cli"
    assert seen["authorization"] == "Bearer secret-value"
    assert "boom" in str(excinfo.value)


def test_speaker_ids_are_matched_case_insensitively():
    segments = validate_script(
        [{"speaker": "Solo", "text": "Hello."}, {"speaker": "solo", "text": "Again."}],
        ["solo"],
    )
    assert [segment.speaker for segment in segments] == ["solo", "solo"]
    with pytest.raises(ValidationError):
        validate_script([{"speaker": "host", "text": "Hello."}], ["solo"])


@pytest.mark.asyncio
async def test_request_id_is_sent_and_unknown_is_not_resent(tmp_path, monkeypatch):
    settings = _settings(tmp_path, llm_state="external", llm_retries=0)
    monkeypatch.setenv("VOZONDA_CONTENT_LLM_BASE", "http://127.0.0.1:9/v1")
    monkeypatch.setenv("VOZONDA_CONTENT_LLM_MODEL", "test-model")
    store = ContentStore(tmp_path / "content.db", tmp_path / "out")
    store.create_run("run-1", mode="full", source_id="S1", source_hash="h", settings={})
    seen = {"count": 0, "key": None}

    async def handler(request):
        seen["count"] += 1
        seen["key"] = request.headers.get("idempotency-key")
        raise httpx.ReadTimeout("timeout", request=request)

    client = LLMClient(
        settings, transport=httpx.MockTransport(handler), store=store, run_id="run-1"
    )

    async def no_sleep(_seconds):
        return None

    client._sleep = no_sleep

    with pytest.raises(ProviderUnknown):
        await client.call_json(task="episode", prompt="p", system="s", validate=lambda v: v)
    assert seen["key"]
    assert store.request_status(seen["key"]) == "UNKNOWN"

    # A second run must stop before the provider sees the request again.
    again = LLMClient(
        settings, transport=httpx.MockTransport(handler), store=store, run_id="run-1"
    )
    with pytest.raises(ProviderUnknown):
        await again.call_json(task="episode", prompt="p", system="s", validate=lambda v: v)
    assert seen["count"] == 1


@pytest.mark.asyncio
async def test_full_content_with_eight_topics_keeps_every_point(tmp_path):
    """A source with 8 topics, examples, stats and arguments loses no point."""
    parts = ["# Eight topics", ""]
    for index in range(1, 9):
        parts.extend(
            [
                f"## Topic {index}",
                "",
                f"Claim {index}: adoption rose by {30 + index} percent in 2021.",
                "",
                f"Example {index}: team {index} cut waiting time by {40 + index} percent.",
                "",
                f"Argument {index}: the gain comes from shorter reviews, not more staff.",
                "",
            ]
        )
    text = "\n".join(parts)
    source = _write(tmp_path / "eight.md", text)
    settings = _settings(tmp_path, default_target_minutes=2.0, max_episodes=40)
    manifest = await run_workflow(source, mode="full", settings=settings)

    assert manifest["inventory_items"] >= 8
    assert manifest["coverage"]
    for report in manifest["coverage"]:
        assert report["missed"] == 0
        assert report["total_required"] == report["covered"]

    store = ContentStore(settings.db_path, settings.output_dir)
    script = " ".join(seg["text"] for seg in store.read_json(manifest["run_id"], "script"))
    for index in range(1, 9):
        assert str(30 + index) in script, f"stat from topic {index} is missing"
        assert str(40 + index) in script, f"example number from topic {index} is missing"


@pytest.mark.asyncio
async def test_script_keeps_every_number_inside_the_source(tmp_path):
    """Numbers in the script come from the source, never from outside it."""
    text = _document(sections=4)
    source = _write(tmp_path / "numbers.md", text)
    settings = _settings(tmp_path)
    manifest = await run_workflow(source, mode="full", settings=settings)
    store = ContentStore(settings.db_path, settings.output_dir)
    script = " ".join(seg["text"] for seg in store.read_json(manifest["run_id"], "script"))

    in_source = set(re.findall(r"\d+(?:\.\d+)?", text))
    in_script = set(re.findall(r"\d+(?:\.\d+)?", script))
    assert in_script <= in_source, f"invented numbers: {sorted(in_script - in_source)}"


@pytest.mark.asyncio
async def test_unicode_source_and_output_paths(tmp_path):
    folder = tmp_path / "منبع فارسی"
    folder.mkdir()
    source = _write(folder / "منبع.md", _document(sections=2))
    settings = _settings(tmp_path, output_dir=tmp_path / "خروجی نهایی")
    manifest = await run_workflow(source, mode="full", settings=settings)
    assert manifest["status"] == "script_ready"
    assert Path(manifest["report"]).is_file()


def test_book_charter_merges_a_duplicate_chapter(tmp_path):
    text = (
        "# Book\n\n## One\n\nDemand grew 18 percent in 2024.\n\n"
        "## Two\n\nDemand grew 18 percent in 2024.\n"
    )
    source = parse_markdown(text, source_id="SRC-DUP")
    source.chunks = chunk_source(source.sections)
    items = build_inventory(source)
    charter, decisions = build_charter(source, items, _settings(tmp_path))
    reasons = [value["reason"] for value in decisions.values()]
    assert any("duplicate of section" in reason for reason in reasons)
    assert len(charter.valuable_sections) == 1


def test_book_memory_resolves_and_opens_loops(tmp_path):
    parts = ["# Book", ""]
    for index in range(3):
        parts.extend(
            [
                f"## Part {index + 1}",
                "",
                f"The claim of part {index + 1} is that demand grew {10 + index} percent in 2020.",
                f"However, part {index + 1} only held for small teams with 5 people.",
                f"For example, part {index + 1} cut cost by {20 + index} percent.",
                f"In conclusion, part {index + 1} changed the process in 2021.",
                "",
            ]
        )
    source = parse_markdown("\n".join(parts), source_id="SRC-LOOP")
    source.chunks = chunk_source(source.sections)
    items = build_inventory(source)
    charter, _decisions = build_charter(source, items, _settings(tmp_path))
    plans = plan_book_episodes(
        selected_sections=[s for s in source.sections if s.section_id in charter.valuable_sections],
        items=items,
        source_id="SRC-LOOP",
        target_minutes=0.5,
        words_per_minute=145,
        max_episodes=20,
    )
    assert len(plans) >= 2
    assert plans[0].open_loops_out == [plans[1].title]
    memory = empty_memory(charter.book_id)
    memory = update_memory(
        memory,
        plan=plans[0],
        segments=[ScriptSegment(speaker="solo", text="part one")],
        covered_sections=[],
        introduced_terms=[],
        source_hash="h",
    )
    assert plans[1].title in memory.open_loops
    memory = update_memory(
        memory,
        plan=plans[1],
        segments=[ScriptSegment(speaker="solo", text="part two")],
        covered_sections=[],
        introduced_terms=[],
        source_hash="h",
    )
    assert plans[1].title in memory.resolved_loops


def test_charter_audit_flags_forbidden_and_missing(tmp_path):
    from vozonda_api.podcast_content.coverage import audit_charter

    source = parse_markdown(_document(sections=1), source_id="SRC-C")
    source.chunks = chunk_source(source.sections)
    items = build_inventory(source)
    charter = BookCharter(
        book_id="b",
        title="t",
        central_problem="",
        promise="",
        audience="",
        prerequisite="",
        must_cover=[items[0].item_id],
        forbidden_to_introduce=["quantum"],
    )
    findings = audit_charter(
        [ScriptSegment(speaker="solo", text="an unrelated quantum claim")], charter, items
    )
    assert findings["forbidden_present"] == ["quantum"]
    assert findings["missing_must_cover"] == [items[0].item_id]


@pytest.mark.asyncio
async def test_text_change_rerenders_only_changed_segment(tmp_path):
    from vozonda_api.podcast_content.audio import render_episode

    settings = _settings(tmp_path, dry_run_voice=False, audio_format="wav")
    store = ContentStore(settings.db_path, settings.output_dir)
    store.create_run("r1", mode="full", source_id="S", source_hash="h", settings={})
    segments = [
        ScriptSegment(speaker="a", text="first line stays.", episode_id="EP"),
        ScriptSegment(speaker="b", text="second line stays.", episode_id="EP"),
    ]
    first = ToneRenderer()
    render_episode(
        run_id="r1",
        episode_id="EP",
        segments=segments,
        store=store,
        renderer=first,
        settings=settings,
        revision="r1",
    )
    assert first.calls == 2
    segments[1].text = "second line changed."
    second = ToneRenderer()
    render_episode(
        run_id="r1",
        episode_id="EP",
        segments=segments,
        store=store,
        renderer=second,
        settings=settings,
        revision="r2",
    )
    assert second.calls == 1


def test_cli_runs_and_lists_status(tmp_path, monkeypatch):
    monkeypatch.setenv("VOZONDA_CONTENT_OUTPUT", str(tmp_path / "out"))
    monkeypatch.setenv("VOZONDA_DB", str(tmp_path / "jobs.db"))
    monkeypatch.setenv("VOZONDA_CONTENT_DRY_RUN_VOICE", "true")
    monkeypatch.setenv("VOZONDA_CONTENT_LANGUAGE", "en")
    monkeypatch.setenv("VOZONDA_CONTENT_TTS_STATE", "simulated")
    source = _write(tmp_path / "cli.md", _document(sections=1))
    from vozonda_api.podcast_content.cli import main

    assert main(["run", str(source), "--mode", "full"]) == 0
    assert main(["status"]) == 0
