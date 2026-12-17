"""TTS provider registry and capability gate (PHASE 13).

The core discovers engines through ``providers/`` plugins. The content layer
only needs a small, explicit view of the same seams: which providers exist,
which languages they can speak, whether one provider can carry two speakers,
whether the provider is local or sends text to a network, and whether it is
actually installed here. Selecting a provider that cannot speak the job's
language is an error, not a silent fallback to the wrong voice.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from importlib.metadata import PackageNotFoundError, metadata
from pathlib import Path

from .config import ContentSettings
from .errors import AudioError, ProviderError, ProviderUnknown
from .ids import sha256_text
from .localtext2voice import LocalText2VoiceRenderer

KOKORO_LANGUAGES = frozenset({"en", "es", "fr", "it", "pt", "hi", "ja", "zh"})
EDGE_LANGUAGES = frozenset(
    {
        "en", "fa", "ar", "de", "fr", "es", "it", "pt", "hi", "ja", "zh",
        "ru", "tr", "nl", "pl", "ko", "sv", "da", "fi", "nb", "cs", "el",
        "he", "hu", "id", "ms", "ro", "sk", "th", "uk", "vi",
    }
)


@dataclass(frozen=True)
class TTSProvider:
    provider_id: str
    label: str
    location: str
    languages: frozenset[str] | None
    multi_speaker: bool
    requires_key: bool
    supports_instructions: bool
    state: str
    default_model: str = ""
    base_env: str = ""
    key_env: str = ""
    license: str = ""
    permissions: frozenset[str] = frozenset()
    commercial_use: bool | None = None
    unavailable_reason: str = ""

    def supports_language(self, language: str) -> bool:
        if self.languages is None:
            return True
        return (language or "").strip().lower().split("-")[0] in self.languages

    def installed(self, settings: ContentSettings) -> bool:
        if self.provider_id in settings.disabled_tts_providers:
            return False
        probe = _INSTALLED.get(self.provider_id)
        return not self.unavailable_reason and probe is not None and probe(self, settings)


def _piper_license() -> str:
    """Read distribution metadata without importing Piper or loading a model.

    The historical core META describes MIT Piper, but newer piper-tts releases
    are GPL. An independently configured executable may be a different build.
    """
    try:
        installed = metadata("piper-tts")
    except PackageNotFoundError:
        return "unknown Piper executable license (voice models vary)"
    license_name = installed.get("License-Expression") or installed.get("License")
    if not license_name or license_name.strip().upper() == "UNKNOWN":
        license_name = "; ".join(
            value for value in installed.get_all("Classifier", []) if value.startswith("License ::")
        ) or "unknown license"
    version = installed.get("Version", "unknown version")
    return f"{license_name} (installed piper-tts {version}; external binaries and voice models may differ)"


def _module_exists(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def _http_base(provider: TTSProvider, settings: ContentSettings) -> str:
    if provider.base_env:
        value = os.environ.get(provider.base_env, "").strip()
        if value:
            return value
    return (settings.tts_http_base or "").strip()


def _http_key(provider: TTSProvider, settings: ContentSettings) -> str:
    name = provider.key_env or settings.tts_http_key_env
    return os.environ.get(name, "").strip() if name else ""


def _installed_piper(provider: TTSProvider, settings: ContentSettings) -> bool:
    return bool(settings.piper_model) and Path(settings.piper_model).is_file() and bool(
        shutil.which(settings.piper_binary)
    )


def _installed_kokoro(provider: TTSProvider, settings: ContentSettings) -> bool:
    if os.environ.get("KOKORO_URL") or os.environ.get("VOZONDA_KOKORO_URL"):
        return True
    model = os.environ.get("KOKORO_ONNX", "")
    return _module_exists("kokoro_onnx") and bool(model) and Path(model).is_file()


def _installed_edge(provider: TTSProvider, settings: ContentSettings) -> bool:
    return bool(shutil.which("ffmpeg")) and (
        _module_exists("edge_tts") or bool(shutil.which("edge-tts"))
    )


def _installed_http(provider: TTSProvider, settings: ContentSettings) -> bool:
    base = _http_base(provider, settings)
    if not base:
        return False
    return not (provider.requires_key and not _http_key(provider, settings))


def _installed_localtext2voice(provider: TTSProvider, settings: ContentSettings) -> bool:
    return LocalText2VoiceRenderer(
        _http_base(provider, settings), settings.localtext2voice_shared_dir,
        settings.localtext2voice_voice_config,
    ).available()


PROVIDERS: dict[str, TTSProvider] = {
    "piper": TTSProvider(
        provider_id="piper",
        label="piper (local CPU, one voice)",
        location="local",
        languages=None,
        multi_speaker=False,
        requires_key=False,
        supports_instructions=False,
        state="local",
        license=_piper_license(),
        permissions=frozenset({"subprocess", "local_model_files"}),
    ),
    "kokoro": TTSProvider(
        provider_id="kokoro",
        label="kokoro (local ONNX, eight languages)",
        location="local",
        languages=KOKORO_LANGUAGES,
        multi_speaker=False,
        requires_key=False,
        supports_instructions=False,
        state="local",
        base_env="KOKORO_URL",
        license="Apache-2.0 (model and voice pack)",
        permissions=frozenset({"local_model_files", "local_onnx_runtime"}),
    ),
    "edge": TTSProvider(
        provider_id="edge",
        label="edge (online, no API key)",
        location="cloud",
        languages=EDGE_LANGUAGES,
        multi_speaker=True,
        requires_key=False,
        supports_instructions=False,
        state="external",
        license="online service terms; no API key, text leaves the machine",
        permissions=frozenset({"network", "no_api_key"}),
    ),
    "cloud": TTSProvider(
        provider_id="cloud",
        label="cloud (OpenAI-compatible speech endpoint)",
        location="cloud",
        languages=None,
        multi_speaker=True,
        requires_key=True,
        supports_instructions=True,
        state="external",
        base_env="CONTENT_TTS_HTTP_BASE",
        license="endpoint provider terms",
        permissions=frozenset({"network", "api_key"}),
    ),
    "localtext2voice": TTSProvider(
        provider_id="localtext2voice",
        label="LocalText2Voice engine host (shared local filesystem)",
        location="local",
        languages=None,
        multi_speaker=True,
        requires_key=False,
        supports_instructions=True,
        state="local",
        base_env="LOCALTEXT2VOICE_URL",
        license="MIT host (engine and model licenses vary)",
        permissions=frozenset({"local_network", "http", "disk_read", "disk_write"}),
    ),
    "speaches": TTSProvider(
        provider_id="speaches",
        label="speaches (optional OpenAI-compatible server)",
        location="local",
        languages=None,
        multi_speaker=True,
        requires_key=False,
        supports_instructions=True,
        state="local",
        base_env="SPEACHES_URL",
        license="MIT server (model files carry their own license)",
        permissions=frozenset({"local_network", "http"}),
    ),
}

_INSTALLED: dict[str, Callable[[TTSProvider, ContentSettings], bool]] = {
    "piper": _installed_piper,
    "kokoro": _installed_kokoro,
    "edge": _installed_edge,
    "cloud": _installed_http,
    "speaches": _installed_http,
    "localtext2voice": _installed_localtext2voice,
}


def _provider_metadata() -> dict[str, TTSProvider]:
    """Share core licenses/permissions, retaining content-specific capabilities.

    Permissions are a conservative union: content adapters can need resources
    beyond those declared by a core renderer. Discovery imports no models.
    """
    from ..providers import tts_engines

    core = tts_engines()
    resolved = {}
    for provider_id, provider in PROVIDERS.items():
        meta = core.get(provider_id)
        if meta is not None:
            provider = replace(
                provider,
                license=meta.license or provider.license,
                permissions=provider.permissions | frozenset(
                    getattr(permission, "value", permission) for permission in meta.permissions
                ),
                commercial_use=meta.commercial_use,
            )
        if provider_id == "piper":
            provider = replace(provider, license=_piper_license())
        resolved[provider_id] = provider
    return resolved


def capability_matrix(settings: ContentSettings) -> list[dict]:
    """Everything the UI and the run manifest need to explain a choice."""
    return [
        {
            **provider.__dict__,
            "languages": sorted(provider.languages) if provider.languages else "any",
            "permissions": sorted(provider.permissions),
            "installed": provider.installed(settings),
            "supports_language": provider.supports_language(settings.language),
        }
        for provider in _provider_metadata().values()
        if provider.provider_id not in settings.disabled_tts_providers
    ]


def select_provider(settings: ContentSettings) -> tuple[TTSProvider | None, str]:
    """Resolve ``settings.tts_engine``; return the provider and an empty reason.

    ``auto`` picks the first installed provider that speaks the language.
    An explicitly named provider is never silently replaced: an unsupported
    language or a missing install returns a reason, so the run records why it
    produced no audio.
    """
    engine = (settings.tts_engine or "auto").strip().lower()
    if engine in settings.disabled_tts_providers:
        return None, f"provider {engine} is disabled by CONTENT_DISABLED_TTS_PROVIDERS"
    providers = _provider_metadata()
    if engine in ("", "auto"):
        for candidate in providers.values():
            if candidate.supports_language(settings.language) and candidate.installed(settings):
                return candidate, ""
        return None, "no installed TTS provider supports this language"
    provider = providers.get(engine)
    if provider is None:
        return None, f"unknown TTS provider {engine!r}; choose from {', '.join(sorted(PROVIDERS))}"
    if provider.unavailable_reason:
        return None, provider.unavailable_reason
    if not provider.supports_language(settings.language):
        return (
            None,
            (
                f"provider {engine} does not support language {settings.language!r}; "
                "choose a provider with that language or change the language"
            ),
        )
    if not provider.installed(settings):
        return None, f"provider {engine} is not installed or not configured on this machine"
    return provider, ""


@dataclass
class HttpTTSRenderer:
    """OpenAI-compatible speech renderer; base_url is the complete endpoint URL."""

    base_url: str
    model: str = ""
    voice: str = ""
    key: str = ""
    name: str = "http-tts"
    state: str = "external"
    timeout_s: float = 60.0
    speaker_voices: dict[str, str] = field(default_factory=dict)

    def available(self) -> bool:
        return bool(self.base_url)

    def payload(self, text: str, *, voice: str | None = None) -> dict:
        body = {
            "input": text,
            "response_format": "wav",
        }
        if self.model:
            body["model"] = self.model
        selected_voice = self.voice if voice is None else voice
        if selected_voice:
            body["voice"] = selected_voice
        return body

    def render(self, text: str, out_path: Path) -> None:
        self.render_for_speaker(text, out_path, "")

    def render_for_speaker(self, text: str, out_path: Path, speaker: str) -> None:
        if not self.available():
            raise ProviderError(f"{self.name} has no speech endpoint URL")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        voice = self.speaker_voices.get(speaker) or self.voice
        data = json.dumps(self.payload(text, voice=voice)).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self.key:
            headers["Authorization"] = f"Bearer {self.key}"
        request = urllib.request.Request(self.base_url, data=data, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=self.timeout_s) as response:
                audio = response.read()
        except urllib.error.HTTPError as exc:
            if exc.code >= 500 or exc.code == 408:
                raise ProviderUnknown(f"{self.name} HTTP {exc.code}; synthesis outcome UNKNOWN, do not retry") from exc
            raise AudioError(f"{self.name} request rejected: HTTP {exc.code}") from exc
        except Exception as exc:
            raise ProviderUnknown(f"{self.name} synthesis outcome UNKNOWN; do not retry automatically") from exc
        if not audio:
            raise AudioError(f"{self.name} returned no audio")
        out_path.write_bytes(audio)


@dataclass
class EdgeTTSRenderer:
    """Online Edge voices through the optional ``edge-tts`` package."""

    voice: str
    binary: str = "edge-tts"
    name: str = "edge"
    state: str = "external"
    speaker_voices: dict[str, str] = field(default_factory=dict)
    timeout_s: float = 120.0

    def _command(self) -> list[str]:
        binary = shutil.which(self.binary)
        if binary:
            return [binary]
        if self.binary == "edge-tts" and _module_exists("edge_tts"):
            return [sys.executable, "-m", "edge_tts"]
        return []

    def available(self) -> bool:
        return bool(self._command()) and bool(shutil.which("ffmpeg"))

    def render(self, text: str, out_path: Path) -> None:
        self.render_for_speaker(text, out_path, "")

    def render_for_speaker(self, text: str, out_path: Path, speaker: str) -> None:
        command = self._command()
        if not command:
            raise AudioError("edge-tts is not installed; pip install edge-tts")
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            raise AudioError("edge-tts requires ffmpeg to convert MP3 to WAV")
        voice = self.speaker_voices.get(speaker) or self.voice
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".edge-", dir=out_path.parent) as directory:
            mp3 = Path(directory) / "speech.mp3"
            wav = Path(directory) / "speech.wav"
            try:
                proc = subprocess.run(
                    [*command, "--voice", voice, "--text", text, "--write-media", str(mp3)],
                    capture_output=True,
                    timeout=self.timeout_s,
                    check=False,
                )
                if proc.returncode != 0 or not mp3.is_file() or mp3.stat().st_size == 0:
                    raise AudioError(f"edge-tts failed: {proc.stderr.decode('utf-8', 'replace')[:300]}")
                proc = subprocess.run(
                    [ffmpeg, "-y", "-i", str(mp3), "-c:a", "pcm_s16le", str(wav)],
                    capture_output=True,
                    timeout=self.timeout_s,
                    check=False,
                )
                if proc.returncode != 0 or not wav.is_file() or wav.stat().st_size == 0:
                    raise AudioError(
                        f"ffmpeg could not convert edge audio: {proc.stderr.decode('utf-8', 'replace')[:300]}"
                    )
                wav.replace(out_path)
            except (OSError, subprocess.SubprocessError) as exc:
                raise AudioError("edge-tts subprocess or WAV conversion failed") from exc


@dataclass
class KokoroRenderer:
    """Local Kokoro ONNX, one voice per renderer instance."""

    model_path: str
    voices_path: str = ""
    voice: str = "af_bella"
    name: str = "kokoro"
    state: str = "local"
    language: str = "en"

    def available(self) -> bool:
        return _module_exists("kokoro_onnx") and Path(self.model_path).is_file()

    def render(self, text: str, out_path: Path) -> None:
        if not self.available():
            raise AudioError("kokoro is not installed or KOKORO_ONNX is not set")
        sf = importlib.import_module("soundfile")
        from kokoro_onnx import Kokoro  # type: ignore[import-not-found]

        from ..providers.kokoro import KOKORO_LANG_MAP

        language = self.language.strip().lower().split("-")[0]
        if language not in KOKORO_LANG_MAP:
            raise ProviderError(f"kokoro does not support language {self.language!r}")
        kokoro = Kokoro(self.model_path, self.voices_path)
        samples, rate = kokoro.create(text, voice=self.voice, speed=1.0, lang=KOKORO_LANG_MAP[language])
        out_path.parent.mkdir(parents=True, exist_ok=True)
        sf.write(out_path, samples, rate)


def create_renderer(provider: TTSProvider, settings: ContentSettings):
    """Build the renderer of an already validated provider."""
    registered = PROVIDERS.get(provider.provider_id)
    if registered is None:
        raise ProviderError(f"unknown TTS provider {provider.provider_id!r}")
    if provider.provider_id in settings.disabled_tts_providers:
        raise ProviderError(f"provider {provider.provider_id} is disabled by CONTENT_DISABLED_TTS_PROVIDERS")
    if registered.unavailable_reason or provider.unavailable_reason:
        raise ProviderError(registered.unavailable_reason or provider.unavailable_reason)
    if provider.provider_id == "piper":
        from .audio import PiperRenderer

        return PiperRenderer(
            settings.piper_model,
            settings.piper_binary,
            length_scale=settings.piper_length_scale,
            sentence_silence=settings.piper_sentence_silence,
            noise_scale=settings.piper_noise_scale,
            noise_w=settings.piper_noise_w,
        )
    if provider.provider_id == "kokoro":
        endpoint = os.environ.get("KOKORO_URL") or os.environ.get("VOZONDA_KOKORO_URL")
        if endpoint:
            return HttpTTSRenderer(
                base_url=endpoint,
                model=settings.tts_http_model,
                voice=settings.tts_voice,
                name=provider.provider_id,
                state=provider.state,
                speaker_voices=dict(settings.speaker_voices),
            )
        return KokoroRenderer(
            model_path=os.environ.get("KOKORO_ONNX", ""),
            voices_path=os.environ.get("KOKORO_VOICES", ""),
            voice=settings.tts_voice or "af_bella",
            language=settings.language,
        )
    if provider.provider_id == "edge":
        if not settings.tts_voice:
            raise ProviderError("Edge requires CONTENT_TTS_VOICE matching the requested language; list live voices with edge-tts --list-voices")
        return EdgeTTSRenderer(
            voice=settings.tts_voice,
            speaker_voices=dict(settings.speaker_voices),
        )
    if provider.provider_id == "localtext2voice":
        return LocalText2VoiceRenderer(
            base_url=_http_base(provider, settings), shared_dir=settings.localtext2voice_shared_dir,
            voice_config=json.loads(json.dumps(settings.localtext2voice_voice_config)),
            speaker_configs=json.loads(json.dumps(settings.localtext2voice_speaker_configs)),
            key=_http_key(provider, settings),
        )
    base = _http_base(provider, settings)
    if not base:
        raise ProviderError(f"provider {provider.provider_id} has no base URL")
    return HttpTTSRenderer(
        base_url=base,
        model=settings.tts_http_model or provider.default_model,
        voice=settings.tts_voice,
        key=_http_key(provider, settings),
        name=provider.provider_id,
        state=provider.state,
        speaker_voices=dict(settings.speaker_voices),
    )


def renderer_identity(renderer, speaker: str | None = None) -> str:
    """Cache the effective renderer configuration, excluding credentials/paths to scratch.

    Endpoint values are hashed rather than published. Per-speaker identities
    invalidate only affected segments; the whole-stage identity includes all.
    """
    identity = {
        "endpoint": getattr(renderer, "base_url", ""),
        "voice": getattr(renderer, "voice", ""),
        "model": getattr(renderer, "model", ""),
    }
    voices = getattr(renderer, "speaker_voices", {})
    configs = getattr(renderer, "speaker_configs", {})
    config = dict(getattr(renderer, "voice_config", {}))
    if speaker is None:
        identity.update(voices=voices, voice_config=config, speaker_configs=configs)
    else:
        config.update(configs.get(speaker, {}))
        identity.update(voice=voices.get(speaker) or identity["voice"], voice_config=config)
    return sha256_text(json.dumps(identity, sort_keys=True, ensure_ascii=False))
