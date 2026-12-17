"""Fault injection for the content engine (PHASE 16).

Each test breaks one real failure mode: a killed stage, a corrupted cached
segment, a missing file at assembly time, a full disk and two runs at once.
None of them may report success.
"""

import asyncio
from dataclasses import replace
from pathlib import Path

import pytest

from vozonda_api.podcast_content import ContentStore, load_settings, run_workflow
from vozonda_api.podcast_content import audio as audio_mod
from vozonda_api.podcast_content.errors import AudioError


def _settings(tmp_path: Path, **overrides):
    base = load_settings()
    values = {
        "output_dir": tmp_path / "output",
        "db_path": tmp_path / "content.db",
        "dry_run_voice": False,
        "language": "en",
        "speaker_mode": "single",
        "audio_format": "wav",
        "audio_min_seconds": 0.1,
        "default_target_minutes": 10.0,
    }
    values.update(overrides)
    return replace(base, **values)


def _document(tag: str = "one", sections: int = 2) -> str:
    parts = [f"# Source {tag}", ""]
    for index in range(sections):
        parts.extend(
            [
                f"## Chapter {index + 1}",
                "",
                f"Claim {index + 1} of {tag} is that demand grew by {10 + index} percent.",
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
        import wave

        self.calls += 1
        out_path.parent.mkdir(parents=True, exist_ok=True)
        rate = 16000
        with wave.open(str(out_path), "wb") as handle:
            handle.setnchannels(1)
            handle.setsampwidth(2)
            handle.setframerate(rate)
            handle.writeframes(
                b"".join(
                    struct.pack("<h", int(6000 * math.sin(2 * math.pi * 220 * i / rate)))
                    for i in range(int(rate * 0.25))
                )
            )


class FullDiskRenderer(ToneRenderer):
    name = "full-disk"

    def render(self, text: str, out_path: Path) -> None:
        self.calls += 1
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(b"")
        raise OSError(28, "No space left on device")


@pytest.mark.asyncio
async def test_killed_audio_stage_resumes_without_redoing_the_script(tmp_path):
    source = tmp_path / "source.md"
    source.write_text(_document(), encoding="utf-8")
    settings = _settings(tmp_path)
    first_renderer = ToneRenderer()
    first = await run_workflow(source, mode="full", settings=settings, renderer=first_renderer)
    assert first["status"] == "done"
    script_calls = first_renderer.calls

    store = ContentStore(settings.db_path, settings.output_dir)
    store.set_stage(first["run_id"], "audio", "running")
    store.set_run_status(first["run_id"], "failed", stage="audio")

    second_renderer = ToneRenderer()
    second = await run_workflow(
        source, mode="full", settings=settings, renderer=second_renderer, resume=True
    )
    assert second["status"] == "done"
    # The audio stage was interrupted, so it runs again, but every rendered
    # utterance is still in the cache: the voice is not paid for twice.
    assert second["audio_status"] == "done"
    assert second_renderer.calls == 0
    assert script_calls > 0


@pytest.mark.asyncio
async def test_zero_byte_cached_segment_is_rerendered(tmp_path):
    source = tmp_path / "source.md"
    source.write_text(_document(), encoding="utf-8")
    settings = _settings(tmp_path)
    first = await run_workflow(source, mode="full", settings=settings, renderer=ToneRenderer())
    assert first["audio_status"] == "done"

    segments = sorted((tmp_path / "output" / "content" / first["run_id"] / "segments").rglob("*.wav"))
    assert segments
    for path in segments:
        path.write_bytes(b"")

    store = ContentStore(settings.db_path, settings.output_dir)
    store.set_stage(first["run_id"], "audio", "running")
    second_renderer = ToneRenderer()
    second = await run_workflow(
        source, mode="full", settings=settings, renderer=second_renderer, resume=True
    )
    assert second["audio_status"] == "done"
    assert second_renderer.calls == len(segments)


@pytest.mark.asyncio
async def test_full_disk_fails_the_run_and_keeps_the_error(tmp_path):
    source = tmp_path / "source.md"
    source.write_text(_document(), encoding="utf-8")
    settings = _settings(tmp_path)
    with pytest.raises(AudioError):
        await run_workflow(source, mode="full", settings=settings, renderer=FullDiskRenderer())

    store = ContentStore(settings.db_path, settings.output_dir)
    runs = store.list_runs()
    assert runs and runs[0]["status"] == "failed"
    stage = store.get_stage(runs[0]["id"], "audio")
    assert stage["status"] == "failed"
    assert "No space left" in stage["detail"]
    assert not list((tmp_path / "output" / "content" / runs[0]["id"] / "audio").glob("*.wav"))


@pytest.mark.asyncio
async def test_two_runs_at_the_same_time_stay_separate(tmp_path):
    first_source = tmp_path / "a.md"
    second_source = tmp_path / "b.md"
    first_source.write_text(_document("alpha"), encoding="utf-8")
    second_source.write_text(_document("beta"), encoding="utf-8")
    settings = _settings(tmp_path)

    first, second = await asyncio.gather(
        run_workflow(first_source, mode="full", settings=settings, renderer=ToneRenderer()),
        run_workflow(second_source, mode="full", settings=settings, renderer=ToneRenderer()),
    )
    assert first["run_id"] != second["run_id"]
    assert first["status"] == "done" and second["status"] == "done"
    store = ContentStore(settings.db_path, settings.output_dir)
    assert len(store.list_runs()) == 2
    for run in (first, second):
        assert Path(run["audio"][0]["path"]).is_file()


def test_assembly_refuses_a_missing_segment(tmp_path):
    settings = _settings(tmp_path)
    with pytest.raises(AudioError):
        audio_mod.assemble_episode(
            paths=[tmp_path / "gone.wav"],
            out_dir=tmp_path / "audio",
            base_name="EP-x",
            settings=settings,
        )


def test_final_audio_shorter_than_the_floor_is_refused(tmp_path):
    existing = tmp_path / "short.wav"
    ToneRenderer().render("x", existing)
    settings = _settings(tmp_path, audio_min_seconds=60.0)
    with pytest.raises(AudioError):
        audio_mod.assemble_episode(
            paths=[existing],
            out_dir=tmp_path / "audio",
            base_name="EP-short",
            settings=settings,
        )
