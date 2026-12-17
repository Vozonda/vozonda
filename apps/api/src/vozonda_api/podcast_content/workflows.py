"""Run orchestration for Full Content and Book Adaptation (PHASE 10, 11, 15).

Both modes share the durable store but keep independent prompt templates,
planning rules and audit checks. A run resumes from the last stage whose
signature still matches; a finished run is not repeated.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

from . import audio
from .book import build_charter, empty_memory, update_memory
from .chunker import chunk_source
from .config import ContentSettings, as_public_dict, load_settings
from .coverage import audit_charter, audit_coverage
from .errors import AudioError, ContentError, CoverageError, ValidationError
from .grounding import audit_grounding
from .ids import sha256_text, stable_id
from .inventory import build_inventory
from .llm import LLMClient
from .markdown_input import load_markdown_file, parse_markdown
from .models import CoverageItem, ScriptSegment, SeriesMemory
from .planner import build_global_plan, plan_book_episodes, plan_full_content
from .profiles import episode_profile, resolve_speaker_mode, speaker_profiles
from .prompts import snapshot
from .scriptwriter import lint_episode, revise_for_coverage, validate_script, write_episode
from .store import ContentStore
from .tts_registry import create_renderer, select_provider

FULL_STAGES = ("input", "analyze", "inventory", "plan", "script", "audit", "audio", "package")
BOOK_STAGES = ("input", "analyze", "charter", "plan", "script", "audit", "audio", "package")


def _hash_json(value: Any) -> str:
    return sha256_text(json.dumps(value, sort_keys=True, ensure_ascii=False))


def _select_renderer(settings: ContentSettings) -> tuple[audio.Renderer | None, Any, str]:
    """Resolve the configured provider through the capability registry."""
    if settings.dry_run_voice or settings.tts_state == "simulated":
        return None, None, ""
    provider, reason = select_provider(settings)
    if provider is None:
        return None, None, reason
    renderer = create_renderer(provider, settings)
    if renderer is not None and not renderer.available():
        return None, provider, f"provider {provider.provider_id} is configured but its renderer is unavailable"
    return renderer, provider, ""


def _coverage_by_plan(report: dict, items: list[CoverageItem], plan: Any) -> dict:
    wanted = set(plan.coverage_item_ids)
    relevant = [item for item in items if item.item_id in wanted and item.required]
    payload = dict(report)
    payload["episode_id"] = plan.episode_id
    payload["total_required"] = len(relevant)
    payload["episode_required"] = len(relevant)
    payload["episode_missed"] = [
        item.item_id for item in relevant if item.coverage_status == "missed"
    ]
    return payload


def _write_report_md(
    store: ContentStore,
    run_id: str,
    *,
    title: str,
    mode: str,
    manifest: dict,
    reports: list[dict],
) -> Path:
    lines = [
        f"# {title}",
        "",
        f"- mode: {mode}",
        f"- llm state: {manifest.get('llm_state')}",
        f"- audio: {manifest.get('audio_status')}",
        "",
        "## Coverage",
        "",
    ]
    for report in reports:
        lines.extend(
            [
                f"### {report.get('episode_id', '')}",
                f"- required: {report.get('total_required')}",
                f"- covered: {report.get('covered')}",
                f"- partial: {report.get('partial')}",
                f"- missed: {report.get('missed')}",
                f"- number violations: {', '.join(report.get('number_violations') or []) or 'none'}",
            ]
        )
        grounding = report.get("grounding")
        if grounding:
            lines.append(
                "- grounding: "
                f"names={', '.join(grounding.get('unsupported_names') or []) or 'none'}, "
                f"claims={len(grounding.get('ungrounded_claims') or [])}"
            )
        lint = report.get("lint")
        if lint:
            warnings = lint.get("warnings") or []
            lines.append(f"- script lint warnings: {len(warnings)}")
            for warning in warnings:
                lines.append(f"  - {warning}")
        lines.append("")
        charter = report.get("charter")
        if charter:
            lines.extend(
                [
                    f"- charter missing must_cover: {', '.join(charter.get('missing_must_cover') or []) or 'none'}",
                    f"- charter forbidden present: {', '.join(charter.get('forbidden_present') or []) or 'none'}",
                    "",
                ]
            )
    if manifest.get("omissions"):
        lines.append("## Omissions")
        lines.append("")
        for omission in manifest["omissions"]:
            lines.append(f"- {omission}")
    return store.write_text(run_id, "report", "\n".join(lines) + "\n")


async def run_workflow(
    markdown_path: str | Path,
    *,
    mode: str = "full",
    run_id: str | None = None,
    resume: bool = False,
    settings: ContentSettings | None = None,
    llm: LLMClient | None = None,
    renderer: audio.Renderer | None = None,
    store: ContentStore | None = None,
    profile: str | None = None,
) -> dict:
    """Run or resume one content job. Returns the final manifest."""
    if mode not in ("full", "book"):
        raise ContentError(f"unknown mode: {mode}")
    settings = settings or load_settings()
    store = store or ContentStore(settings.db_path, settings.output_dir)
    if resume and run_id and not profile:
        try:
            saved_profile = store.get_run(run_id)["settings"].get("profile_id")
        except KeyError:
            saved_profile = None
        if saved_profile:
            settings = replace(settings, profile_id=saved_profile)
    if profile:
        settings = replace(settings, profile_id=profile)
    text = load_markdown_file(markdown_path)
    source_hash = sha256_text(text)
    source_id = stable_id("SRC", source_hash)
    derived_id = f"{mode}-{source_hash[:12]}"
    run_id = run_id or derived_id
    llm = llm or LLMClient(settings, store=store, run_id=run_id)
    provider = None
    audio_reason = ""
    if renderer is None:
        renderer, provider, audio_reason = _select_renderer(settings)
    resolved = episode_profile(settings, mode)
    if renderer is None and (settings.dry_run_voice or settings.tts_state == "simulated"):
        multi_supported = True
    else:
        multi_supported = bool(provider and provider.multi_speaker)
    effective_mode, speaker_note = resolve_speaker_mode(
        settings, multi_speaker_supported=multi_supported
    )
    effective = replace(settings, speaker_mode=effective_mode)
    default_voice = ""
    if provider is not None and provider.provider_id == "piper":
        default_voice = Path(settings.piper_model).stem
    elif provider is not None:
        default_voice = settings.tts_voice
    speakers = speaker_profiles(
        effective,
        speaker_mode=effective_mode,
        multi_speaker_supported=multi_supported,
        default_voice_id=default_voice,
    )
    allowed_speakers = [speaker.speaker_id for speaker in speakers]
    stages = FULL_STAGES if mode == "full" else BOOK_STAGES

    existing = None
    try:
        existing = store.get_run(run_id)
    except KeyError:
        existing = None
    if existing and existing["mode"] != mode:
        raise ContentError(f"run {run_id} already exists with a different mode")
    if existing and not resume:
        if existing["status"] in ("done", "script_ready") and existing["source_hash"] == source_hash:
            return existing["manifest"]
        if existing["source_hash"] != source_hash:
            raise ContentError(
                f"run {run_id} already exists with a different source; "
                "pass a new run id or delete the old run"
            )
        if existing["status"] == "running":
            raise ContentError(
                f"run {run_id} is not finished; use resume to continue it"
            )
    if existing is None:
        store.create_run(
            run_id,
            mode=mode,
            source_id=source_id,
            source_hash=source_hash,
            settings=as_public_dict(settings),
        )
    else:
        store.set_run_status(run_id, "running")

    store.set_run_context(run_id, source_id=source_id, source_hash=source_hash, settings=as_public_dict(settings))
    store.write_text(run_id, "source", text)

    started = time.time()
    manifest: dict[str, Any] = {
        "error": None,
        "failed_stage": None,
        "run_id": run_id,
        "mode": mode,
        "source_hash": source_hash,
        "source_id": source_id,
        "llm_state": settings.llm_state,
        "tts_state": settings.tts_state,
        "renderer": getattr(renderer, "name", None),
        "simulated_llm": llm.simulated,
        "prompt": {mode: snapshot(mode).to_dict()},
        "started_at": started,
        "profile": resolved.to_dict(),
        "speaker_mode": effective_mode,
        "speaker_mode_requested": settings.speaker_mode,
        "speakers": [speaker.to_dict() for speaker in speakers],
        "tts_provider": provider.provider_id if provider else None,
    }
    if speaker_note:
        manifest["speaker_note"] = speaker_note
    store.update_manifest(run_id, **manifest)
    store.set_stage(run_id, "package", "pending")
    try:
        source = parse_markdown(text, source_id=source_id, title=Path(markdown_path).stem)
        source.chunks = chunk_source(
            source.sections,
            token_budget=settings.token_budget,
            min_tokens=settings.min_tokens,
            overlap=settings.context_overlap,
        )
        store.write_json(run_id, "source-meta", {
            "source_id": source.source_id,
            "title": source.title,
            "content_hash": source.content_hash,
            "sections": [asdict(section) for section in source.sections],
            "chunks": [asdict(chunk) for chunk in source.chunks],
        })
        store.set_stage(run_id, "input", "done", signature=source_hash)
        store.set_stage(run_id, "analyze", "done", signature=source_hash)
        store.write_json(run_id, "episode-profile", resolved.to_dict())
        store.write_json(
            run_id, "speaker-profiles", [speaker.to_dict() for speaker in speakers]
        )

        chunk_sig = _hash_json([(c.chunk_id, c.content_hash) for c in source.chunks])
        items = build_inventory(source)
        inventory_sig = _hash_json([(i.item_id, i.statement) for i in items])
        if not store.stage_done(run_id, "inventory", inventory_sig):
            store.set_stage(run_id, "inventory", "running")
            store.write_json(run_id, "inventory", [item.to_dict() for item in items])
            store.set_stage(run_id, "inventory", "done", signature=inventory_sig)
        else:
            items = [CoverageItem.from_dict(row) for row in store.read_json(run_id, "inventory")]
        store.write_json(run_id, "chunks", [asdict(chunk) for chunk in source.chunks])
        manifest["sections"] = len(source.sections)
        manifest["chunks"] = len(source.chunks)
        manifest["inventory_items"] = len(items)

        memory: SeriesMemory | None = None
        charter = None
        if mode == "book":
            charter, decisions = build_charter(source, items, settings)
            store.write_json(run_id, "book-charter", charter.to_dict())
            store.write_json(run_id, "book-decisions", decisions)
            store.set_stage(run_id, "charter", "done", signature=chunk_sig)
            memory = empty_memory(charter.book_id)
            manifest["omissions"] = [
                f"{key}: {value['reason']}"
                for key, value in decisions.items()
                if value["decision"] in ("skipped", "merged_with_other_section")
            ]
            plans = plan_book_episodes(
                selected_sections=[s for s in source.sections if s.section_id in charter.valuable_sections],
                items=items,
                source_id=source_id,
                target_minutes=resolved.target_minutes,
                words_per_minute=resolved.words_per_minute,
                max_episodes=settings.max_episodes,
            )
        else:
            plans = plan_full_content(
                items,
                sections=source.sections,
                source_id=source_id,
                target_minutes=resolved.target_minutes,
                words_per_minute=resolved.words_per_minute,
                max_episodes=settings.max_episodes,
                language=settings.language,
            )
        global_plan = build_global_plan(plans, source=source, mode=mode, charter=charter)
        store.write_json(run_id, "global-plan", global_plan.to_dict())
        store.write_json(run_id, "episode-plans", [plan.to_dict() for plan in plans])
        store.set_stage(run_id, "plan", "done", signature=inventory_sig)
        manifest["episodes"] = [plan.episode_id for plan in plans]
        manifest["series_id"] = global_plan.series_id

        script_sig = _hash_json(
            {
                "plans": [plan.to_dict() for plan in plans],
                "prompt": snapshot(mode).to_dict(),
                "items": inventory_sig,
                "language": settings.language,
                "speakers": allowed_speakers,
                "llm": [settings.llm_state, settings.llm_base, settings.llm_model],
                "coverage": [settings.min_coverage_ratio, settings.max_revision_rounds],
                "charter": charter.to_dict() if charter else None,
                **({"book_source_contract": "episode-statements-v2"} if mode == "book" else {}),
            }
        )
        store.set_stage(run_id, "script", "running", signature=script_sig)
        all_segments = []
        reports = []
        lints: list[dict] = []
        for plan in plans:
            plan_items = [item for item in items if item.item_id in set(plan.coverage_item_ids)]
            episode_stage = f"script:{plan.episode_id}"
            episode_artifact = f"episode-{plan.order_index + 1:02d}-script"
            episode_sig = _hash_json({
                "script": script_sig, "plan": plan.to_dict(),
                "no_repeat": memory.no_repeat[-20:] if memory else None,
            })
            segments = None
            if resume and store.stage_done(run_id, episode_stage, episode_sig):
                try:
                    saved = store.read_json(run_id, episode_artifact)
                    loaded = [ScriptSegment(**line) for line in saved["lines"]]
                    validate_script([line.to_contract_line() for line in loaded], allowed_speakers)
                    if loaded and all(line.episode_id == plan.episode_id for line in loaded):
                        segments = loaded
                except (OSError, ValueError, KeyError, TypeError, ValidationError):
                    segments = None  # An incomplete artifact must be regenerated.
            if segments is None:
                store.set_stage(run_id, episode_stage, "running", signature=episode_sig)
                segments = await write_episode(
                    mode=mode,
                    plan=plan,
                    items=items,
                    settings=effective,
                    llm=llm,
                    must_cover=(charter.must_cover if charter else None),
                    can_skip=(charter.can_skip if charter else None),
                    forbidden=(charter.forbidden_to_introduce if charter else None),
                    no_repeat=(memory.no_repeat[-20:] if memory else None),
                )
            source_text = source.text
            allowed_numbers = {str(plan.order_index + 1), *re.findall(r"\d+", plan.title)}
            report = audit_coverage(
                segments,
                plan_items,
                source_text=source_text,
                allowed_numbers=allowed_numbers,
                full_threshold=settings.min_coverage_ratio,
            )
            if report.missed_items or report.partial_items:
                segments, report = revise_for_coverage(
                    segments,
                    report,
                    items,
                    plan,
                    effective,
                    source_text=source.text,
                    max_rounds=min(settings.max_revision_rounds, settings.max_audit_rounds),
                    allowed_numbers=allowed_numbers,
                    full_threshold=settings.min_coverage_ratio,
                )
            high_missed = [
                item
                for item in plan_items
                if item.importance == "high" and item.coverage_status == "missed"
            ]
            charter_findings = None
            if charter is not None:
                charter_findings = audit_charter(segments, charter, items)
                if charter_findings["forbidden_present"]:
                    raise CoverageError(
                        f"episode {plan.episode_id} introduced forbidden material: "
                        f"{charter_findings['forbidden_present']}"
                    )
            grounding = audit_grounding(
                segments,
                source_text,
                allowed={plan.title, plan.episode_id, resolved.label, source.title}
                | {section.title for section in source.sections},
            )
            if not grounding["ok"]:
                raise CoverageError(
                    f"episode {plan.episode_id} is not grounded in the source: "
                    f"names={grounding['unsupported_names']} "
                    f"claims={grounding['ungrounded_claims']}"
                )
            if not report.ok or high_missed:
                raise CoverageError(
                    f"episode {plan.episode_id} failed coverage: "
                    f"missed={report.missed} partial={report.partial} numbers={report.number_violations}"
                )
            episode_lines = [segment.to_contract_line() for segment in segments]
            validate_script(episode_lines, allowed_speakers)
            lint = lint_episode(episode_lines)
            store.write_json(run_id, episode_artifact, {
                "episode": plan.to_dict(),
                "lines": [segment.to_dict() for segment in segments],
                "coverage": report.to_dict(),
                "grounding": grounding,
                "lint": lint,
            })
            store.set_stage(run_id, episode_stage, "done", signature=episode_sig)
            store.write_json(run_id, f"episode-{plan.order_index + 1:02d}-source-pack", {
                "episode_id": plan.episode_id,
                "items": [item.to_dict() for item in plan_items],
            })
            reports.append(_coverage_by_plan(report.to_dict(), items, plan))
            reports[-1]["grounding"] = grounding
            reports[-1]["lint"] = lint
            lints.append({"episode_id": plan.episode_id, **lint})
            if charter_findings is not None:
                reports[-1]["charter"] = charter_findings
            all_segments.extend(segments)
            if memory is not None and charter is not None:
                section_ids = list(plan.section_ids)
                terms = [concept.get("statement", "") for concept in charter.key_concepts][:5]
                memory = update_memory(
                    memory,
                    plan=plan,
                    segments=segments,
                    covered_sections=section_ids,
                    introduced_terms=[term for term in terms if term],
                    source_hash=source_hash,
                )
                store.write_json(run_id, "series-memory", memory.to_dict())

        store.set_stage(run_id, "script", "done", signature=script_sig)
        store.write_json(run_id, "script", [segment.to_dict() for segment in all_segments])
        store.set_stage(run_id, "audit", "done", signature=script_sig)
        manifest["coverage"] = reports
        manifest["segments"] = len(all_segments)
        manifest["lint"] = lints

        if renderer is None:
            manifest["audio_status"] = "skipped"
            manifest["audio_reason"] = (
                audio_reason
                or "no local TTS renderer is available; set a TTS provider and its model, "
                "or keep the script package"
            )
            store.set_stage(run_id, "audio", "skipped", signature=script_sig)
        else:
            from .tts_registry import renderer_identity

            audio_sig = _hash_json(
                {
                    "adapter": audio.AUDIO_ADAPTER_VERSION,
                    "script": [segment.to_dict() for segment in all_segments],
                    "renderer": renderer.name,
                    "renderer_config": renderer_identity(renderer),
                    "state": renderer.state,
                    "model": getattr(renderer, "model_path", "") or settings.tts_http_model,
                    "endpoint": settings.tts_http_base,
                    "voices": [settings.tts_voice, settings.speaker_voices],
                    "pronunciation": {s.speaker_id: s.pronunciation for s in speakers},
                    "language": settings.language,
                    "format": settings.audio_format,
                    "lufs": settings.audio_target_lufs,
                    "min_seconds": settings.audio_min_seconds,
                    "pause_ms": settings.audio_pause_ms,
                    "target_dbfs": settings.audio_target_dbfs,
                    "length_scale": settings.piper_length_scale,
                    "sentence_silence": settings.piper_sentence_silence,
                    "noise_scale": settings.piper_noise_scale,
                    "noise_w": settings.piper_noise_w,
                    "fade_ms": settings.audio_fade_ms,
                    "duck_db": settings.audio_duck_db,
                    "music_db": settings.audio_music_db,
                    "music": settings.audio_music_path,
                }
            )
            music_path = (
                Path(settings.audio_music_path)
                if settings.audio_music_path and Path(settings.audio_music_path).is_file()
                else None
            )
            cached_audio = []
            if store.stage_done(run_id, "audio", audio_sig):
                try:
                    cached_audio = store.read_json(run_id, "audio-manifest")
                    if len(cached_audio) != len(plans) or any(
                        not Path(item["path"]).is_file() or Path(item["path"]).stat().st_size == 0
                        or not audio.qa_wav(Path(item["wav"])).ok
                        or not store.artifact_path(run_id, item["speech_plan"]).is_file()
                        for item in cached_audio
                    ):
                        cached_audio = []
                except (OSError, ValueError, KeyError, TypeError):
                    cached_audio = []
            if cached_audio:
                manifest["audio_status"] = "cached"
                manifest["audio"] = cached_audio
            else:
                store.set_stage(run_id, "audio", "running")
                episode_audios = []
                for plan in plans:
                    episode_segments = [
                        segment for segment in all_segments if segment.episode_id == plan.episode_id
                    ]
                    revision = audio.script_revision(episode_segments)
                    try:
                        paths, stats = await audio.render_episode_async(
                            run_id=run_id,
                            episode_id=plan.episode_id,
                            segments=episode_segments,
                            store=store,
                            renderer=renderer,
                            settings=settings,
                            revision=revision,
                            mode=mode,
                            speakers=speakers,
                        )
                        result = await asyncio.to_thread(
                            audio.assemble_episode,
                            paths=paths,
                            out_dir=store.run_dir(run_id) / "audio",
                            base_name=plan.episode_id,
                            settings=settings,
                            pauses_ms=stats.get("pauses_ms"),
                            music_path=music_path,
                        )
                    except Exception as exc:
                        store.set_stage(run_id, "audio", "failed", detail=str(exc))
                        raise AudioError(str(exc)) if not isinstance(exc, ContentError) else exc
                    episode_audios.append({"episode_id": plan.episode_id, **stats, **result})
                manifest["audio_status"] = "done"
                manifest["audio"] = episode_audios
                store.write_json(run_id, "audio-manifest", episode_audios)
                store.set_stage(run_id, "audio", "done", signature=audio_sig)

        report_path = _write_report_md(
            store,
            run_id,
            title=source.title,
            mode=mode,
            manifest=manifest,
            reports=reports,
        )
        manifest["report"] = str(report_path)
        manifest["finished_at"] = time.time()
        manifest["elapsed_s"] = round(manifest["finished_at"] - started, 2)
        manifest["status"] = "done" if manifest.get("audio_status") in ("done", "cached") else "script_ready"
        store.update_manifest(run_id, **manifest)
        store.set_stage(run_id, "package", "done", signature=script_sig)
        store.set_run_status(run_id, manifest["status"], stage="package")
        return manifest
    except (Exception, asyncio.CancelledError) as exc:
        stages_state = store.stages(run_id)
        current = next(
            (name for name in stages if stages_state.get(name, {}).get("status") == "running"),
            None,
        )
        if current:
            store.set_stage(run_id, current, "failed", detail=f"{type(exc).__name__}: {exc}")
        store.update_manifest(
            run_id,
            error=f"{type(exc).__name__}: {exc}",
            failed_stage=current,
            finished_at=time.time(),
        )
        store.set_run_status(run_id, "failed", stage=current)
        raise
    finally:
        pass
