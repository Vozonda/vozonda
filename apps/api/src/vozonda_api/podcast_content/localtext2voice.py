"""LocalText2Voice's segment API, restricted to an explicit shared directory.

The host returns a local path, not audio bytes. This adapter only supports a
trusted loopback host sharing this filesystem. It never reads arbitrary paths
from a response or submits a second host job. Vozonda owns caching and QA.
"""

from __future__ import annotations

import copy
import json
import tempfile
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from .errors import AudioError, ProviderError, ProviderUnknown


def segment_endpoint(base: str) -> str:
    parsed = urlsplit(base)
    if (
        parsed.scheme not in {"http", "https"}
        or parsed.hostname not in {"localhost", "127.0.0.1", "::1"}
        or parsed.username or parsed.password or parsed.query or parsed.fragment
        or parsed.path.rstrip("/") not in {"", "/review/segments/synthesize"}
    ):
        raise ProviderError("LocalText2Voice requires a loopback host URL and a shared local filesystem")
    return base.rstrip("/") if parsed.path.rstrip("/") else base.rstrip("/") + "/review/segments/synthesize"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Do not leak the token or send synthesis to a different host/path.
        return None


@dataclass
class LocalText2VoiceRenderer:
    base_url: str
    shared_dir: str
    voice_config: dict
    speaker_configs: dict[str, dict] = field(default_factory=dict)
    key: str = field(default="", repr=False)
    timeout_s: float = 120.0
    name: str = "localtext2voice"
    state: str = "local"

    def available(self) -> bool:
        try:
            segment_endpoint(self.base_url)
            root = Path(self.shared_dir)
            return root.is_absolute() and root.is_dir() and bool(self.voice_config.get("engine"))
        except (ProviderError, ValueError):
            return False

    def render(self, text: str, out_path: Path) -> None:
        self.render_for_speaker(text, out_path, "")

    def render_for_speaker(self, text: str, out_path: Path, speaker: str) -> None:
        if not self.available():
            raise ProviderError("LocalText2Voice needs a loopback URL, existing absolute shared directory and voice_config.engine")
        root = Path(self.shared_dir).resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        # Unique nonexistent file prevents reuse of a stale successful render.
        with tempfile.TemporaryDirectory(prefix=".ltv-", dir=root) as directory:
            requested = Path(directory).resolve() / "speech.wav"
            config = copy.deepcopy(self.voice_config)
            config.update(copy.deepcopy(self.speaker_configs.get(speaker, {})))
            payload = {"text": text, "voice_config": config, "output_wav": str(requested)}
            headers = {"Content-Type": "application/json"}
            if self.key:
                headers["Authorization"] = f"Bearer {self.key}"
            request = urllib.request.Request(
                segment_endpoint(self.base_url), data=json.dumps(payload).encode("utf-8"),
                headers=headers, method="POST",
            )
            # Explicitly disable environment proxies and redirects for loopback.
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
            try:
                with opener.open(request, timeout=self.timeout_s) as response:
                    body = response.read(65537)
            except urllib.error.HTTPError as exc:
                if exc.code >= 500 or exc.code == 408:
                    raise ProviderUnknown(f"LocalText2Voice HTTP {exc.code}; outcome UNKNOWN, do not retry") from exc
                raise AudioError(f"LocalText2Voice rejected synthesis: HTTP {exc.code}") from exc
            except (OSError, urllib.error.URLError) as exc:
                raise ProviderUnknown("LocalText2Voice synthesis outcome UNKNOWN; do not retry automatically") from exc
            try:
                result = json.loads(body) if len(body) <= 65536 else None
                returned = result.get("output_wav") if isinstance(result, dict) else None
                if not isinstance(returned, str) or not Path(returned).is_absolute():
                    raise ValueError("absolute output_wav required")
                if Path(returned).resolve() != requested or requested.is_symlink():
                    raise ValueError("host returned an unrequested path")
                from .audio import qa_wav

                qa = qa_wav(requested)
                if not qa.ok:
                    raise ValueError("host WAV failed QA")
                # Cross-volume safe, atomic publication next to the destination.
                audio = requested.read_bytes()
                with tempfile.NamedTemporaryFile(prefix=".ltv-publish-", dir=out_path.parent, delete=False) as handle:
                    temporary = Path(handle.name)
                try:
                    temporary.write_bytes(audio)
                    temporary.replace(out_path)
                finally:
                    temporary.unlink(missing_ok=True)
            except (ValueError, TypeError, OSError) as exc:
                raise AudioError("LocalText2Voice returned invalid JSON, an unrequested path or invalid WAV") from exc
