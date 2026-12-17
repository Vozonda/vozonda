"""Core voice-stage integration. No model downloads or external services."""

import json
import math
import struct
import sys
import wave
from pathlib import Path
from types import SimpleNamespace

import pytest

from vozonda_api import pipeline, providers, render_piper
from vozonda_api.podcast_content.audio import PiperRenderer, qa_wav
from vozonda_api.podcast_content.errors import AudioError


def _wav(path):
    with wave.open(str(path), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(16000)
        out.writeframes(b"".join(
            struct.pack("<h", int(2000 * math.sin(i / 10))) for i in range(1600)
        ))


def test_content_piper_dispatches_through_core(monkeypatch, tmp_path):
    model = tmp_path / "مدل.onnx"
    model.write_bytes(b"test model")
    monkeypatch.setattr(PiperRenderer, "available", lambda self: True)
    seen = []

    async def render(engine, config_path, **kwargs):
        config = json.loads(config_path.read_text(encoding="utf-8"))
        seen.append((engine, config, kwargs))
        _wav(Path(config["out"]))
        return Path(config["out"])

    monkeypatch.setattr(pipeline, "render_tts_config", render)
    renderer = PiperRenderer(str(model), binary="explicit-piper")
    target = tmp_path / "صدای نهایی.wav"
    renderer.render("صدای فارسی با نیم‌فاصله", target)
    assert qa_wav(target).ok
    engine, config, kwargs = seen[0]
    assert engine == "piper"
    assert config["piper_model"] == str(model.resolve())
    assert config["segments"][0]["text"] == "صدای فارسی با نیم‌فاصله"
    assert config["piper_binary"] == "explicit-piper"
    assert config["allow_model_download"] is False
    assert kwargs["strict"] is True
    assert not list(tmp_path.glob("core-piper-*"))


@pytest.mark.asyncio
async def test_core_dispatch_uses_plugin_and_tracked_process(monkeypatch, tmp_path):
    script = tmp_path / "registered.py"
    script.write_text("# test renderer\n", encoding="utf-8")
    out = tmp_path / "result.wav"
    config = tmp_path / "voice.json"
    config.write_text(json.dumps({"out": str(out)}), encoding="utf-8")
    monkeypatch.setattr(providers, "tts_engines", lambda: {
        "test-engine": SimpleNamespace(renderer=str(script)),
    })
    seen = {}
    proc = SimpleNamespace(returncode=0)

    async def spawn(*args, **kwargs):
        seen["args"] = args
        return proc

    async def communicate(job_id, process):
        assert process is proc
        seen["job"] = job_id
        _wav(out)
        return b"", b""

    monkeypatch.setattr(pipeline.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(pipeline, "_communicate_tracked", communicate)
    result = await pipeline.render_tts_config(
        "test-engine", config, job_id="content-test", python=sys.executable, strict=True,
    )
    assert result == out
    assert seen["args"] == (sys.executable, str(script), "--config", str(config))
    assert seen["job"] == "content-test"


@pytest.mark.asyncio
async def test_core_dispatch_rejects_unknown_engine(monkeypatch, tmp_path):
    config = tmp_path / "voice.json"
    config.write_text(json.dumps({"out": str(tmp_path / "missing.wav")}), encoding="utf-8")
    monkeypatch.setattr(providers, "tts_engines", dict)
    with pytest.raises(RuntimeError, match="no registered renderer"):
        await pipeline.render_tts_config("missing", config, job_id="test", strict=True)


def _config(monkeypatch, tmp_path, **settings):
    config = tmp_path / "voice.json"
    config.write_text(json.dumps({
        "segments": [{"speaker": "solo", "text": "متن فارسی با نیم‌فاصله"}],
        "out": str(tmp_path / "out.wav"), "gap_ms": 0, **settings,
    }, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["render_piper.py", "--config", str(config)])


def test_core_piper_never_substitutes_tone_for_missing_binary(monkeypatch, tmp_path):
    _config(monkeypatch, tmp_path, piper_binary="does-not-exist")
    monkeypatch.setattr(render_piper.shutil, "which", lambda _: None)
    with pytest.raises(RuntimeError, match="refusing to synthesize test audio"):
        render_piper.main()
    assert not (tmp_path / "out.wav").exists()


def test_core_piper_uses_utf8_file_and_existing_model(monkeypatch, tmp_path):
    model = tmp_path / "مدل.onnx"
    model.write_bytes(b"test model")
    _config(monkeypatch, tmp_path, piper_model=str(model), allow_model_download=False,
            piper_options={"length_scale": 1.05})
    monkeypatch.setattr(render_piper.shutil, "which", lambda _: "piper-test")

    def forbidden_download(*args):
        pytest.fail("must never download an explicit model")

    monkeypatch.setattr(render_piper, "ensure_model", forbidden_download)

    def synthesize(command, **kwargs):
        text = Path(command[command.index("-i") + 1]).read_text(encoding="utf-8")
        assert text == "متن فارسی با نیم‌فاصله"
        assert str(model) in command
        assert "--length-scale" in command
        assert kwargs["env"]["PYTHONUTF8"] == "1"
        _wav(Path(command[command.index("--output_file") + 1]))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(render_piper.subprocess, "run", synthesize)
    render_piper.main()
    assert qa_wav(tmp_path / "out.wav").ok
    assert not list(tmp_path.rglob("*.txt"))


def test_core_piper_refuses_missing_model_without_download(monkeypatch, tmp_path):
    _config(monkeypatch, tmp_path, piper_model=str(tmp_path / "missing.onnx"))
    monkeypatch.setattr(render_piper.shutil, "which", lambda _: "piper-test")
    with pytest.raises(RuntimeError, match="no download attempted"):
        render_piper.main()


def test_content_piper_propagates_core_failure(monkeypatch, tmp_path):
    monkeypatch.setattr(PiperRenderer, "available", lambda self: True)

    async def fail(*args, **kwargs):
        raise RuntimeError("renderer failed")

    monkeypatch.setattr(pipeline, "render_tts_config", fail)
    with pytest.raises(AudioError, match="renderer failed"):
        PiperRenderer("test-model").render("text", tmp_path / "out.wav")
    assert not (tmp_path / "out.wav").exists()
