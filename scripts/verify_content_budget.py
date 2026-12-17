"""Manually verify existing Piper audio and sampled process-tree memory budgets.

Run with the API environment. No dependencies or voices are downloaded. --out
is a directory containing verification.json and independently rendered WAVs.
RSS is sampled every 20 ms, not enforced as an operating-system memory cap.
"""

import argparse
import asyncio
import json
import math
import os
import platform
import sys
import time
from dataclasses import replace
from pathlib import Path

TEXT = (
    "بهره‌وری تیم‌ها در سال ۱۴۰۳ به اندازه ۱۸ درصد رشد کرد. "
    "برای تصمیم‌گیری بهتر، باید داده‌ها را با دقت بررسی کنیم و محدودیت‌های پژوهش را بشناسیم."
)
THREAD_VARIABLES = (
    "OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS",
    "NUMEXPR_NUM_THREADS", "VECLIB_MAXIMUM_THREADS", "BLIS_NUM_THREADS",
)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", type=Path, required=True, help="existing ONNX voice; never downloaded")
    parser.add_argument("--binary", type=Path, required=True, help="existing Piper executable")
    parser.add_argument("--out", type=Path, required=True, help="verification output directory")
    parser.add_argument("--concurrency", type=int, default=2)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--memory-budget-mb", type=float, required=True, help="sampled RSS budget in MiB")
    return parser.parse_args(argv)


def _bounded_environment():
    inherited = {key: os.environ.get(key) for key in THREAD_VARIABLES}
    for key in THREAD_VARIABLES:
        os.environ.setdefault(key, "1")
    return {
        "thread_variables": {key: os.environ[key] for key in THREAD_VARIABLES},
        "inherited_thread_variables": inherited,
        "policy": "set missing variables to 1 in this process only; preserve existing values",
        "constraints": [
            "No global Windows settings or operating-system memory limits are changed.",
            "RSS includes the harness and recursive children; unrelated host memory is not counted.",
            "20 ms sampling can miss shorter peaks; this is not a hard memory cap.",
            "Do not overlap this verification with tests or other render work.",
        ],
        "platform": platform.platform(),
        "python": sys.version,
        "pid": os.getpid(),
    }


def _failure(exc):
    return f"{type(exc).__name__}: {exc}"


def _memory_failure(memory, budget):
    peak = memory.get("rss_peak_mb")
    if not isinstance(peak, (int, float)) or not math.isfinite(peak) or peak <= 0:
        return "RSS measurement unavailable; install psutil in the API environment before verification"
    if peak > budget:
        return f"sampled process-tree RSS {peak} MiB exceeds budget {budget} MiB"
    if memory.get("sampling_warning"):
        return f"RSS sampling was incomplete: {memory['sampling_warning']}"
    return None


def _memory_report(memory):
    result = dict(memory)
    peak = result.get("rss_peak_mb")
    if isinstance(peak, (int, float)) and not math.isfinite(peak):
        result["rss_peak_mb"] = None
    return result


async def verify(args):
    """Return an inspectable report, writing it even when validation/rendering fails."""
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    report = {
        "status": "running",
        "text": TEXT,
        "parameters": {
            "model": str(args.model.resolve()), "binary": str(args.binary.resolve()),
            "out": str(out), "concurrency": args.concurrency, "repeats": args.repeats,
            "memory_budget_mb": (
                args.memory_budget_mb if math.isfinite(args.memory_budget_mb) else str(args.memory_budget_mb)
            ),
            "memory_unit": "MiB",
            "memory_sampling_interval_ms": 20, "hard_memory_cap": False,
            "allow_model_download": False, "language": "fa", "engine": "piper",
        },
        "environment": _bounded_environment(),
        "sequential": [], "concurrent": None, "failures": [],
        "listening_status": "pending_human_review",
        "listening_checklist": [
            "intelligible Persian at 1x without reading the text",
            "names, numbers and half-spaces pronounced correctly",
            "no clipping, dropouts or unexpected silence",
            "stable volume and voice across sequential and concurrent renders",
        ],
    }
    started = time.perf_counter()
    try:
        if args.repeats < 1 or args.concurrency < 1:
            raise ValueError("repeats and concurrency must be positive")
        if not math.isfinite(args.memory_budget_mb) or args.memory_budget_mb <= 0:
            raise ValueError("memory-budget-mb must be finite and positive")
        if not args.model.is_file():
            raise FileNotFoundError(f"existing Piper model required: {args.model}")
        if not args.binary.is_file():
            raise FileNotFoundError(f"existing Piper binary required: {args.binary}")

        # Keep imports lazy: importing this script never loads a voice engine.
        from vozonda_api.podcast_content.audio import PiperRenderer, qa_wav
        from vozonda_api.podcast_content.bench import process_tree_memory
        from vozonda_api.podcast_content.config import load_settings

        settings = replace(
            load_settings(), piper_model=str(args.model.resolve()),
            piper_binary=str(args.binary.resolve()), output_dir=out,
            language="fa", tts_engine="piper", tts_state="local", dry_run_voice=False,
        )
        render_options = {
            "length_scale": settings.piper_length_scale,
            "sentence_silence": settings.piper_sentence_silence,
            "noise_scale": settings.piper_noise_scale, "noise_w": settings.piper_noise_w,
        }
        report["parameters"]["piper_options"] = render_options

        async def render_one(target):
            item = {"path": str(target), "status": "running", "failures": []}
            before = time.perf_counter()
            try:
                # Never accept a stale WAV from an earlier invocation as new output.
                target.unlink(missing_ok=True)
                renderer = PiperRenderer(settings.piper_model, binary=settings.piper_binary, **render_options)
                await renderer.arender(TEXT, target)
                qa = qa_wav(target)
                item["qa"] = qa.to_dict()
                item["audio_seconds"] = qa.duration_s
                if not qa.ok:
                    raise AssertionError(f"audio QA failed: {', '.join(qa.problems)}")
                item["status"] = "passed"
            except Exception as exc:
                item["status"] = "failed"
                item["failures"].append(_failure(exc))
            finally:
                item["wall_seconds"] = time.perf_counter() - before
            return item

        for index in range(args.repeats):
            with process_tree_memory() as memory:
                item = await render_one(out / f"sequential-{index:02d}.wav")
            # The sampler finalizes its dictionary when the context exits.
            item["memory"] = _memory_report(memory)
            failure = _memory_failure(memory, args.memory_budget_mb)
            if failure:
                item["status"] = "failed"
                item["failures"].append(failure)
            report["sequential"].append(item)
            report["failures"].extend(f"sequential {index}: {failure}" for failure in item["failures"])

        before = time.perf_counter()
        with process_tree_memory() as memory:
            items = await asyncio.gather(*(
                render_one(out / f"concurrent-{index:02d}.wav") for index in range(args.concurrency)
            ))
        concurrent = {
            "renders": items, "memory": _memory_report(memory),
            "wall_seconds": time.perf_counter() - before, "failures": [],
        }
        report["concurrent"] = concurrent
        failure = _memory_failure(memory, args.memory_budget_mb)
        if failure:
            concurrent["failures"].append(failure)
        for index, item in enumerate(items):
            concurrent["failures"].extend(f"render {index}: {failure}" for failure in item["failures"])
        concurrent["status"] = "failed" if concurrent["failures"] else "passed"
        report["failures"].extend(f"concurrent: {failure}" for failure in concurrent["failures"])
        report["status"] = "failed" if report["failures"] else "passed"
    except asyncio.CancelledError:
        report["status"] = "failed"
        report["failures"].append("CancelledError: verification cancelled")
        raise
    except Exception as exc:
        report["status"] = "failed"
        report["failures"].append(_failure(exc))
    finally:
        report["wall_seconds"] = time.perf_counter() - started
        (out / "verification.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8",
        )
    return report


def main(argv=None):
    args = parse_args(argv)
    report = asyncio.run(verify(args))
    print(f"{report['status']}: {args.out.resolve() / 'verification.json'}")
    return 0 if report["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
