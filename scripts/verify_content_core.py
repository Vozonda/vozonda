"""Manual local-model verification, never invoked by automated tests.

Run with the API venv from the repository root. Pass existing model/binary
paths. No model download, external LLM call, or credential is needed.
"""

import argparse
import asyncio
import json
from dataclasses import replace
from pathlib import Path

from vozonda_api.podcast_content import load_settings
from vozonda_api.podcast_content.bench import process_tree_memory, run_benchmark
from vozonda_api.podcast_content.workflows import run_workflow


async def verify(settings, source, run_id):
    with process_tree_memory() as memory:
        manifest = await run_workflow(source, mode="book", run_id=run_id, settings=settings)
    assert manifest["audio_status"] in ("done", "cached")
    return {"manifest": manifest, "memory": memory}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", type=Path, required=True)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--run-id", default="core-pipeline-fa-v1")
    args = parser.parse_args()
    repo = Path(__file__).resolve().parents[1]
    settings = replace(
        load_settings(), piper_model=str(args.model.resolve()),
        piper_binary=str(args.binary.resolve()), tts_engine="piper", tts_state="local",
        llm_state="simulated", language="fa", dry_run_voice=False, profile_id="book_series",
    )
    source = repo / "input" / "sample-podcast-source.md"
    result = asyncio.run(verify(settings, source, args.run_id))
    target = settings.output_dir / "content" / args.run_id / "verification.json"
    target.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    bench_dir = settings.output_dir / "content" / f"{args.run_id}-bench"
    try:
        benchmark = run_benchmark(
            settings, text="بهره‌وری تیم‌ها در سال ۱۴۰۳ به اندازه ۱۸ درصد رشد کرد.",
            out_dir=bench_dir, repeats=3,
        )
    except Exception as exc:
        bench_dir.mkdir(parents=True, exist_ok=True)
        (bench_dir / "failure.json").write_text(json.dumps({
            "status": "failed", "error": f"{type(exc).__name__}: {exc}",
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        raise
    (bench_dir / "benchmark.json").write_text(
        json.dumps(benchmark, ensure_ascii=False, indent=2), encoding="utf-8",
    )
    print(f"Verification: {target}")
    print(json.dumps({"memory": result["memory"], "benchmark": benchmark}, indent=2))


if __name__ == "__main__":
    main()
