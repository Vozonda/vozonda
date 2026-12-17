"""Content engine routes (PHASE 15): start, watch and resume a content run.

The routes keep the core's auth model: local reads stay open, every mutation
needs the write token. A run never blocks the request; it starts in a background
task and is read through the durable store, so a restart loses no state.
"""

from __future__ import annotations

import hashlib
import logging
import time
from dataclasses import replace
from pathlib import Path

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException
from fastapi.responses import FileResponse, PlainTextResponse
from pydantic import BaseModel, Field

from ..podcast_content import ContentStore, load_settings
from ..podcast_content.config import ContentSettings, as_public_dict
from ..podcast_content.errors import InputError, ValidationError
from ..podcast_content.ids import stable_id
from ..podcast_content.markdown_input import load_markdown_file
from ..podcast_content.profiles import available_profiles, episode_profile
from ..podcast_content.store import RUN_ID_PATTERN
from ..podcast_content.tts_registry import capability_matrix
from ..podcast_content.workflows import run_workflow

router = APIRouter(prefix="/content", tags=["content"])
logger = logging.getLogger(__name__)

# Artifacts a caller may read. A key outside this list is refused, so the route
# can never be used to read a path the run did not produce.
_READABLE_ARTIFACTS = (
    "report",
    "script",
    "inventory",
    "chunks",
    "source-meta",
    "episode-plans",
    "book-charter",
    "book-decisions",
    "series-memory",
    "global-plan",
    "episode-profile",
    "speaker-profiles",
    "audio-manifest",
)


async def _require_write_auth(authorization: str | None = Header(None)) -> None:
    from ..main import require_write_auth

    await require_write_auth(authorization)


def _store() -> ContentStore:
    settings = load_settings()
    return ContentStore(settings.db_path, settings.output_dir)


def _source_text(body: ContentRunIn, settings: ContentSettings) -> tuple[str, str | None]:
    """Return the Markdown text and the path it came from, if any."""
    if bool(body.markdown) == bool(body.source_path):
        raise HTTPException(422, "send exactly one of markdown or source_path")
    if body.markdown:
        text = body.markdown
        return text, None
    candidate = Path(str(body.source_path)).expanduser()
    try:
        resolved = candidate.resolve()
        root = settings.input_dir.resolve()
    except OSError as exc:
        raise HTTPException(422, f"bad source_path: {exc}") from exc
    if not resolved.is_relative_to(root):
        raise HTTPException(403, "source_path must be inside the configured input folder")
    if not resolved.is_file():
        raise HTTPException(404, f"source not found: {body.source_path}")
    try:
        return load_markdown_file(resolved), str(resolved)
    except (InputError, OSError) as exc:
        raise HTTPException(422, str(exc)) from exc


class ContentRunIn(BaseModel):
    """One content run: a Markdown text or a file in the input folder."""

    mode: str = Field(default="full", description="full or book")
    markdown: str | None = Field(default=None, description="Markdown source text")
    source_path: str | None = Field(
        default=None, description="Markdown file inside the configured input folder"
    )
    run_id: str | None = Field(default=None, pattern=f"^{RUN_ID_PATTERN}$", description="Reuse this run id")
    resume: bool = Field(default=False, description="Continue an unfinished run")
    profile: str | None = Field(default=None, description="Episode profile id")


async def _run_content(
    path: str, run_id: str, mode: str, resume: bool, profile: str | None = None
) -> None:
    try:
        from ..main import _job_semaphore

        # Content and core episodes share the same CPU/GPU resource gate.
        async with _job_semaphore:
            await run_workflow(path, mode=mode, run_id=run_id, resume=resume, profile=profile)
    except Exception as exc:
        # Setup can fail before orchestration enters its own failure handler.
        store = _store()
        store.update_manifest(run_id, error=f"{type(exc).__name__}: {exc}", finished_at=time.time())
        store.set_run_status(run_id, "failed")
        logger.exception("content run %s failed", run_id)


@router.post("/runs", status_code=202, dependencies=[Depends(_require_write_auth)])
async def create_content_run(
    body: ContentRunIn, background: BackgroundTasks
) -> dict:
    """Start a content run in the background and return its id and source snapshot."""
    if body.mode not in ("full", "book"):
        raise HTTPException(422, "mode must be full or book")
    settings = load_settings()
    if body.profile:
        settings = replace(settings, profile_id=body.profile)
    try:
        episode_profile(settings, body.mode)
    except ValidationError as exc:
        raise HTTPException(422, str(exc)) from exc
    text, origin = _source_text(body, settings)
    if not text.strip():
        raise HTTPException(422, "source is empty")
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    run_id = body.run_id or f"{body.mode}-{digest[:12]}"
    store = _store()
    try:
        run = store.get_run(run_id)
    except KeyError:
        run = None
    if run is not None and run["settings"].get("profile_id"):
        saved_profile = run["settings"]["profile_id"]
        if body.profile and body.profile != saved_profile:
            raise HTTPException(409, "run already holds a different profile; use another run id")
        settings = replace(settings, profile_id=saved_profile)
    try:
        store.queue_run(
            run_id, mode=body.mode, source_id=stable_id("SRC", digest), source_hash=digest,
            source_text=text, settings=as_public_dict(settings),
        )
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    snapshot = store.run_dir(run_id) / "source.md"
    background.add_task(_run_content, str(snapshot), run_id, body.mode, True, settings.profile_id)
    return {
        "run_id": run_id,
        "mode": body.mode,
        "status": "queued",
        "source": str(snapshot),
        "source_path": origin,
    }


@router.get("/runs")
async def list_content_runs() -> dict:
    """Every content run, newest first."""
    return {"runs": _store().list_runs()}


@router.get("/profiles")
async def list_content_profiles() -> dict:
    """Episode profiles the UI may offer."""
    return {"profiles": available_profiles()}


@router.get("/providers")
async def list_content_providers() -> dict:
    """TTS providers, their languages and whether they are installed here."""
    return {"providers": capability_matrix(load_settings())}


@router.get("/runs/{run_id}")
async def get_content_run(run_id: str) -> dict:
    """Run state, stage table and manifest of one run."""
    store = _store()
    try:
        run = store.get_run(run_id)
    except KeyError:
        raise HTTPException(404, f"run not found: {run_id}") from None
    return {**run, "stages": store.stages(run_id)}


@router.post(
    "/runs/{run_id}/resume", status_code=202, dependencies=[Depends(_require_write_auth)]
)
async def resume_content_run(run_id: str, background: BackgroundTasks) -> dict:
    """Continue a run from its source snapshot and the last valid stage."""
    store = _store()
    try:
        run = store.get_run(run_id)
    except KeyError:
        raise HTTPException(404, f"run not found: {run_id}") from None
    if run["status"] in ("running", "queued"):
        raise HTTPException(409, f"run {run_id} is already {run['status']}")
    snapshot = store.run_dir(run_id) / "source.md"
    if not snapshot.is_file():
        raise HTTPException(409, f"run {run_id} has no source snapshot to resume from")
    text = load_markdown_file(snapshot)
    try:
        store.queue_run(
            run_id, mode=run["mode"], source_id=run["source_id"], source_hash=run["source_hash"],
            source_text=text, settings=run["settings"],
        )
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    background.add_task(_run_content, str(snapshot), run_id, run["mode"], True, run["settings"].get("profile_id"))
    return {"run_id": run_id, "mode": run["mode"], "status": "queued"}


@router.get("/runs/{run_id}/artifacts/{key}")
async def get_content_artifact(run_id: str, key: str):
    """One stored artifact: JSON as JSON, the report as plain text."""
    speech_plan = key.startswith("speech-plan-EP-") and all(
        ch.isalnum() or ch in "-_" for ch in key
    )
    if key not in _READABLE_ARTIFACTS and not speech_plan and not (
        key.startswith("episode-") and key.split("-")[-1] in ("script", "source-pack")
    ):
        raise HTTPException(404, f"unknown artifact: {key}")
    store = _store()
    try:
        store.get_run(run_id)
    except KeyError:
        raise HTTPException(404, f"run not found: {run_id}") from None
    if key == "report":
        path = store.artifact_path(run_id, key, ".md")
        if not path.is_file():
            raise HTTPException(404, "report not written yet")
        return PlainTextResponse(path.read_text(encoding="utf-8"))
    try:
        return store.read_json(run_id, key)
    except FileNotFoundError:
        raise HTTPException(404, f"artifact not written yet: {key}") from None


@router.get("/runs/{run_id}/audio/{episode_id}")
async def get_content_audio(run_id: str, episode_id: str) -> FileResponse:
    """The final audio of one episode, after QA passed."""
    store = _store()
    try:
        run = store.get_run(run_id)
    except KeyError:
        raise HTTPException(404, f"run not found: {run_id}") from None
    if run["status"] != "done":
        raise HTTPException(409, "audio is not final; the run must finish QA successfully")
    for entry in run["manifest"].get("audio") or []:
        if entry.get("episode_id") != episode_id:
            continue
        if not entry.get("qa", {}).get("ok"):
            raise HTTPException(409, "audio has not passed QA")
        path = Path(str(entry.get("path") or ""))
        if not path.is_file():
            raise HTTPException(410, "audio file is gone; run resume to rebuild it")
        media = "audio/mpeg" if path.suffix == ".mp3" else "audio/wav"
        return FileResponse(path, media_type=media, filename=path.name)
    raise HTTPException(404, f"no audio for {episode_id} in run {run_id}")
