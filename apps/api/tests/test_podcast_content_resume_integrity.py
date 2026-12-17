"""Episode resume and artifact integrity, with no models or network."""

import array
import asyncio
import math
import wave
from dataclasses import replace
from pathlib import Path

import pytest

from vozonda_api.podcast_content import audio, workflows
from vozonda_api.podcast_content.config import load_settings
from vozonda_api.podcast_content.models import ScriptSegment
from vozonda_api.podcast_content.store import ContentStore


class TestRenderer:
    __test__ = False
    name = "resume-test"
    state = "local"

    def __init__(self):
        self.calls = 0

    def available(self):
        return True

    def render(self, text, out_path):
        self.calls += 1
        with wave.open(str(out_path), "wb") as handle:
            handle.setnchannels(1)
            handle.setsampwidth(2)
            handle.setframerate(16000)
            handle.writeframes(array.array("h", (int(3000 * math.sin(i / 10)) for i in range(4000))).tobytes())


def setup_run(tmp_path, **overrides):
    source = tmp_path / "source.md"
    source.write_text("# Source\n\n" + "\n\n".join(
        f"## Chapter {i}\n\nThe sample grew {i + 10} percent in 2020. "
        f"The project improved delivery, reduced waste and protected quality in chapter {i}."
        for i in range(1, 5)
    ), encoding="utf-8")
    values = {
        "output_dir": tmp_path / "output", "db_path": tmp_path / "jobs.db", "language": "en",
        "llm_state": "simulated", "dry_run_voice": True, "speaker_mode": "single",
        "default_target_minutes": 0.2, "max_episodes": 50, "audio_format": "wav",
        "audio_min_seconds": 0.1, "audio_fade_ms": 0,
    }
    values.update(overrides)
    settings = replace(load_settings(), **values)
    return source, settings, ContentStore(settings.db_path, settings.output_dir)


@pytest.mark.asyncio
async def test_resume_reuses_audited_scripts_without_calling_writer(tmp_path, monkeypatch):
    source, settings, store = setup_run(tmp_path)
    first = await workflows.run_workflow(source, settings=settings, store=store)

    async def forbidden(**kwargs):
        pytest.fail("resume must not regenerate an unchanged episode")

    monkeypatch.setattr(workflows, "write_episode", forbidden)
    second = await workflows.run_workflow(source, settings=settings, store=store, resume=True)
    assert second["episodes"] == first["episodes"]
    assert all(report["ok"] for report in second["coverage"])


@pytest.mark.asyncio
async def test_interrupted_series_resumes_after_last_audited_episode(tmp_path, monkeypatch):
    source, settings, store = setup_run(tmp_path)
    original = workflows.write_episode
    completed = []

    async def interrupted(**kwargs):
        if completed:
            raise RuntimeError("interrupted second episode")
        result = await original(**kwargs)
        completed.append(kwargs["plan"].episode_id)
        return result

    monkeypatch.setattr(workflows, "write_episode", interrupted)
    with pytest.raises(RuntimeError, match="interrupted second"):
        await workflows.run_workflow(source, settings=settings, store=store, run_id="series")
    assert store.get_run("series")["status"] == "failed"

    async def remaining(**kwargs):
        assert kwargs["plan"].episode_id not in completed
        return await original(**kwargs)

    monkeypatch.setattr(workflows, "write_episode", remaining)
    result = await workflows.run_workflow(
        source, settings=settings, store=store, run_id="series", resume=True,
    )
    assert len(result["episodes"]) > 1
    assert result["status"] == "script_ready"


@pytest.mark.asyncio
async def test_audio_resume_preserves_links_and_rebuilds_deleted_export(tmp_path):
    source, settings, store = setup_run(tmp_path, dry_run_voice=False)
    renderer = TestRenderer()
    first = await workflows.run_workflow(source, settings=settings, store=store, renderer=renderer)
    calls = renderer.calls
    cached = await workflows.run_workflow(
        source, settings=settings, store=store, renderer=renderer, resume=True,
    )
    assert cached["audio_status"] == "cached"
    assert cached["audio"] == first["audio"]
    assert renderer.calls == calls
    Path(cached["audio"][0]["path"]).unlink()
    rebuilt = await workflows.run_workflow(
        source, settings=settings, store=store, renderer=renderer, resume=True,
    )
    assert rebuilt["audio_status"] == "done"
    assert all(Path(item["path"]).is_file() for item in rebuilt["audio"])
    assert renderer.calls == calls, "valid segment cache should survive a missing export"


@pytest.mark.asyncio
async def test_cancellation_marks_run_failed_and_propagates(tmp_path, monkeypatch):
    source, settings, store = setup_run(tmp_path)

    async def cancelled(**kwargs):
        raise asyncio.CancelledError()

    monkeypatch.setattr(workflows, "write_episode", cancelled)
    with pytest.raises(asyncio.CancelledError):
        await workflows.run_workflow(source, settings=settings, store=store, run_id="cancelled")
    assert store.get_run("cancelled")["status"] == "failed"
    assert store.stages("cancelled")["script"]["status"] == "failed"


@pytest.mark.asyncio
async def test_invalid_cached_script_is_regenerated(tmp_path):
    source, settings, store = setup_run(tmp_path)
    first = await workflows.run_workflow(source, settings=settings, store=store)
    store.write_json(first["run_id"], "episode-01-script", {"lines": [{"speaker": "unknown", "text": "Bad"}]})
    second = await workflows.run_workflow(source, settings=settings, store=store, resume=True)
    assert second["status"] == "script_ready"
    assert store.read_json(first["run_id"], "episode-01-script")["lines"][0]["speaker"] == "solo"


@pytest.mark.asyncio
async def test_speaker_dispatch_and_voice_specific_cache(tmp_path):
    _, settings, store = setup_run(tmp_path, speaker_voices={"a": "voice-one", "b": "voice-two"})
    seen = []

    class VoiceRenderer(TestRenderer):
        def render(self, text, out_path):
            pytest.fail("speaker-specific rendering must not use the generic path")

        def render_for_speaker(self, text, out_path, speaker):
            seen.append(speaker)
            TestRenderer.render(self, text, out_path)

    renderer = VoiceRenderer()
    kwargs = {
        "run_id": "voice-test", "episode_id": "episode", "store": store,
        "renderer": renderer, "revision": "one",
        "segments": [ScriptSegment("a", "First utterance."), ScriptSegment("b", "Second utterance.")],
    }
    await audio.render_episode_async(settings=settings, **kwargs)
    assert seen == ["a", "b"]
    changed = replace(settings, speaker_voices={"a": "voice-one", "b": "voice-three"})
    _, stats = await audio.render_episode_async(settings=changed, **kwargs)
    assert seen == ["a", "b", "b"]
    assert stats["rendered"] == 1
    assert stats["reused"] == 1
