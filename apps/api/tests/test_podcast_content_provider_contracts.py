"""Offline contracts for content provider metadata, dispatch and renderers.

These tests prove adapter behavior with mocked HTTP/subprocesses, not live
service availability, model quality, or the terms of a remote deployment.
"""

from __future__ import annotations

import io
import json
import subprocess
import sys
import urllib.error
import wave
from dataclasses import replace
from email.message import Message
from importlib.metadata import PackageNotFoundError
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from vozonda_api import providers as core_providers
from vozonda_api.plugins.types import Permission
from vozonda_api.podcast_content import tts_registry as registry
from vozonda_api.podcast_content.config import load_settings
from vozonda_api.podcast_content.errors import AudioError, ProviderError, ProviderUnknown


@pytest.fixture(autouse=True)
def offline_providers(monkeypatch):
    for name in (
        "KOKORO_URL", "VOZONDA_KOKORO_URL", "KOKORO_ONNX", "KOKORO_VOICES",
        "LOCALTEXT2VOICE_URL", "SPEACHES_URL", "CONTENT_TTS_HTTP_BASE",
        "CONTENT_TTS_HTTP_KEY_ENV",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(core_providers, "tts_engines", dict)
    monkeypatch.setattr(registry, "_module_exists", lambda name: False)
    monkeypatch.setattr(registry.shutil, "which", lambda binary: None)
    monkeypatch.setattr(registry.urllib.request, "urlopen", Mock(side_effect=AssertionError("unexpected HTTP")))
    monkeypatch.setattr(registry.subprocess, "run", Mock(side_effect=AssertionError("unexpected subprocess")))


def settings(**overrides):
    return replace(
        load_settings(),
        **{
            "language": "en", "tts_engine": "auto", "tts_http_base": "",
            "tts_http_key_env": "", "tts_http_model": "", "tts_voice": "",
            "piper_model": "", "speaker_voices": {}, "disabled_tts_providers": (), **overrides,
        },
    )


def wav_bytes():
    data = io.BytesIO()
    with wave.open(data, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(24000)
        wav.writeframes(b"\x01\x00" * 240)
    return data.getvalue()


def test_core_metadata_is_shared_without_overwriting_content_capabilities(monkeypatch):
    monkeypatch.setattr(core_providers, "tts_engines", lambda: {
        "kokoro": SimpleNamespace(
            license="core license", permissions=frozenset({Permission.SUBPROCESS, Permission.DISK_READ}),
            commercial_use=False, label="not the content label", supports_instructions=True,
        ),
        "not-a-content-adapter": SimpleNamespace(),
    })
    matrix = {row["provider_id"]: row for row in registry.capability_matrix(settings())}
    kokoro = matrix["kokoro"]
    assert kokoro["license"] == "core license"
    assert kokoro["commercial_use"] is False
    assert set(kokoro["permissions"]) == {
        "subprocess", "disk_read", "local_model_files", "local_onnx_runtime",
    }
    assert kokoro["label"] == registry.PROVIDERS["kokoro"].label
    assert kokoro["languages"] == sorted(registry.KOKORO_LANGUAGES)
    assert kokoro["multi_speaker"] is False
    assert kokoro["supports_instructions"] is False
    assert "not-a-content-adapter" not in matrix
    assert matrix["edge"]["multi_speaker"] is True
    assert matrix["edge"]["state"] == "external"


def test_selected_provider_uses_core_metadata(monkeypatch):
    monkeypatch.setenv("KOKORO_URL", "http://localhost.invalid/v1/audio/speech")
    monkeypatch.setattr(core_providers, "tts_engines", lambda: {
        "kokoro": SimpleNamespace(license="shared", permissions=frozenset(), commercial_use=True),
    })
    provider, reason = registry.select_provider(settings(tts_engine="kokoro"))
    assert reason == ""
    assert provider.license == "shared"
    assert provider.languages == registry.KOKORO_LANGUAGES


@pytest.mark.parametrize("header,value", [
    ("License", "GPL-3.0-or-later"),
    ("License-Expression", "GPL-3.0-only"),
    ("Classifier", "License :: OSI Approved :: GNU General Public License v3 (GPLv3)"),
])
def test_piper_license_prefers_distribution_metadata_over_core_mit(monkeypatch, header, value):
    installed = Message()
    installed["Version"] = "1.8.0"
    installed[header] = value
    monkeypatch.setattr(registry, "metadata", lambda name: installed)
    monkeypatch.setattr(core_providers, "tts_engines", lambda: {
        "piper": SimpleNamespace(
            license="MIT (voice models vary)", permissions=frozenset({Permission.SUBPROCESS}),
            commercial_use=True,
        ),
    })
    row = next(row for row in registry.capability_matrix(settings()) if row["provider_id"] == "piper")
    assert value in row["license"]
    assert "piper-tts 1.8.0" in row["license"]
    assert "voice models may differ" in row["license"]
    assert "MIT" not in row["license"]


def test_piper_license_without_distribution_is_explicitly_unknown(monkeypatch):
    def missing(name):
        raise PackageNotFoundError(name)

    monkeypatch.setattr(registry, "metadata", missing)
    assert registry._piper_license() == "unknown Piper executable license (voice models vary)"


def test_piper_license_matches_this_environment_without_importing_engine():
    try:
        installed = registry.metadata("piper-tts")
    except PackageNotFoundError:
        pytest.skip("piper-tts distribution is not installed; no model is required")
    license_name = installed.get("License-Expression") or installed.get("License")
    if not license_name:
        pytest.skip("installed Piper distribution has no license field")
    assert license_name in registry._piper_license()


def test_localtext2voice_cannot_be_enabled_by_an_http_url_alone(monkeypatch):
    # Reference: LocalText2Voice/app/server/http_app.py, synthesize_review_segment.
    # It returns {"output_wav": ...}, not a binary OpenAI speech response.
    monkeypatch.setenv("LOCALTEXT2VOICE_URL", "http://localhost.invalid/v1/audio/speech")
    config = settings(tts_engine="localtext2voice", tts_http_base="http://localhost.invalid/speech")
    provider, reason = registry.select_provider(config)
    assert provider is None
    assert "not installed or not configured" in reason
    renderer = registry.create_renderer(registry.PROVIDERS["localtext2voice"], config)
    assert renderer.available() is False
    row = next(row for row in registry.capability_matrix(config) if row["provider_id"] == "localtext2voice")
    assert row["installed"] is False
    assert row["unavailable_reason"] == ""
    registry.urllib.request.urlopen.assert_not_called()


def test_auto_does_not_select_an_unsupported_host(monkeypatch):
    monkeypatch.setenv("LOCALTEXT2VOICE_URL", "http://localhost.invalid")
    provider, reason = registry.select_provider(settings())
    assert provider is None
    assert reason == "no installed TTS provider supports this language"


def test_unknown_provider_is_rejected_even_with_a_configured_url():
    config = settings(tts_engine="not-supported", tts_http_base="http://localhost.invalid/speech")
    provider, reason = registry.select_provider(config)
    assert provider is None and "unknown TTS provider" in reason
    unknown = replace(registry.PROVIDERS["cloud"], provider_id="not-supported")
    assert unknown.installed(config) is False
    with pytest.raises(ProviderError, match="unknown TTS provider"):
        registry.create_renderer(unknown, config)
    registry.urllib.request.urlopen.assert_not_called()


def test_unsupported_language_is_not_silently_replaced(monkeypatch):
    monkeypatch.setenv("KOKORO_URL", "http://localhost.invalid/speech")
    provider, reason = registry.select_provider(settings(tts_engine="kokoro", language="fa-IR"))
    assert provider is None and "does not support language" in reason
    assert registry.PROVIDERS["kokoro"].supports_language("en-US")
    assert registry.PROVIDERS["edge"].supports_language("fa-IR")


@pytest.mark.parametrize("engine", ["cloud", "speaches"])
def test_http_factory_wires_key_indirection_and_copies_speaker_voices(monkeypatch, engine):
    monkeypatch.setenv("CONTRACT_TEST_KEY", "mock-key")
    config = settings(
        tts_engine=engine, tts_http_base="http://localhost.invalid/v1/audio/speech",
        tts_http_key_env="CONTRACT_TEST_KEY", tts_http_model="configured-model", tts_voice="default",
        speaker_voices={"a": "first", "b": "second"},
    )
    provider, reason = registry.select_provider(config)
    assert reason == ""
    renderer = registry.create_renderer(provider, config)
    assert renderer.base_url == config.tts_http_base
    assert renderer.model == "configured-model"
    assert renderer.key == "mock-key"
    assert renderer.speaker_voices == {"a": "first", "b": "second"}
    config.speaker_voices["a"] = "changed"
    assert renderer.speaker_voices["a"] == "first"


def test_cloud_without_key_is_not_configured():
    provider, reason = registry.select_provider(settings(
        tts_engine="cloud", tts_http_base="http://localhost.invalid/v1/audio/speech",
    ))
    assert provider is None and "not installed or not configured" in reason


def test_http_speaker_contract_is_a_binary_post_not_a_fabricated_route(monkeypatch, tmp_path):
    audio = wav_bytes()
    calls = []

    def urlopen(request, *, timeout):
        calls.append((request, timeout))
        return io.BytesIO(audio)

    monkeypatch.setattr(registry.urllib.request, "urlopen", urlopen)
    renderer = registry.HttpTTSRenderer(
        "http://localhost.invalid/custom/speech", model="configured-model", voice="default",
        key="mock-key", speaker_voices={"a": "voice-a", "b": "voice-b"},
    )
    for speaker in ("a", "b", "unmapped"):
        target = tmp_path / "nested" / f"{speaker}.wav"
        renderer.render_for_speaker("سلام, quoted 'text'", target, speaker)
        assert target.read_bytes() == audio
    renderer.render("normal render", tmp_path / "default.wav")
    assert renderer.voice == "default"  # speaker selection never mutates the shared renderer
    assert [json.loads(request.data)["voice"] for request, _ in calls] == [
        "voice-a", "voice-b", "default", "default",
    ]
    for request, timeout in calls:
        assert request.full_url == "http://localhost.invalid/custom/speech"
        assert request.get_method() == "POST"
        assert request.get_header("Authorization") == "Bearer mock-key"
        assert request.get_header("Content-type") == "application/json"
        assert timeout == 60.0
        assert json.loads(request.data)["response_format"] == "wav"
        assert json.loads(request.data)["model"] == "configured-model"
    assert json.loads(calls[0][0].data)["input"] == "سلام, quoted 'text'"


@pytest.mark.parametrize("failure", [
    TimeoutError("timed out"), urllib.error.URLError("connection reset"),
    urllib.error.HTTPError("http://localhost.invalid", 500, "failed", {}, None),
    urllib.error.HTTPError("http://localhost.invalid", 503, "unavailable", {}, None),
    urllib.error.HTTPError("http://localhost.invalid", 408, "timeout", {}, None),
])
def test_http_unknown_outcome_is_not_retried_or_reported_as_success(monkeypatch, tmp_path, failure):
    request = Mock(side_effect=failure)
    monkeypatch.setattr(registry.urllib.request, "urlopen", request)
    renderer = registry.HttpTTSRenderer("http://localhost.invalid/speech")
    with pytest.raises(ProviderUnknown, match="UNKNOWN") as error:
        renderer.render("text", tmp_path / "out.wav")
    assert error.value.retryable is False
    request.assert_called_once()
    assert not (tmp_path / "out.wav").exists()


@pytest.mark.parametrize("status", [400, 401, 404, 429])
def test_http_explicit_rejection_is_a_known_error_without_retry(monkeypatch, tmp_path, status):
    request = Mock(side_effect=urllib.error.HTTPError("http://localhost.invalid", status, "rejected", {}, None))
    monkeypatch.setattr(registry.urllib.request, "urlopen", request)
    with pytest.raises(AudioError, match=f"HTTP {status}"):
        registry.HttpTTSRenderer("http://localhost.invalid/speech").render("text", tmp_path / "out.wav")
    request.assert_called_once()
    assert not (tmp_path / "out.wav").exists()


def test_http_empty_response_and_missing_configuration_are_explicit(monkeypatch, tmp_path):
    request = Mock(return_value=io.BytesIO())
    monkeypatch.setattr(registry.urllib.request, "urlopen", request)
    with pytest.raises(AudioError, match="returned no audio"):
        registry.HttpTTSRenderer("http://localhost.invalid/speech").render("text", tmp_path / "empty.wav")
    with pytest.raises(ProviderError, match="no speech endpoint URL"):
        registry.HttpTTSRenderer("").render("text", tmp_path / "missing.wav")
    assert request.call_count == 1
    assert not list(tmp_path.glob("*.wav"))
    assert registry.HttpTTSRenderer("", model="").payload("text") == {"input": "text", "response_format": "wav"}


@pytest.mark.parametrize("module_only", [False, True])
def test_edge_subprocess_contract_with_speaker_voices_and_wav_conversion(monkeypatch, tmp_path, module_only):
    def which(binary):
        return {"edge-tts": None if module_only else "edge-tts.exe", "ffmpeg": "ffmpeg.exe"}.get(binary)

    monkeypatch.setattr(registry.shutil, "which", which)
    monkeypatch.setattr(registry, "_module_exists", lambda name: module_only and name == "edge_tts")
    calls = []
    audio = wav_bytes()

    def run(command, *, capture_output, check, timeout):
        assert capture_output is True and check is False and timeout == 120.0
        calls.append(command)
        if "--write-media" in command:
            Path(command[-1]).write_bytes(b"mock MP3")
        else:
            assert command[0] == "ffmpeg.exe"
            assert Path(command[3]).read_bytes() == b"mock MP3"
            assert command[4:6] == ["-c:a", "pcm_s16le"]
            Path(command[-1]).write_bytes(audio)
        return subprocess.CompletedProcess(command, 0, b"", b"")

    monkeypatch.setattr(registry.subprocess, "run", run)
    config = settings(tts_engine="edge", tts_voice="default", speaker_voices={"a": "voice-a", "b": "voice-b"})
    provider, reason = registry.select_provider(config)
    assert reason == ""
    renderer = registry.create_renderer(provider, config)
    assert renderer.available()
    text = "سلام 'quotes'; no shell interpolation"
    for speaker in ("a", "b", "unmapped"):
        output = tmp_path / "nested" / f"{speaker}.wav"
        renderer.render_for_speaker(text, output, speaker)
        assert output.read_bytes() == audio
    renderer.render(text, tmp_path / "nested" / "default.wav")
    prefix = [sys.executable, "-m", "edge_tts"] if module_only else ["edge-tts.exe"]
    speech_calls = calls[::2]
    assert len(calls) == 8
    assert [command[len(prefix) + 1] for command in speech_calls] == ["voice-a", "voice-b", "default", "default"]
    for command in speech_calls:
        assert command[:len(prefix)] == prefix
        assert command[len(prefix)] == "--voice"
        assert command[len(prefix) + 2:len(prefix) + 5] == ["--text", text, "--write-media"]
        assert not Path(command[-1]).exists()  # temporary MP3 was cleaned up
    assert renderer.voice == "default"
    assert not list((tmp_path / "nested").glob(".edge-*"))


@pytest.mark.parametrize("failure", [
    "speech-rejected", "speech-empty", "speech-missing", "convert-rejected", "convert-empty",
    "convert-missing", "speech-timeout", "convert-timeout", "spawn-error",
])
def test_edge_failure_never_publishes_stale_audio_and_cleans_temporary_files(monkeypatch, tmp_path, failure):
    monkeypatch.setattr(registry.shutil, "which", lambda binary: binary)
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        phase = "speech" if "--write-media" in command else "convert"
        if failure == "spawn-error":
            raise OSError("cannot start")
        if failure == f"{phase}-timeout":
            raise subprocess.TimeoutExpired(command, 120)
        if failure != f"{phase}-missing":
            Path(command[-1]).write_bytes(b"" if failure == f"{phase}-empty" else b"mock audio")
        return subprocess.CompletedProcess(command, 1 if failure == f"{phase}-rejected" else 0, b"", b"failed")

    monkeypatch.setattr(registry.subprocess, "run", run)
    output = tmp_path / "out.wav"
    output.write_bytes(b"previous audio")
    with pytest.raises(AudioError):
        registry.EdgeTTSRenderer("voice").render("text", output)
    assert output.read_bytes() == b"previous audio"
    assert len(calls) == (2 if failure.startswith("convert-") else 1)
    assert not list(tmp_path.glob(".edge-*"))


@pytest.mark.parametrize("missing", ["edge", "ffmpeg"])
def test_edge_missing_tools_fail_before_contacting_service(monkeypatch, tmp_path, missing):
    monkeypatch.setattr(registry.shutil, "which", lambda binary: (
        None if (missing == "edge" and binary == "edge-tts") or (missing == "ffmpeg" and binary == "ffmpeg")
        else binary
    ))
    renderer = registry.EdgeTTSRenderer("voice")
    assert renderer.available() is False
    assert registry.PROVIDERS["edge"].installed(settings()) is False
    with pytest.raises(AudioError, match="not installed" if missing == "edge" else "requires ffmpeg"):
        renderer.render("text", tmp_path / "out.wav")
    registry.subprocess.run.assert_not_called()


def test_configured_kokoro_http_endpoint_builds_an_http_renderer(monkeypatch):
    monkeypatch.setenv("VOZONDA_KOKORO_URL", "http://localhost.invalid/v1/audio/speech")
    provider, reason = registry.select_provider(settings(tts_engine="kokoro"))
    assert reason == ""
    renderer = registry.create_renderer(provider, settings())
    assert isinstance(renderer, registry.HttpTTSRenderer)
    assert renderer.base_url == "http://localhost.invalid/v1/audio/speech"


def test_kokoro_local_language_is_not_hardcoded_to_english(monkeypatch, tmp_path):
    model = tmp_path / "model.onnx"
    model.write_bytes(b"mock model")
    monkeypatch.setenv("KOKORO_ONNX", str(model))
    monkeypatch.setattr(registry, "_module_exists", lambda name: name == "kokoro_onnx")
    create = Mock(return_value=([0.0], 24000))
    engine = Mock(return_value=SimpleNamespace(create=create))
    write = Mock()
    monkeypatch.setitem(sys.modules, "kokoro_onnx", SimpleNamespace(Kokoro=engine))
    monkeypatch.setitem(sys.modules, "soundfile", SimpleNamespace(write=write))
    config = settings(tts_engine="kokoro", language="fr-FR", tts_voice="configured-voice")
    provider, reason = registry.select_provider(config)
    assert reason == ""
    renderer = registry.create_renderer(provider, config)
    output = tmp_path / "nested" / "out.wav"
    renderer.render("bonjour", output)
    create.assert_called_once_with("bonjour", voice="configured-voice", speed=1.0, lang="fr-fr")
    write.assert_called_once_with(output, [0.0], 24000)
