"""Offline tests of the real host contract, not live host quality evidence."""

import array
import io
import json
import math
import urllib.error
import wave
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest

from vozonda_api.podcast_content import localtext2voice as ltv
from vozonda_api.podcast_content.config import load_settings
from vozonda_api.podcast_content.errors import AudioError, ProviderError, ProviderUnknown, ValidationError
from vozonda_api.podcast_content.tts_registry import PROVIDERS, create_renderer, renderer_identity, select_provider


def wav_bytes():
    output = io.BytesIO()
    with wave.open(output, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(16000)
        handle.writeframes(array.array("h", (int(3000 * math.sin(i / 10)) for i in range(8000))).tobytes())
    return output.getvalue()


@pytest.fixture
def host(monkeypatch, tmp_path):
    shared = tmp_path / "shared"
    shared.mkdir()
    renderer = ltv.LocalText2VoiceRenderer(
        "http://127.0.0.1:9010", str(shared), {"engine": "piper", "model_path": "existing.onnx"},
        speaker_configs={"a": {"speed": 1.2}, "b": {"speed": 0.8}}, key="test-token",
    )
    opener = Mock()
    builder = Mock(return_value=opener)
    monkeypatch.setattr(ltv.urllib.request, "build_opener", builder)
    return renderer, opener, builder


@pytest.mark.parametrize("base", [
    "https://example.com", "http://192.168.1.2", "file:///tmp/voice", "http://127.0.0.1/v1/audio/speech",
    "http://user:secret@localhost", "http://localhost?token=secret", "http://localhost#fragment",
])
def test_rejects_unshared_remote_or_wrong_api_hosts(base):
    with pytest.raises(ProviderError, match="loopback"):
        ltv.segment_endpoint(base)


@pytest.mark.parametrize("base", ["http://localhost:9010/", "http://127.0.0.1:9010", "http://[::1]:9010"])
def test_accepts_loopback_api_root(base):
    assert ltv.segment_endpoint(base).endswith("/review/segments/synthesize")
    assert ltv.segment_endpoint(ltv.segment_endpoint(base)) == ltv.segment_endpoint(base)


def test_factory_configuration_is_explicit_and_deep_copied(host, monkeypatch):
    renderer, _, _ = host
    monkeypatch.setenv("LOCALTEXT2VOICE_URL", renderer.base_url)
    monkeypatch.setenv("LTV_TEST_KEY", "test-token")
    settings = replace(
        load_settings(), tts_engine="localtext2voice", localtext2voice_shared_dir=renderer.shared_dir,
        localtext2voice_voice_config=renderer.voice_config, localtext2voice_speaker_configs=renderer.speaker_configs,
        tts_http_key_env="LTV_TEST_KEY",
    )
    provider, reason = select_provider(settings)
    assert reason == "" and provider.provider_id == "localtext2voice"
    built = create_renderer(provider, settings)
    assert built.available() and built.key == "test-token"
    settings.localtext2voice_voice_config["engine"] = "changed"
    settings.localtext2voice_speaker_configs["a"]["speed"] = 2
    assert built.voice_config["engine"] == "piper" and built.speaker_configs["a"]["speed"] == 1.2
    assert "test-token" not in repr(built)


def test_segment_post_speaker_overrides_atomic_publish_and_cleanup(host, tmp_path):
    renderer, opener, builder = host
    calls = []
    audio = wav_bytes()

    def synthesize(request, *, timeout):
        payload = json.loads(request.data)
        requested = Path(payload["output_wav"])
        assert requested.is_absolute() and not requested.exists()
        assert requested.is_relative_to(Path(renderer.shared_dir))
        requested.write_bytes(audio)
        assert request.full_url == "http://127.0.0.1:9010/review/segments/synthesize"
        assert request.get_header("Authorization") == "Bearer test-token"
        assert request.get_method() == "POST" and timeout == 120
        calls.append(payload)
        return io.BytesIO(json.dumps({"output_wav": str(requested)}).encode())

    opener.open.side_effect = synthesize
    output = tmp_path / "out" / "speech.wav"
    renderer.render_for_speaker("سلام 'آزمایش'", output, "a")
    assert output.read_bytes() == audio
    renderer.render_for_speaker("متن دوم", output, "b")
    renderer.render("متن سوم", output)
    assert [row["voice_config"].get("speed") for row in calls] == [1.2, 0.8, None]
    assert calls[0]["text"] == "سلام 'آزمایش'"
    assert renderer.voice_config == {"engine": "piper", "model_path": "existing.onnx"}
    assert not list(Path(renderer.shared_dir).iterdir())
    assert not list(output.parent.glob(".ltv-publish-*"))
    assert builder.call_count == 3
    assert isinstance(builder.call_args.args[0], ltv.urllib.request.ProxyHandler)
    assert builder.call_args.args[0].proxies == {}


@pytest.mark.parametrize("failure", ["bad-json", "list", "relative", "other-path", "missing", "empty", "invalid-wav", "oversized"])
def test_untrusted_response_never_replaces_prior_output(host, tmp_path, failure):
    renderer, opener, _ = host
    output = tmp_path / "output.wav"
    output.write_bytes(b"previous audio")
    foreign = tmp_path / "foreign.wav"
    foreign.write_bytes(wav_bytes())

    def respond(request, **kwargs):
        path = Path(json.loads(request.data)["output_wav"])
        if failure not in {"missing", "other-path", "relative"}:
            path.write_bytes(b"" if failure == "empty" else b"not wav" if failure == "invalid-wav" else wav_bytes())
        if failure == "bad-json":
            return io.BytesIO(b"not JSON")
        if failure == "oversized":
            return io.BytesIO(b" " * 65537)
        if failure == "list":
            return io.BytesIO(b"[]")
        returned = "relative.wav" if failure == "relative" else str(foreign) if failure == "other-path" else str(path)
        return io.BytesIO(json.dumps({"output_wav": returned}).encode())

    opener.open.side_effect = respond
    with pytest.raises(AudioError, match="invalid JSON"):
        renderer.render("text", output)
    opener.open.assert_called_once()
    assert output.read_bytes() == b"previous audio"
    assert foreign.read_bytes() == wav_bytes()
    assert not list(Path(renderer.shared_dir).iterdir())


@pytest.mark.parametrize("status,unknown", [(400, False), (401, False), (307, False), (429, False), (408, True), (500, True)])
def test_http_status_and_unknown_are_not_retried(host, tmp_path, status, unknown):
    renderer, opener, _ = host
    opener.open.side_effect = urllib.error.HTTPError(renderer.base_url, status, "error", {}, None)
    with pytest.raises(ProviderUnknown if unknown else AudioError):
        renderer.render("text", tmp_path / "out.wav")
    opener.open.assert_called_once()
    assert not list(Path(renderer.shared_dir).iterdir())


def test_transport_failure_stays_unknown(host, tmp_path):
    renderer, opener, _ = host
    opener.open.side_effect = TimeoutError("test")
    with pytest.raises(ProviderUnknown, match="UNKNOWN"):
        renderer.render("text", tmp_path / "out.wav")
    opener.open.assert_called_once()


def test_missing_configuration_fails_before_http(host, tmp_path):
    renderer, opener, _ = host
    renderer.shared_dir = "relative"
    assert not renderer.available()
    with pytest.raises(ProviderError):
        renderer.render("text", tmp_path / "out.wav")
    opener.open.assert_not_called()


def test_identity_tracks_actual_endpoint_and_only_affected_speaker_without_token(host):
    renderer, _, _ = host
    before = {speaker: renderer_identity(renderer, speaker) for speaker in (None, "a", "b")}
    renderer.key = "rotated-token"
    assert all(renderer_identity(renderer, speaker) == identity for speaker, identity in before.items())
    renderer.speaker_configs["a"]["speed"] = 1.4
    assert renderer_identity(renderer) != before[None]
    assert renderer_identity(renderer, "a") != before["a"]
    assert renderer_identity(renderer, "b") == before["b"]
    renderer.base_url = "http://localhost:9011"
    assert renderer_identity(renderer, "b") != before["b"]


def test_invalid_config_shapes_rejected():
    with pytest.raises(ValidationError):
        replace(load_settings(), localtext2voice_voice_config=[])
    with pytest.raises(ValidationError):
        replace(load_settings(), localtext2voice_speaker_configs={"a": "not an object"})


def test_edge_never_silently_uses_an_english_voice_for_persian():
    with pytest.raises(ProviderError, match="CONTENT_TTS_VOICE"):
        create_renderer(PROVIDERS["edge"], replace(load_settings(), language="fa", tts_voice="", disabled_tts_providers=()))


def test_content_loads_explicit_env_file_with_real_environment_precedence(monkeypatch, tmp_path):
    env_file = tmp_path / "local.env"
    env_file.write_text(
        'VOZONDA_CONTENT_PIPER_MODEL="C:/existing voice/model.onnx"\n'
        'VOZONDA_CONTENT_TTS_ENGINE=edge\n'
        'VOZONDA_CONTENT_LOCALTEXT2VOICE_VOICE_CONFIG={"engine":"piper"}\n', encoding="utf-8",
    )
    monkeypatch.setenv("VOZONDA_ENV_FILE", str(env_file))
    monkeypatch.setenv("VOZONDA_CONTENT_TTS_ENGINE", "piper")
    for name in ("VOZONDA_CONTENT_PIPER_MODEL", "VOZONDA_CONTENT_LOCALTEXT2VOICE_VOICE_CONFIG"):
        monkeypatch.delenv(name, raising=False)
    settings = load_settings()
    assert settings.piper_model == "C:/existing voice/model.onnx"
    assert settings.tts_engine == "piper"
    assert settings.localtext2voice_voice_config == {"engine": "piper"}


@pytest.mark.asyncio
async def test_real_adapter_workflow_cache_changes_audio_not_paid_script(host, tmp_path, monkeypatch):
    from vozonda_api.podcast_content import workflows
    from vozonda_api.podcast_content.store import ContentStore

    renderer, opener, _ = host

    def synthesize(request, **kwargs):
        requested = Path(json.loads(request.data)["output_wav"])
        requested.write_bytes(wav_bytes())
        return io.BytesIO(json.dumps({"output_wav": str(requested)}).encode())

    opener.open.side_effect = synthesize
    source = tmp_path / "source.md"
    text = "# Source\n\nThe project improved delivery by 18 percent in 2024.\n"
    source.write_text(text, encoding="utf-8")
    settings = replace(
        load_settings(), language="en", llm_state="simulated", tts_state="local", audio_format="wav",
        output_dir=tmp_path / "workflow", db_path=tmp_path / "jobs.db", audio_min_seconds=0.1,
        audio_fade_ms=0, default_target_minutes=0.1, speaker_mode="single",
    )
    store = ContentStore(settings.db_path, settings.output_dir)
    first = await workflows.run_workflow(source, settings=settings, store=store, renderer=renderer)
    calls = opener.open.call_count
    assert first["audio_status"] == "done" and calls > 0
    script = store.read_json(first["run_id"], "script")

    async def forbidden(**kwargs):
        pytest.fail("Provider configuration changes must not regenerate paid scripts")

    monkeypatch.setattr(workflows, "write_episode", forbidden)
    cached = await workflows.run_workflow(source, settings=settings, store=store, renderer=renderer, resume=True)
    assert cached["audio_status"] == "cached" and opener.open.call_count == calls
    renderer.voice_config["speed"] = 1.3
    changed = await workflows.run_workflow(source, settings=settings, store=store, renderer=renderer, resume=True)
    assert changed["audio_status"] == "done" and opener.open.call_count > calls
    assert store.read_json(first["run_id"], "script") == script
    assert source.read_text(encoding="utf-8") == text
    assert changed["coverage"] == first["coverage"]
