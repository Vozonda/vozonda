"""Segment rendering, cache, assembly and audio QA (PHASE 14).

A segment is cached by its full render signature. A resume renders only the
segments whose text or voice settings changed. A zero-byte file, a silent
file or a clipped file fails QA and can never be exported as final.

Two rules aim to reduce discontinuity, without guaranteeing naturalness:

* consecutive lines of the same speaker are merged into one utterance, so the
  voice reads a paragraph and not a pile of fragments;
* every utterance is levelled to the same loudness and separated by a real
  pause. Piper can still split sentences and the joins may remain audible.
"""

from __future__ import annotations

import array
import asyncio
import hashlib
import json
import math
import shutil
import subprocess
import sys
import tempfile
import wave
from collections.abc import Generator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from ..pronunciation import apply_pronunciations
from .config import ContentSettings, pronunciation_map
from .errors import AudioError
from .ids import sha256_text, stable_id
from .models import AudioQa, RenderSignature, ScriptSegment, SpeakerProfile
from .profiles import pronunciation_for_speaker
from .prompts import snapshot
from .store import ContentStore
from .textnorm import normalize_for_tts

_STOPS = ".!?؟…:؛"
AUDIO_ADAPTER_VERSION = "content-5-provider-contracts"


class Renderer(Protocol):
    name: str
    state: str

    def available(self) -> bool: ...

    def render(self, text: str, out_path: Path) -> None: ...


@dataclass
class PiperRenderer:
    """Local CPU TTS through Vozonda's voice stage and registered renderer."""

    model_path: str
    binary: str = "piper"
    name: str = "piper"
    state: str = "local"
    length_scale: float = 1.0
    sentence_silence: float = 0.25
    noise_scale: float = 0.5
    noise_w: float = 0.6

    def available(self) -> bool:
        return bool(self.model_path) and Path(self.model_path).is_file() and bool(
            shutil.which(self.binary)
        )

    def render(self, text: str, out_path: Path) -> None:
        asyncio.run(self.arender(text, out_path))

    async def arender(self, text: str, out_path: Path) -> None:
        if not self.available():
            raise AudioError(
                "piper is not installed or VOZONDA_CONTENT_PIPER_MODEL is not set; "
                "install the tts-piper extra and point the model env var at an ONNX voice"
            )
        from vozonda_api.pipeline import render_tts_config

        out_path.parent.mkdir(parents=True, exist_ok=True)
        # A fresh work directory prevents the renderer's private turn cache from
        # bypassing the content layer's signature/QA or benchmark repetitions.
        with tempfile.TemporaryDirectory(prefix="core-piper-", dir=out_path.parent) as directory:
            work = Path(directory)
            rendered = work / "speech.wav"
            config = work / "voice.json"
            config.write_text(json.dumps({
                "segments": [{"speaker": "solo", "text": text}],
                "voices": {"solo": {"timbre": Path(self.model_path).stem}},
                "gap_ms": 0,
                "out": str(rendered.resolve()),
                "piper_model": str(Path(self.model_path).resolve()),
                "piper_binary": self.binary,
                "allow_model_download": False,
                "piper_options": {
                    "length_scale": self.length_scale,
                    "sentence_silence": self.sentence_silence,
                    "noise_scale": self.noise_scale,
                    "noise_w": self.noise_w,
                },
            }, ensure_ascii=False), encoding="utf-8")
            try:
                await render_tts_config(
                    "piper", config, job_id=f"content-{work.name}",
                    python=sys.executable, strict=True,
                )
            except RuntimeError as exc:
                raise AudioError(str(exc)) from exc
            rendered.replace(out_path)


@dataclass
class RenderUnit:
    """One utterance sent to the voice: a whole paragraph, not one line."""

    speaker: str
    text: str
    pause_ms: int
    source_indexes: list[int] = field(default_factory=list)


def build_render_units(
    segments: list[ScriptSegment],
    *,
    language: str = "fa",
    pause_ms: int = 350,
    speakers: list[SpeakerProfile] | None = None,
) -> list[RenderUnit]:
    """Merge consecutive lines of one speaker into a single utterance.

    This reduces separate renderer calls, not necessarily model inferences:
    the installed Piper can still synthesize sentences independently.
    """
    units: list[RenderUnit] = []
    dictionaries = {
        profile.speaker_id: pronunciation_map(profile.pronunciation)
        for profile in (speakers or [])
    }
    for index, segment in enumerate(segments):
        entries = [
            {"term": term, "say": say, "match_case": False}
            for term, say in dictionaries.get(segment.speaker, {}).items()
        ]
        text = normalize_for_tts(apply_pronunciations(segment.text, entries), language)
        if not text:
            continue
        if units and units[-1].speaker == segment.speaker:
            previous = units[-1]
            previous.text = f"{previous.text} {text}"
            previous.pause_ms = max(previous.pause_ms, segment.pause_ms, pause_ms)
            previous.source_indexes.append(index)
            continue
        units.append(
            RenderUnit(
                speaker=segment.speaker,
                text=text,
                pause_ms=max(segment.pause_ms, pause_ms),
                source_indexes=[index],
            )
        )
    return units


def render_signature(
    segment: ScriptSegment,
    settings: ContentSettings,
    *,
    provider: str,
    model: str,
    revision: str,
    voice_id: str = "",
    mode: str = "full",
    pronunciation: dict[str, str] | None = None,
    renderer_config: str = "",
) -> RenderSignature:
    prompt = snapshot(mode)
    return RenderSignature(
        text_hash=sha256_text(segment.text),
        prompt_id=prompt.key(),
        prompt_hash=prompt.system_hash,
        provider=provider,
        model=model,
        revision=revision,
        voice_id=voice_id or segment.speaker,
        language=settings.language,
        speed=1.0,
        style=settings.speaker_mode,
        adapter_version=AUDIO_ADAPTER_VERSION,
        postprocess={
            "renderer_config": renderer_config,
            "sample_rate": settings.audio_sample_rate,
            "format": settings.audio_format,
            "pause_ms": settings.audio_pause_ms,
            "target_dbfs": settings.audio_target_dbfs,
            "length_scale": settings.piper_length_scale,
            "sentence_silence": settings.piper_sentence_silence,
            "noise_scale": settings.piper_noise_scale,
            "noise_w": settings.piper_noise_w,
            "endpoint_hash": sha256_text(settings.tts_http_base),
            "pronunciation_hash": sha256_text(json.dumps(
                pronunciation or {}, sort_keys=True, ensure_ascii=False,
            )),
        },
    )


def segment_id(segment: ScriptSegment, signature: RenderSignature) -> str:
    return stable_id("SEG", signature.digest(), segment.text[:40])


def qa_wav(path: Path) -> AudioQa:
    """Read a PCM WAV and report duration, level, silence and clipping."""
    problems: list[str] = []
    if not path.is_file() or path.stat().st_size == 0:
        return AudioQa(False, 0.0, None, None, False, True, ["empty file"])
    try:
        with wave.open(str(path), "rb") as handle:
            width = handle.getsampwidth()
            rate = handle.getframerate()
            frames = handle.getnframes()
            raw = handle.readframes(frames)
    except (wave.Error, EOFError) as exc:
        return AudioQa(False, 0.0, None, None, False, True, [f"unreadable WAV: {exc}"])

    if width != 2:
        return AudioQa(False, frames / rate if rate else 0.0, None, None, False, False, ["unsupported sample width"])
    if not raw:
        problems.append("no audio frames")

    samples = array.array("h")
    samples.frombytes(raw[: len(raw) - (len(raw) % 2)])
    if not samples:
        problems.append("no audio frames")
    peak = max((abs(value) for value in samples), default=0) / 32768.0
    near_full = sum(1 for value in samples if abs(value) >= 32735)
    clip_ratio = near_full / len(samples) if samples else 0.0
    mean_square = (
        sum(value * value for value in samples) / len(samples) / (32768.0 * 32768.0)
        if samples
        else 0.0
    )
    rms = math.sqrt(mean_square)
    mean_db = 20 * math.log10(rms) if rms > 0 else None
    max_db = 20 * math.log10(peak) if peak > 0 else None
    duration = frames / rate if rate else 0.0
    silence = rms < 1e-3
    # Normalized TTS touches full scale on a few samples; sustained flat tops
    # are the real defect. More than 0.5% of samples at the ceiling fails.
    clipped = clip_ratio > 0.005
    if silence:
        problems.append("silence")
    if clipped:
        problems.append("clipping")
    if duration <= 0:
        problems.append("zero duration")
    return AudioQa(
        ok=not problems,
        duration_s=duration,
        mean_volume_db=mean_db,
        max_volume_db=max_db,
        clipped=clipped,
        silence=silence,
        problems=problems,
    )


def normalize_wav_loudness(path: Path, target_dbfs: float, peak_ceiling: float = 0.97) -> float:
    """Scale a PCM WAV to one loudness. Returns the applied gain in dB.

    Without this step each render keeps the level the model happened to pick,
    and the listener hears a different "speaker" every few sentences.
    """
    with wave.open(str(path), "rb") as handle:
        channels = handle.getnchannels()
        width = handle.getsampwidth()
        rate = handle.getframerate()
        frames = handle.getnframes()
        raw = handle.readframes(frames)
    if width != 2 or not raw:
        return 0.0
    samples = array.array("h")
    samples.frombytes(raw[: len(raw) - (len(raw) % 2)])
    if not samples:
        return 0.0
    mean_square = sum(value * value for value in samples) / len(samples)
    rms = math.sqrt(mean_square) / 32768.0
    if rms <= 0:
        return 0.0
    target = 10 ** (target_dbfs / 20.0)
    gain = target / rms
    peak = max(abs(value) for value in samples) / 32768.0
    if peak > 0 and peak * gain > peak_ceiling:
        gain = peak_ceiling / peak
    if abs(gain - 1.0) < 0.01:
        return 0.0
    scaled = array.array("h", (max(-32768, min(32767, round(value * gain))) for value in samples))
    tmp = path.with_suffix(".norm.wav")
    with wave.open(str(tmp), "wb") as out:
        out.setnchannels(channels)
        out.setsampwidth(width)
        out.setframerate(rate)
        out.writeframes(scaled.tobytes())
    tmp.replace(path)
    return 20 * math.log10(gain)


def fade_wav(path: Path, fade_ms: int, *, out_path: Path | None = None) -> Path:
    """Apply a linear fade-in and fade-out, in place unless ``out_path`` is given."""
    if fade_ms <= 0:
        return path
    with wave.open(str(path), "rb") as handle:
        channels = handle.getnchannels()
        width = handle.getsampwidth()
        rate = handle.getframerate()
        frames = handle.getnframes()
        raw = handle.readframes(frames)
    if width != 2 or not raw:
        return path
    samples = array.array("h")
    samples.frombytes(raw[: len(raw) - (len(raw) % 2)])
    total_frames = len(samples) // channels
    ramp = min(int(rate * fade_ms / 1000), total_frames // 2)
    if ramp <= 0:
        return path
    for frame in range(ramp):
        factor = frame / ramp
        for channel in range(channels):
            index = frame * channels + channel
            samples[index] = int(samples[index] * factor)
            mirror = (total_frames - 1 - frame) * channels + channel
            samples[mirror] = int(samples[mirror] * factor)
    target = out_path or path
    tmp = target.with_suffix(".fade.wav")
    with wave.open(str(tmp), "wb") as out:
        out.setnchannels(channels)
        out.setsampwidth(width)
        out.setframerate(rate)
        out.writeframes(samples.tobytes())
    tmp.replace(target)
    return target


def mix_music_bed(
    speech_path: Path,
    music_path: Path,
    out_path: Path,
    *,
    music_db: float = -24.0,
    duck_db: float = -18.0,
    fade_ms: int = 1200,
    duck_window_ms: int = 50,
) -> dict:
    """Lay a looped music bed under speech with ducking and fades.

    Ducking is deterministic: the music drops by ``duck_db`` while the speech
    envelope of a window is above a tenth of the episode's mean level, and
    comes back between lines. The result never clips.
    """
    if not speech_path.is_file():
        raise AudioError(f"speech file is missing: {speech_path.name}")
    if not music_path.is_file():
        raise AudioError(f"music file is missing: {music_path.name}")
    with wave.open(str(speech_path), "rb") as handle:
        channels = handle.getnchannels()
        width = handle.getsampwidth()
        rate = handle.getframerate()
        speech = array.array("h")
        speech.frombytes(handle.readframes(handle.getnframes()))
    with wave.open(str(music_path), "rb") as handle:
        if handle.getsampwidth() != 2 or handle.getframerate() != rate:
            raise AudioError("music must be 16-bit PCM at the episode sample rate")
        music_channels = handle.getnchannels()
        music = array.array("h")
        music.frombytes(handle.readframes(handle.getnframes()))
    if width != 2 or not speech or not music:
        raise AudioError("speech and music must both contain 16-bit audio")
    frame_count = len(speech) // channels
    music_frames = len(music) // music_channels
    base_gain = 10 ** (music_db / 20.0)
    duck_gain = 10 ** (duck_db / 20.0)
    window = max(1, int(rate * duck_window_ms / 1000))
    levels: list[float] = []
    for start in range(0, frame_count, window):
        end = min(frame_count, start + window)
        total = 0.0
        for frame in range(start, end):
            value = speech[frame * channels] / 32768.0
            total += value * value
        levels.append(math.sqrt(total / max(1, end - start)))
    mean_level = sum(levels) / len(levels) if levels else 0.0
    threshold = mean_level * 0.1
    mixed = array.array("h", [0] * len(speech))
    fade_frames = max(1, int(rate * fade_ms / 1000))
    for frame in range(frame_count):
        window_index = min(len(levels) - 1, frame // window)
        gain = base_gain * (duck_gain if levels[window_index] > threshold else 1.0)
        if frame < fade_frames:
            gain *= frame / fade_frames
        remaining = frame_count - 1 - frame
        if remaining < fade_frames:
            gain *= remaining / fade_frames
        music_frame = frame % music_frames
        for channel in range(channels):
            music_index = music_frame * music_channels + (channel % music_channels)
            speech_value = speech[frame * channels + channel]
            value = speech_value + int(music[music_index] * gain)
            mixed[frame * channels + channel] = max(-32768, min(32767, value))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_suffix(".mix.wav")
    with wave.open(str(tmp), "wb") as out:
        out.setnchannels(channels)
        out.setsampwidth(width)
        out.setframerate(rate)
        out.writeframes(mixed.tobytes())
    tmp.replace(out_path)
    return {
        "duration_s": round(frame_count / rate, 3),
        "music_db": music_db,
        "duck_db": duck_db,
        "fade_ms": fade_ms,
    }


def concat_wavs(paths: list[Path], out_path: Path, pauses_ms: list[int] | None = None) -> Path:
    """Join PCM WAV segments in order; refuse an empty or mismatched set.

    ``pauses_ms[i]`` is the silence written after segment ``i``.
    """
    if not paths:
        raise AudioError("no segments to assemble")
    missing = [path.name for path in paths if not path.is_file()]
    if missing:
        raise AudioError(f"segment file is missing: {', '.join(missing[:5])}")
    with wave.open(str(paths[0]), "rb") as first:
        channels = first.getnchannels()
        width = first.getsampwidth()
        rate = first.getframerate()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_suffix(".tmp.wav")
    with wave.open(str(tmp), "wb") as out:
        out.setnchannels(channels)
        out.setsampwidth(width)
        out.setframerate(rate)
        for index, path in enumerate(paths):
            with wave.open(str(path), "rb") as handle:
                if (
                    handle.getnchannels() != channels
                    or handle.getsampwidth() != width
                    or handle.getframerate() != rate
                ):
                    raise AudioError(f"segment format mismatch: {path.name}")
                out.writeframes(handle.readframes(handle.getnframes()))
            pause = pauses_ms[index] if pauses_ms and index < len(pauses_ms) else 0
            if pause > 0:
                out.writeframes(b"\x00\x00" * (channels * int(rate * pause / 1000)))
    tmp.replace(out_path)
    return out_path


def transcode_mp3(wav_path: Path, mp3_path: Path, target_lufs: float = -16.0) -> Path | None:
    """Convert to MP3 when ffmpeg exists; return None when it does not."""
    binary = shutil.which("ffmpeg")
    if not binary:
        return None
    proc = subprocess.run(
        [
            binary,
            "-y",
            "-i",
            str(wav_path),
            "-af",
            f"loudnorm=I={target_lufs}:TP=-1.5:LRA=11",
            "-codec:a",
            "libmp3lame",
            "-b:a",
            "128k",
            str(mp3_path),
        ],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0 or not mp3_path.is_file() or mp3_path.stat().st_size == 0:
        raise AudioError(f"ffmpeg failed: {proc.stderr.decode('utf-8', 'replace')[:300]}")
    return mp3_path


def _render_episode_steps(
    *,
    run_id: str,
    episode_id: str,
    segments: list[ScriptSegment],
    store: ContentStore,
    renderer: Renderer,
    settings: ContentSettings,
    revision: str,
    mode: str = "full",
    use_cache: bool = True,
    speakers: list[SpeakerProfile] | None = None,
) -> Generator[tuple[str, Path, str], None, tuple[list[Path], dict]]:
    """Render all utterances; reuse only a cache entry with the same signature."""
    if not renderer.available():
        raise AudioError(f"renderer {renderer.name} is not available")
    if speakers is None:
        speakers = [
            SpeakerProfile(
                speaker_id=speaker, display_name=speaker, role="narrator",
                pronunciation=pronunciation_for_speaker(settings, speaker),
            )
            for speaker in sorted({segment.speaker for segment in segments})
        ]
    dictionaries = {
        profile.speaker_id: pronunciation_map(profile.pronunciation) for profile in speakers
    }
    units = build_render_units(
        segments,
        language=settings.language,
        pause_ms=settings.audio_pause_ms,
        speakers=speakers,
    )
    if not units:
        raise AudioError("no speakable text in this episode")
    out_dir = store.run_dir(run_id) / "segments" / episode_id
    out_dir.mkdir(parents=True, exist_ok=True)
    # This speech-only artifact is inspectable even when all audio is cached.
    # Source text, script artifacts and coverage evidence are never rewritten.
    speech_artifact = f"speech-plan-{episode_id}"
    store.write_json(run_id, speech_artifact, {
        "adapter": AUDIO_ADAPTER_VERSION,
        "episode_id": episode_id,
        "language": settings.language,
        "pronunciation": dictionaries,
        "units": [
            {
                "speaker": unit.speaker,
                "text": unit.text,
                "source_indexes": unit.source_indexes,
                "source_texts": [segments[i].text for i in unit.source_indexes],
                "pause_ms": unit.pause_ms,
            }
            for unit in units
        ],
    })
    paths: list[Path] = []
    pauses: list[int] = []
    rendered = 0
    reused = 0
    for index, unit in enumerate(units):
        from .tts_registry import renderer_identity

        proxy = ScriptSegment(
            speaker=unit.speaker,
            text=unit.text,
            episode_id=episode_id,
        )
        signature = render_signature(
            proxy,
            settings,
            provider=renderer.name,
            model=str(getattr(renderer, "model_path", "") or settings.tts_http_model or renderer.name),
            revision=revision,
            mode=mode,
            voice_id=str(settings.speaker_voices.get(unit.speaker) or settings.tts_voice or unit.speaker),
            pronunciation=dictionaries.get(unit.speaker, {}),
            renderer_config=renderer_identity(renderer, unit.speaker),
        )
        sid = segment_id(proxy, signature)
        cached = store.get_segment(run_id, sid)
        target = out_dir / f"{index:04d}-{sid}.wav"
        if use_cache and cached and cached["signature"] == signature.digest() and Path(cached["path"]).is_file():
            cached_path = Path(cached["path"])
            qa = qa_wav(cached_path)
            if qa.ok:
                paths.append(cached_path)
                pauses.append(unit.pause_ms)
                reused += 1
                continue
        yield unit.text, target, unit.speaker
        qa = qa_wav(target)
        if not qa.ok:
            target.unlink(missing_ok=True)
            raise AudioError(
                f"segment {index} failed QA: {', '.join(qa.problems)}"
            )
        normalize_wav_loudness(target, settings.audio_target_dbfs)
        store.save_segment(run_id, sid, signature.digest(), target)
        paths.append(target)
        pauses.append(unit.pause_ms)
        rendered += 1
    if len(paths) != len(units):
        raise AudioError("a required segment is missing; the episode is incomplete")
    return paths, {
        "rendered": rendered,
        "reused": reused,
        "segment_count": len(units),
        "script_lines": len(segments),
        "pauses_ms": pauses,
        "speech_plan": speech_artifact,
    }


def render_episode(**kwargs) -> tuple[list[Path], dict]:
    """Synchronous driver for CLI callers; shares all cache and QA checks."""
    steps = _render_episode_steps(**kwargs)
    try:
        while True:
            try:
                text, target, speaker = next(steps)
            except StopIteration as done:
                return done.value
            renderer = kwargs["renderer"]
            render_for_speaker = getattr(renderer, "render_for_speaker", None)
            if render_for_speaker is not None:
                render_for_speaker(text, target, speaker)
            else:
                renderer.render(text, target)
    finally:
        steps.close()


async def render_episode_async(**kwargs) -> tuple[list[Path], dict]:
    """Run core subprocesses on the caller's loop, preserving cancellation."""
    steps = _render_episode_steps(**kwargs)
    renderer = kwargs["renderer"]
    arender = getattr(renderer, "arender", None)
    render_for_speaker = getattr(renderer, "render_for_speaker", None)
    try:
        while True:
            try:
                text, target, speaker = next(steps)
            except StopIteration as done:
                return done.value
            if arender is not None:
                await arender(text, target)
            elif render_for_speaker is not None:
                await asyncio.to_thread(render_for_speaker, text, target, speaker)
            else:
                await asyncio.to_thread(renderer.render, text, target)
    finally:
        steps.close()


def assemble_episode(
    *,
    paths: list[Path],
    out_dir: Path,
    base_name: str,
    settings: ContentSettings,
    pauses_ms: list[int] | None = None,
    music_path: Path | None = None,
) -> dict:
    """Join segments, add an optional music bed, run final QA, then transcode."""
    wav_path = concat_wavs(paths, out_dir / f"{base_name}.wav", pauses_ms)
    mix = None
    if music_path is not None:
        mixed_path = out_dir / f"{base_name}.bed.wav"
        mix = mix_music_bed(
            wav_path,
            music_path,
            mixed_path,
            music_db=settings.audio_music_db,
            duck_db=settings.audio_duck_db,
            fade_ms=settings.audio_fade_ms,
        )
        wav_path = mixed_path
    elif settings.audio_fade_ms > 0:
        fade_wav(wav_path, settings.audio_fade_ms)
    qa = qa_wav(wav_path)
    if qa.duration_s < settings.audio_min_seconds:
        raise AudioError(f"final audio is shorter than {settings.audio_min_seconds}s")
    if not qa.ok:
        raise AudioError(f"final audio failed QA: {', '.join(qa.problems)}")
    final = wav_path
    mp3 = None
    if settings.audio_format == "mp3":
        mp3 = transcode_mp3(wav_path, out_dir / f"{base_name}.mp3", settings.audio_target_lufs)
        if mp3:
            final = mp3
    return {
        "path": str(final),
        "wav": str(wav_path),
        "qa": qa.to_dict(),
        "mp3": str(mp3) if mp3 else None,
        "music_mix": mix,
    }


def script_revision(segments: list[ScriptSegment]) -> str:
    payload = "\n".join(f"{seg.speaker}\t{seg.text}" for seg in segments)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]
