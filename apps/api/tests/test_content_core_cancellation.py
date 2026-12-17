"""Content/core failure and cancellation contracts, without real subprocesses."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from vozonda_api import pipeline, providers
from vozonda_api.plugins import registry
from vozonda_api.podcast_content import audio
from vozonda_api.podcast_content.config import load_settings
from vozonda_api.podcast_content.errors import AudioError
from vozonda_api.podcast_content.models import ScriptSegment
from vozonda_api.podcast_content.store import ContentStore


@pytest.fixture(autouse=True)
def isolated_processes(monkeypatch):
    """Never touch another job's processes or launch an actual renderer."""
    monkeypatch.setattr(pipeline, "_job_subprocesses", {})
    monkeypatch.setattr(registry, "get", lambda engine: SimpleNamespace())
    monkeypatch.setattr(
        pipeline.asyncio,
        "create_subprocess_exec",
        AsyncMock(side_effect=AssertionError("unexpected real subprocess dispatch")),
    )


def _registered_renderer(monkeypatch, tmp_path, engine="test-engine"):
    script = tmp_path / "registered_renderer.py"
    script.write_text("# Never executed.\n", encoding="utf-8")
    monkeypatch.setattr(
        providers, "tts_engines", lambda: {engine: SimpleNamespace(renderer=str(script))}
    )
    return script


def _core_config(tmp_path):
    output = tmp_path / "output.wav"
    config = tmp_path / "voice.json"
    config.write_text(json.dumps({"out": str(output)}), encoding="utf-8")
    return config, output


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("returncode", "output_kind"),
    [(23, "partial"), (0, "missing"), (0, "empty"), (0, "directory")],
)
async def test_strict_core_rejects_failed_or_unusable_output_without_retry(
    monkeypatch, tmp_path, returncode, output_kind
):
    script = _registered_renderer(monkeypatch, tmp_path)
    config, output = _core_config(tmp_path)
    if output_kind == "partial":
        output.write_bytes(b"partial renderer output")
    elif output_kind == "empty":
        output.touch()
    elif output_kind == "directory":
        output.mkdir()
    proc = SimpleNamespace(
        returncode=returncode,
        communicate=AsyncMock(return_value=(b"", b"specific renderer diagnostic")),
    )
    spawn = AsyncMock(return_value=proc)
    monkeypatch.setattr(pipeline.asyncio, "create_subprocess_exec", spawn)
    terminate = AsyncMock()
    monkeypatch.setattr(pipeline, "_terminate_process", terminate)

    with pytest.raises(RuntimeError, match=f"test-engine failed \\(exit {returncode}\\)") as error:
        await pipeline.render_tts_config("test-engine", config, job_id="content-failed", strict=True)

    assert "specific renderer diagnostic" in str(error.value)
    spawn.assert_awaited_once()
    assert spawn.await_args.args[1] == str(script)
    assert spawn.await_args.kwargs["start_new_session"] is True
    proc.communicate.assert_awaited_once()
    terminate.assert_not_awaited()
    assert pipeline._job_subprocesses == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("renderer", ["", "missing_renderer.py"])
async def test_strict_core_never_dispatches_default_for_broken_registration(monkeypatch, tmp_path, renderer):
    config, _ = _core_config(tmp_path)
    registered = str(tmp_path / renderer) if renderer else ""
    monkeypatch.setattr(
        providers, "tts_engines", lambda: {"test-engine": SimpleNamespace(renderer=registered)}
    )

    with pytest.raises(RuntimeError, match="no registered renderer|renderer is missing"):
        await pipeline.render_tts_config("test-engine", config, job_id="content-missing", strict=True)

    pipeline.asyncio.create_subprocess_exec.assert_not_awaited()
    assert pipeline._job_subprocesses == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("returncode", [None, 7])
async def test_communication_error_keeps_only_still_running_process_tracked(monkeypatch, returncode):
    failure = OSError("pipe read failed")
    proc = SimpleNamespace(returncode=returncode, communicate=AsyncMock(side_effect=failure))
    cleanup = Mock()
    terminate = AsyncMock()
    monkeypatch.setattr(pipeline, "_cleanup_job_output_files", cleanup)
    monkeypatch.setattr(pipeline, "_terminate_process", terminate)

    with pytest.raises(OSError) as error:
        await pipeline._communicate_tracked("content-pipe", proc)

    assert error.value is failure
    expected = {"content-pipe": [proc]} if returncode is None else {}
    assert pipeline._job_subprocesses == expected
    cleanup.assert_not_called()
    terminate.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("exits_on_cancel", [True, False])
async def test_tracked_cancellation_cleans_only_own_output_and_retains_live_process(
    monkeypatch, tmp_path, exits_on_cancel
):
    job_id = "content-cancel"
    started = asyncio.Event()
    proc = SimpleNamespace(returncode=None)
    unrelated = SimpleNamespace(returncode=None)
    pipeline._job_subprocesses["other-job"] = [unrelated]
    partial = tmp_path / f"{job_id}.wav"
    partial.write_bytes(b"partial")
    turns = tmp_path / f".{job_id}_turns"
    turns.mkdir()
    (turns / "turn.wav").write_bytes(b"partial turn")
    preserved = tmp_path / "other-job.wav"
    preserved.write_bytes(b"keep")
    monkeypatch.setattr(pipeline, "_media_dir", lambda: tmp_path)

    async def communicate():
        assert pipeline._job_subprocesses[job_id] == [proc]
        started.set()
        await asyncio.Future()

    async def terminate(process):
        assert process is proc
        if terminate_mock.await_count == 1:
            assert partial.is_file(), "cleanup must follow subprocess termination"
        if exits_on_cancel or terminate_mock.await_count > 1:
            proc.returncode = -15

    proc.communicate = communicate
    terminate_mock = AsyncMock(side_effect=terminate)
    monkeypatch.setattr(pipeline, "_terminate_process", terminate_mock)
    task = asyncio.create_task(pipeline._communicate_tracked(job_id, proc))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    terminate_mock.assert_awaited_once_with(proc)
    assert not partial.exists()
    assert not turns.exists()
    assert preserved.read_bytes() == b"keep"
    assert pipeline._job_subprocesses["other-job"] == [unrelated]
    if exits_on_cancel:
        assert job_id not in pipeline._job_subprocesses
    else:
        assert pipeline._job_subprocesses[job_id] == [proc]
        # A renderer that survives the first attempt must remain discoverable
        # by the cancellation path's backup sweep.
        await pipeline._kill_job_subprocesses(job_id)
        assert terminate_mock.await_count == 2
        assert job_id not in pipeline._job_subprocesses
        assert proc.returncode == -15


def _episode(monkeypatch, tmp_path):
    monkeypatch.setattr(audio.PiperRenderer, "available", lambda self: True)
    monkeypatch.setattr(
        audio.PiperRenderer, "render", Mock(side_effect=AssertionError("sync renderer fallback"))
    )
    store = ContentStore(tmp_path / "content.db", tmp_path / "runs")
    save = Mock(wraps=store.save_segment)
    monkeypatch.setattr(store, "save_segment", save)
    return {
        "run_id": "content-run",
        "episode_id": "episode-one",
        "segments": [
            ScriptSegment(speaker="a", text="First utterance."),
            ScriptSegment(speaker="b", text="Second utterance."),
        ],
        "store": store,
        "renderer": audio.PiperRenderer(str(tmp_path / "unused.onnx")),
        "settings": load_settings(),
        "revision": "test-revision",
        "use_cache": False,
    }, save


@pytest.mark.asyncio
async def test_episode_cancellation_reaches_core_process_and_never_caches_or_falls_back(monkeypatch, tmp_path):
    script = _registered_renderer(monkeypatch, tmp_path, "piper")
    kwargs, save = _episode(monkeypatch, tmp_path)
    started = asyncio.Event()
    state = {}
    proc = SimpleNamespace(returncode=None)

    async def communicate():
        config = json.loads(state["config"].read_text(encoding="utf-8"))
        state["partial"] = Path(config["out"])
        state["partial"].write_bytes(b"unfinished speech")
        assert pipeline._job_subprocesses[state["job_id"]] == [proc]
        started.set()
        await asyncio.Future()

    async def spawn(*args, **options):
        assert args[1] == str(script)
        assert options["start_new_session"] is True
        config = Path(args[-1])
        state["config"] = config
        state["job_id"] = f"content-{config.parent.name}"
        return proc

    async def terminate(process):
        assert process is proc
        assert state["partial"].is_file()
        proc.returncode = -15

    proc.communicate = communicate
    spawn_mock = AsyncMock(side_effect=spawn)
    terminate_mock = AsyncMock(side_effect=terminate)
    monkeypatch.setattr(pipeline.asyncio, "create_subprocess_exec", spawn_mock)
    monkeypatch.setattr(pipeline, "_terminate_process", terminate_mock)
    task = asyncio.create_task(audio.render_episode_async(**kwargs))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    spawn_mock.assert_awaited_once()
    terminate_mock.assert_awaited_once_with(proc)
    save.assert_not_called()
    kwargs["renderer"].render.assert_not_called()
    assert pipeline._job_subprocesses == {}
    assert not state["config"].parent.exists()
    assert not list((tmp_path / "runs").rglob("*.wav"))


@pytest.mark.asyncio
@pytest.mark.parametrize("returncode", [0, 19])
async def test_episode_core_failure_is_audio_error_without_cache_or_fallback(monkeypatch, tmp_path, returncode):
    _registered_renderer(monkeypatch, tmp_path, "piper")
    kwargs, save = _episode(monkeypatch, tmp_path)
    proc = SimpleNamespace(
        returncode=returncode,
        communicate=AsyncMock(return_value=(b"", b"voice failed")),
    )
    spawn = AsyncMock(return_value=proc)
    monkeypatch.setattr(pipeline.asyncio, "create_subprocess_exec", spawn)

    with pytest.raises(AudioError, match=f"piper failed \\(exit {returncode}\\): voice failed") as error:
        await audio.render_episode_async(**kwargs)

    assert isinstance(error.value.__cause__, RuntimeError)
    spawn.assert_awaited_once()
    save.assert_not_called()
    kwargs["renderer"].render.assert_not_called()
    assert pipeline._job_subprocesses == {}
    assert not list((tmp_path / "runs").rglob("core-piper-*"))
    assert not list((tmp_path / "runs").rglob("*.wav"))


@pytest.mark.asyncio
async def test_piper_cancellation_does_not_publish_partial_over_existing_output(monkeypatch, tmp_path):
    monkeypatch.setattr(audio.PiperRenderer, "available", lambda self: True)
    output = tmp_path / "existing.wav"
    output.write_bytes(b"previous complete episode")
    cancellation = asyncio.CancelledError("cancel content render")

    async def cancel(engine, config_path, **options):
        assert engine == "piper"
        assert options["strict"] is True
        config = json.loads(config_path.read_text(encoding="utf-8"))
        Path(config["out"]).write_bytes(b"partial replacement")
        raise cancellation

    core = AsyncMock(side_effect=cancel)
    monkeypatch.setattr(pipeline, "render_tts_config", core)
    with pytest.raises(asyncio.CancelledError) as error:
        await audio.PiperRenderer("unused.onnx").arender("Text.", output)

    assert error.value is cancellation
    core.assert_awaited_once()
    assert output.read_bytes() == b"previous complete episode"
    assert not list(tmp_path.glob("core-piper-*"))
