"""Hermetic tests of the manual budget harness, never real TTS or memory sampling."""

import asyncio
import importlib.util
import json
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from vozonda_api.podcast_content import audio, bench
from vozonda_api.podcast_content.models import AudioQa


@pytest.fixture
def harness(monkeypatch):
    path = Path(__file__).resolve().parents[3] / "scripts" / "verify_content_budget.py"
    spec = importlib.util.spec_from_file_location("verify_content_budget", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for key in module.THREAD_VARIABLES:
        monkeypatch.delenv(key, raising=False)
    return module


@pytest.fixture
def arguments(harness, tmp_path):
    model = tmp_path / "voice.onnx"
    binary = tmp_path / "piper.exe"
    model.write_bytes(b"fixture, never loaded")
    binary.write_bytes(b"fixture, never executed")
    return harness.parse_args([
        "--model", str(model), "--binary", str(binary), "--out", str(tmp_path / "report"),
        "--memory-budget-mb", "700",
    ])


@pytest.fixture
def fake_rendering(monkeypatch):
    active = 0
    peak_active = 0
    calls = []

    async def render(self, text, target):
        nonlocal active, peak_active
        calls.append((self, text, target))
        active += 1
        peak_active = max(peak_active, active)
        await asyncio.sleep(0)
        target.write_bytes(b"mock audio")
        active -= 1

    monkeypatch.setattr(audio.PiperRenderer, "arender", render)
    monkeypatch.setattr(
        audio.PiperRenderer, "render", lambda *args: pytest.fail("must use async core runner")
    )
    monkeypatch.setattr(
        audio, "qa_wav", lambda path: AudioQa(True, 2.5, -20.0, -6.0, False, False, [])
    )
    samples = []

    @contextmanager
    def memory():
        result = {"rss_peak_mb": None, "rss_scope": "mock tree, 20 ms interval"}
        samples.append(result)
        yield result
        # Ensure the harness reads the final value, not the value before exit.
        result["rss_peak_mb"] = 123.0

    monkeypatch.setattr(bench, "process_tree_memory", memory)
    return calls, samples, lambda: peak_active


def _saved(arguments):
    return json.loads((arguments.out / "verification.json").read_text(encoding="utf-8"))


@pytest.mark.asyncio
async def test_defaults_sequential_then_concurrent_and_post_context_rss(
    harness, arguments, fake_rendering, monkeypatch
):
    monkeypatch.setenv("OMP_NUM_THREADS", "4")
    report = await harness.verify(arguments)
    calls, samples, peak_active = fake_rendering
    assert report["status"] == "passed"
    assert _saved(arguments) == report
    assert arguments.repeats == 3 and arguments.concurrency == 2
    assert len(calls) == 5 and len(samples) == 4
    assert peak_active() == 2
    assert len({target for _, _, target in calls}) == 5
    assert [target.name for _, _, target in calls[:3]] == [f"sequential-{i:02d}.wav" for i in range(3)]
    assert all(text == harness.TEXT for _, text, _ in calls)
    assert all(renderer.model_path == str(arguments.model.resolve()) for renderer, _, _ in calls)
    assert all(renderer.binary == str(arguments.binary.resolve()) for renderer, _, _ in calls)
    assert all(item["memory"]["rss_peak_mb"] == 123 for item in report["sequential"])
    assert report["concurrent"]["memory"]["rss_peak_mb"] == 123
    assert all(item["audio_seconds"] == 2.5 for item in report["sequential"])
    assert report["listening_status"] == "pending_human_review"
    assert report["parameters"]["hard_memory_cap"] is False
    assert report["parameters"]["allow_model_download"] is False
    assert report["environment"]["thread_variables"]["OMP_NUM_THREADS"] == "4"
    assert report["environment"]["thread_variables"]["OPENBLAS_NUM_THREADS"] == "1"


@pytest.mark.asyncio
@pytest.mark.parametrize("peak", [701.0, None, 0.0, float("nan")])
async def test_missing_or_exceeded_memory_budget_fails_with_report(
    harness, arguments, fake_rendering, monkeypatch, peak
):
    @contextmanager
    def memory():
        result = {"rss_peak_mb": None, "rss_scope": "mock"}
        yield result
        result["rss_peak_mb"] = peak

    monkeypatch.setattr(bench, "process_tree_memory", memory)
    report = await harness.verify(arguments)
    assert report["status"] == "failed"
    assert len(report["failures"]) == 4
    assert _saved(arguments)["status"] == "failed"
    assert report["concurrent"]["status"] == "failed"


@pytest.mark.asyncio
async def test_render_errors_and_each_qa_failure_are_saved(harness, arguments, fake_rendering, monkeypatch):
    calls = 0

    async def render(self, text, target):
        nonlocal calls
        calls += 1
        if target.name == "sequential-00.wav":
            raise RuntimeError("fixture renderer failure")
        target.write_bytes(b"bad audio")

    monkeypatch.setattr(audio.PiperRenderer, "arender", render)
    monkeypatch.setattr(audio, "qa_wav", lambda path: AudioQa(False, 0, None, None, False, True, ["silence"]))
    report = await harness.verify(arguments)
    assert report["status"] == "failed"
    assert calls == 5
    assert any("fixture renderer failure" in failure for failure in report["failures"])
    assert sum("audio QA failed: silence" in failure for failure in report["failures"]) == 4
    assert _saved(arguments) == report


@pytest.mark.asyncio
async def test_existing_outputs_are_not_reused(harness, arguments, fake_rendering, monkeypatch):
    arguments.out.mkdir()
    stale = arguments.out / "sequential-00.wav"
    stale.write_bytes(b"previous run")

    async def render(self, text, target):
        assert not target.exists()
        target.write_bytes(b"fresh")

    monkeypatch.setattr(audio.PiperRenderer, "arender", render)
    assert (await harness.verify(arguments))["status"] == "passed"
    assert stale.read_bytes() == b"fresh"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field,value", [("repeats", 0), ("concurrency", -1), ("memory_budget_mb", -2), ("memory_budget_mb", float("inf"))]
)
async def test_invalid_parameters_write_failure_without_rendering(
    harness, arguments, fake_rendering, field, value
):
    setattr(arguments, field, value)
    report = await harness.verify(arguments)
    assert report["status"] == "failed"
    assert "ValueError" in report["failures"][0]
    assert not fake_rendering[0]
    assert _saved(arguments) == report


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["model", "binary"])
async def test_missing_assets_fail_without_download(harness, arguments, fake_rendering, field):
    getattr(arguments, field).unlink()
    report = await harness.verify(arguments)
    assert report["status"] == "failed"
    assert "FileNotFoundError" in report["failures"][0]
    assert not fake_rendering[0]
    assert _saved(arguments) == report


@pytest.mark.asyncio
async def test_cancellation_still_writes_report(harness, arguments, fake_rendering, monkeypatch):
    monkeypatch.setattr(audio.PiperRenderer, "arender", AsyncMock(side_effect=asyncio.CancelledError()))
    with pytest.raises(asyncio.CancelledError):
        await harness.verify(arguments)
    report = _saved(arguments)
    assert report["status"] == "failed"
    assert report["failures"] == ["CancelledError: verification cancelled"]


@pytest.mark.parametrize("status,code", [("passed", 0), ("failed", 1)])
def test_cli_exit_status_tracks_report(harness, arguments, monkeypatch, status, code):
    monkeypatch.setattr(harness, "parse_args", lambda argv: arguments)
    monkeypatch.setattr(harness, "verify", AsyncMock(return_value={"status": status}))
    assert harness.main([]) == code
