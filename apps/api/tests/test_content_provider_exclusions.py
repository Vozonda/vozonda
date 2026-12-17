"""A rejected voice must stay excluded even when its client remains installed."""

from dataclasses import replace
from unittest.mock import Mock

import pytest

from vozonda_api.podcast_content import tts_registry as registry
from vozonda_api.podcast_content.config import as_public_dict, load_settings
from vozonda_api.podcast_content.errors import ProviderError, ValidationError


@pytest.fixture
def excluded(monkeypatch):
    monkeypatch.setattr(registry, "_provider_metadata", lambda: dict(registry.PROVIDERS))
    probes = {name: Mock(return_value=True) for name in registry.PROVIDERS}
    monkeypatch.setattr(registry, "_INSTALLED", probes)
    return replace(load_settings(), disabled_tts_providers=("edge",), tts_engine="auto"), probes


def test_rejected_provider_is_absent_from_discovery_without_probing(excluded):
    settings, probes = excluded
    matrix = registry.capability_matrix(settings)
    assert "edge" not in {row["provider_id"] for row in matrix}
    assert "piper" in {row["provider_id"] for row in matrix}
    assert not registry.PROVIDERS["edge"].installed(settings)
    probes["edge"].assert_not_called()


def test_auto_never_falls_back_to_a_rejected_provider(excluded):
    settings, probes = excluded
    for name, probe in probes.items():
        probe.return_value = name == "edge"
    provider, reason = registry.select_provider(settings)
    assert provider is None and "no installed TTS provider" in reason
    probes["edge"].assert_not_called()


def test_explicit_rejected_provider_does_not_silently_fallback_or_render(excluded):
    settings, probes = excluded
    settings = replace(settings, tts_engine="edge", tts_voice="configured-voice")
    provider, reason = registry.select_provider(settings)
    assert provider is None and "disabled" in reason
    with pytest.raises(ProviderError, match="disabled"):
        registry.create_renderer(registry.PROVIDERS["edge"], settings)
    assert not any(probe.called for probe in probes.values())


def test_approved_local_provider_still_works(excluded):
    settings, probes = excluded
    provider, reason = registry.select_provider(settings)
    assert provider.provider_id == "piper" and not reason
    assert as_public_dict(settings)["disabled_tts_providers"] == ["edge"]
    probes["edge"].assert_not_called()


def test_api_discovery_hides_rejected_provider(api_client, monkeypatch, excluded):
    monkeypatch.setenv("VOZONDA_CONTENT_DISABLED_TTS_PROVIDERS", "edge")
    response = api_client.get("/content/providers")
    assert response.status_code == 200
    assert "edge" not in {row["provider_id"] for row in response.json()["providers"]}


def test_join_preserves_approved_pcm_and_adds_only_requested_pause(tmp_path):
    import wave

    from vozonda_api.podcast_content.audio import concat_wavs

    chunks = [b"\x01\x00" * 1600, b"\x02\x00" * 3200]
    paths = []
    for index, chunk in enumerate(chunks):
        path = tmp_path / f"part-{index}.wav"
        with wave.open(str(path), "wb") as handle:
            handle.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
            handle.writeframes(chunk)
        paths.append(path)
    joined = concat_wavs(paths, tmp_path / "joined.wav", pauses_ms=[350, 0])
    with wave.open(str(joined), "rb") as handle:
        assert handle.readframes(handle.getnframes()) == chunks[0] + b"\x00\x00" * 5600 + chunks[1]


def test_exclusions_load_from_env_normalize_and_deduplicate(monkeypatch):
    monkeypatch.setenv("VOZONDA_CONTENT_DISABLED_TTS_PROVIDERS", " Edge, cloud ,EDGE, ,speaches ")
    assert load_settings().disabled_tts_providers == ("edge", "cloud", "speaches")
    monkeypatch.setenv("VOZONDA_CONTENT_DISABLED_TTS_PROVIDERS", "")
    assert load_settings().disabled_tts_providers == ()


@pytest.mark.parametrize("value", [("Edge",), (" edge",), ("",), (1,), "edge"])
def test_invalid_direct_policy_is_not_silently_ignored(value):
    with pytest.raises(ValidationError, match="disabled TTS providers"):
        replace(load_settings(), disabled_tts_providers=value)
