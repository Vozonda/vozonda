"""Local command line for the content layer.

Examples:
    python -m vozonda_api.podcast_content run book.md --mode full
    python -m vozonda_api.podcast_content run book.md --mode book --resume
    python -m vozonda_api.podcast_content status
    python -m vozonda_api.podcast_content status full-0123456789ab
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from .config import load_settings
from .profiles import available_profiles
from .store import ContentStore
from .tts_registry import capability_matrix
from .workflows import run_workflow


def _print_manifest(manifest: dict) -> None:
    print(f"run: {manifest.get('run_id')}")
    print(f"mode: {manifest.get('mode')}")
    print(f"status: {manifest.get('status')}")
    print(f"episodes: {len(manifest.get('episodes') or [])}")
    print(f"llm: {manifest.get('llm_state')} (simulated={manifest.get('simulated_llm')})")
    print(f"audio: {manifest.get('audio_status')}")
    if manifest.get("audio_reason"):
        print(f"audio note: {manifest['audio_reason']}")
    for report in manifest.get("coverage") or []:
        print(
            f"coverage {report.get('episode_id')}: "
            f"{report.get('covered')}/{report.get('total_required')} covered, "
            f"{report.get('missed')} missed"
        )
    print(f"report: {manifest.get('report')}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="vozonda-content", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    run_parser = sub.add_parser("run", help="run one Markdown source")
    run_parser.add_argument("markdown")
    run_parser.add_argument("--mode", choices=("full", "book"), default="full")
    run_parser.add_argument("--run-id", default=None)
    run_parser.add_argument("--profile", default=None, help="episode profile id")
    run_parser.add_argument("--resume", action="store_true")
    run_parser.add_argument("--json", action="store_true", help="print the full manifest as JSON")

    status_parser = sub.add_parser("status", help="show one run or list all runs")
    status_parser.add_argument("run_id", nargs="?")
    status_parser.add_argument("--json", action="store_true")

    profiles_parser = sub.add_parser("profiles", help="list episode profiles")
    profiles_parser.add_argument("--json", action="store_true")

    providers_parser = sub.add_parser("providers", help="list TTS providers and capabilities")
    providers_parser.add_argument("--json", action="store_true")

    bench_parser = sub.add_parser("bench", help="benchmark the configured TTS provider")
    bench_parser.add_argument("--text", default="This is a short benchmark of the podcast voice.")
    bench_parser.add_argument("--out", default=None)
    bench_parser.add_argument("--repeats", type=int, default=3)
    bench_parser.add_argument("--json", action="store_true")

    parse_parser = sub.add_parser("parse", help="parse a written script with markers")
    parse_parser.add_argument("script", help="text file with 'speaker: text' lines")
    parse_parser.add_argument("--speakers", default="solo,a,b")
    parse_parser.add_argument("--episode-id", default="")
    parse_parser.add_argument("--out", default=None, help="write the parsed JSON here")
    parse_parser.add_argument("--json", action="store_true")

    args = parser.parse_args(argv)
    settings = load_settings()
    payload: dict | list[dict]
    if args.command == "profiles":
        payload = available_profiles()
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            for item in payload:
                print(f"{item['profile_id']}\t{item['target_minutes']} min\t{item['tone']}")
        return 0
    if args.command == "providers":
        payload = capability_matrix(settings)
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            for item in payload:
                print(
                    f"{item['provider_id']}\t{item['location']}\t"
                    f"installed={item['installed']}\tlanguage={item['supports_language']}"
                )
        return 0
    if args.command == "bench":
        from .bench import run_benchmark

        out_dir = Path(args.out) if args.out else settings.output_dir / "bench"
        payload = run_benchmark(settings, text=args.text, out_dir=out_dir, repeats=args.repeats)
        payload_path = out_dir / "benchmark.json"
        payload_path.parent.mkdir(parents=True, exist_ok=True)
        payload_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(
                f"{payload['provider']}: {payload['seconds_avg']}s avg, "
                f"{payload['realtime_factor']}x realtime, {payload['ram_peak_mb']} MB peak"
            )
            print(f"report: {payload_path}")
        return 0
    if args.command == "parse":
        from .script_parser import parse_script_text

        text = Path(args.script).read_text(encoding="utf-8")
        parsed = parse_script_text(
            text,
            allowed_speakers=[part.strip() for part in args.speakers.split(",") if part.strip()],
            episode_id=args.episode_id,
        )
        payload = parsed.to_dict()
        if args.out:
            out_path = Path(args.out)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(f"segments: {len(parsed.segments)}")
            print(f"directives: {', '.join(d.kind for d in parsed.directives) or 'none'}")
            if args.out:
                print(f"parsed: {args.out}")
        return 0
    if args.command == "status":
        store = ContentStore(settings.db_path, settings.output_dir)
        if args.run_id:
            try:
                run = store.get_run(args.run_id)
            except KeyError:
                print(f"run not found: {args.run_id}", file=sys.stderr)
                return 2
            payload = {**run, "stages": store.stages(args.run_id)}
            if args.json:
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                _print_manifest({**run["manifest"], "run_id": run["id"], "status": run["status"]})
                for name, stage in payload["stages"].items():
                    print(f"  {name}: {stage['status']} {stage['detail']}".rstrip())
            return 0
        runs = store.list_runs()
        if args.json:
            print(json.dumps(runs, ensure_ascii=False, indent=2))
        else:
            for run in runs:
                print(f"{run['id']}\t{run['mode']}\t{run['status']}\t{run['current_stage'] or ''}")
        return 0

    manifest = asyncio.run(
        run_workflow(
            args.markdown,
            mode=args.mode,
            run_id=args.run_id,
            resume=args.resume,
            profile=args.profile,
        )
    )
    if args.json:
        print(json.dumps(manifest, ensure_ascii=False, indent=2))
    else:
        _print_manifest(manifest)
    return 0 if manifest.get("status") in ("done", "script_ready") else 1


if __name__ == "__main__":
    raise SystemExit(main())
