"""The content engine has a screen in the existing UI (PHASE 15).

No second UI: the compose app gains one lazy screen that reads and starts the
same /content routes the CLI uses.
"""

from pathlib import Path

WEB = Path(__file__).resolve().parents[2] / "web"
SRC = WEB / "src"


def test_content_screen_uses_the_content_api() -> None:
    screen = SRC / "lib" / "components" / "ContentScreen.svelte"
    text = screen.read_text(encoding="utf-8")
    for call in (
        "createContentRun",
        "getContentRun",
        "listContentRuns",
        "resumeContentRun",
        "contentAudioUrl",
        "contentArtifactUrl",
    ):
        assert call in text, f"ContentScreen does not call {call}"


def test_service_worker_treats_content_as_live_api_not_cached_assets() -> None:
    text = (WEB / "public" / "sw.js").read_text(encoding="utf-8")
    prefixes = text.split("const API_PREFIXES =", 1)[1].split("]", 1)[0]
    assert "'/content'" in prefixes


def test_app_registers_the_content_screen_and_route() -> None:
    app = (SRC / "App.svelte").read_text(encoding="utf-8")
    assert "ContentScreen.svelte" in app, "App.svelte does not lazy-load the content screen"
    assert "'#content'" in app, "App.svelte has no #content route"


def test_content_route_is_proxied_in_dev_and_preview() -> None:
    vite = (WEB / "vite.config.ts").read_text(encoding="utf-8")
    assert "'/content'" in vite, "/content is missing from API_PATHS"
