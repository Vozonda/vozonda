"""Reproducible TTS benchmark (PHASE 13).

The same text is rendered several times by the selected provider. The result
records wall time and the Python allocation peak, plus the listening checklist
a human fills in (a file that renders fast can still sound wrong). It is a
report, not a test: tests use a fake renderer and never need a model.
"""

from __future__ import annotations

import time
import tracemalloc
from contextlib import contextmanager
from importlib import import_module
from pathlib import Path
from threading import Event, Thread

from .audio import Renderer, qa_wav
from .config import ContentSettings
from .errors import AudioError
from .tts_registry import create_renderer, select_provider

LISTENING_CHECKLIST = (
    "intelligible at 1x without reading the text",
    "pronunciation of names and numbers matches the source",
    "no clipping, dropouts or long unexpected silence",
    "volume is close to the previous episodes",
    "voice identity is stable across the episode",
)


@contextmanager
def process_tree_memory():
    """Sample real RSS including renderer children when psutil is available.

    Optional instrumentation, never installs a dependency. This is a sampled
    peak (20 ms interval), not a kernel-enforced memory budget.
    """
    result = {"rss_peak_mb": None, "rss_scope": "unavailable: install psutil to sample process-tree RSS"}
    try:
        psutil = import_module("psutil")
    except ImportError:
        yield result
        return
    process = psutil.Process()
    stop = Event()

    def sample():
        while True:
            total = 0
            try:
                members = [process, *process.children(recursive=True)]
            except (psutil.Error, OSError) as exc:
                members = [process]
                result["sampling_warning"] = type(exc).__name__
            for member in members:
                try:
                    total += member.memory_info().rss
                except (psutil.Error, OSError):
                    continue  # A renderer may exit between enumeration and read.
            result["rss_peak_mb"] = max(result["rss_peak_mb"] or 0, round(total / 1048576, 2))
            if stop.wait(0.02):
                break

    thread = Thread(target=sample, daemon=True)
    result["rss_scope"] = "sampled RSS sum: this process plus recursive children, 20 ms interval"
    try:
        thread.start()
    except RuntimeError as exc:
        result["rss_scope"] = f"unavailable: sampler thread could not start ({type(exc).__name__})"
        yield result
        return
    try:
        yield result
    finally:
        stop.set()
        thread.join()


def benchmark_renderer(
    renderer: Renderer,
    text: str,
    out_dir: Path,
    *,
    repeats: int = 3,
) -> dict:
    """Render one text ``repeats`` times and report time, RAM peak and QA."""
    if not renderer.available():
        raise AudioError(f"renderer {renderer.name} is not available")
    out_dir.mkdir(parents=True, exist_ok=True)
    durations: list[float] = []
    peaks: list[float] = []
    rss_peaks: list[float] = []
    rss_warnings: list[str] = []
    rss_scope = ""
    audios: list[float] = []
    for index in range(max(1, repeats)):
        target = out_dir / f"bench-{index:02d}.wav"
        tracemalloc.start()
        started = time.perf_counter()
        try:
            with process_tree_memory() as memory:
                renderer.render(text, target)
        finally:
            elapsed = time.perf_counter() - started
            _current, peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()
        durations.append(elapsed)
        peaks.append(peak / 1048576.0)
        if memory["rss_peak_mb"] is not None:
            rss_peaks.append(memory["rss_peak_mb"])
        rss_scope = memory["rss_scope"]
        if memory.get("sampling_warning"):
            rss_warnings.append(memory["sampling_warning"])
        qa = qa_wav(target)
        if not qa.ok:
            raise AudioError(f"benchmark render failed QA: {', '.join(qa.problems)}")
        audios.append(qa.duration_s)
    audio_seconds = sum(audios) / len(audios)
    seconds = sum(durations) / len(durations)
    return {
        "renderer": renderer.name,
        "state": renderer.state,
        "text_chars": len(text),
        "repeats": len(durations),
        "seconds_avg": round(seconds, 3),
        "seconds_min": round(min(durations), 3),
        "ram_peak_mb": round(max(peaks), 2),
        "ram_scope": "python allocations in this process; a subprocess renderer's own memory is not counted",
        "rss_peak_mb": max(rss_peaks) if rss_peaks else None,
        "rss_scope": rss_scope,
        "rss_sampling_warnings": sorted(set(rss_warnings)),
        "audio_seconds": round(audio_seconds, 3),
        "realtime_factor": round(audio_seconds / seconds, 2) if seconds else None,
        "listening_checklist": list(LISTENING_CHECKLIST),
        "listening_status": "pending_human_review",
    }


def run_benchmark(
    settings: ContentSettings,
    *,
    text: str,
    out_dir: Path,
    repeats: int = 3,
) -> dict:
    """Select the configured provider, then benchmark it."""
    provider, reason = select_provider(settings)
    if provider is None:
        raise AudioError(reason or "no TTS provider is available")
    renderer = create_renderer(provider, settings)
    return {
        "provider": provider.provider_id,
        **benchmark_renderer(renderer, text, out_dir, repeats=repeats),
    }
