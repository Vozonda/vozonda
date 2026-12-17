import array
import math
import wave

from vozonda_api.podcast_content.audio import (
    build_render_units,
    concat_wavs,
    normalize_wav_loudness,
    qa_wav,
    render_signature,
)
from vozonda_api.podcast_content.config import load_settings
from vozonda_api.podcast_content.models import ScriptSegment
from vozonda_api.podcast_content.prompts import snapshot
from vozonda_api.podcast_content.textnorm import fa_number, normalize_for_tts


def _tone(path, seconds=0.3, amplitude=3000, rate=16000):
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        frames = int(rate * seconds)
        data = array.array(
            "h", (int(amplitude * math.sin(2 * math.pi * 220 * i / rate)) for i in range(frames))
        )
        handle.writeframes(data.tobytes())
    return path


def _speaker_at(path, seconds):
    with wave.open(str(path), "rb") as handle:
        samples = array.array("h")
        samples.frombytes(handle.readframes(handle.getnframes()))
        rate = handle.getframerate()
    start = int(seconds * rate)
    return abs(samples[start])


def test_consecutive_lines_of_one_speaker_become_one_utterance():
    segments = [
        ScriptSegment(speaker="solo", text="خط اول", pause_ms=120),
        ScriptSegment(speaker="solo", text="خط دوم", pause_ms=120),
        ScriptSegment(speaker="solo", text="خط سوم", pause_ms=0),
    ]
    units = build_render_units(segments, language="fa", pause_ms=350)
    assert len(units) == 1
    assert units[0].text == "خط اول. خط دوم. خط سوم."
    assert units[0].source_indexes == [0, 1, 2]
    assert units[0].pause_ms == 350


def test_speaker_change_keeps_separate_utterances():
    segments = [
        ScriptSegment(speaker="a", text="یک"),
        ScriptSegment(speaker="b", text="دو"),
        ScriptSegment(speaker="a", text="سه"),
    ]
    units = build_render_units(segments, language="fa", pause_ms=300)
    assert [unit.speaker for unit in units] == ["a", "b", "a"]


def test_numbers_are_spelled_and_a_final_stop_is_added():
    assert fa_number(0) == "صفر"
    assert fa_number(18) == "هجده"
    assert fa_number(1403) == "هزار و چهارصد و سه"
    assert fa_number(12000) == "دوازده هزار"
    assert normalize_for_tts("رشد ۱۸ درصد در سال ۱۴۰۳", "fa") == "رشد هجده درصد در سال هزار و چهارصد و سه."
    assert normalize_for_tts("۱۲٪ رشد", "fa") == "دوازده درصد رشد."


def test_corrupt_wav_fails_qa_instead_of_raising(tmp_path):
    broken = tmp_path / "broken.wav"
    broken.write_bytes(b"this is not a wave file")
    report = qa_wav(broken)
    assert not report.ok
    assert any("unreadable WAV" in problem for problem in report.problems)


def test_render_signature_records_the_mode_prompt():
    settings = load_settings()
    segment = ScriptSegment(speaker="solo", text="یک جمله.", episode_id="EP-1")
    book = render_signature(
        segment, settings, provider="piper", model="piper", revision="r1", mode="book"
    )
    full = render_signature(
        segment, settings, provider="piper", model="piper", revision="r1", mode="full"
    )
    assert book.prompt_id == snapshot("book").key()
    assert full.prompt_id == snapshot("full").key()
    assert book.prompt_id != full.prompt_id


def test_pause_is_written_between_segments(tmp_path):
    first = _tone(tmp_path / "a.wav", 0.2)
    second = _tone(tmp_path / "b.wav", 0.2)
    joined = concat_wavs([first, second], tmp_path / "joined.wav", [500, 0])
    assert qa_wav(joined).duration_s > 0.89
    # 500 ms of digital silence must sit between the two tones.
    assert _speaker_at(joined, 0.4) == 0


def test_loudness_normalization_levels_two_renders(tmp_path):
    quiet = _tone(tmp_path / "quiet.wav", 0.2, amplitude=800)
    loud = _tone(tmp_path / "loud.wav", 0.2, amplitude=12000)
    before = qa_wav(loud).mean_volume_db - qa_wav(quiet).mean_volume_db
    normalize_wav_loudness(quiet, -20.0)
    normalize_wav_loudness(loud, -20.0)
    after = abs(qa_wav(loud).mean_volume_db - qa_wav(quiet).mean_volume_db)
    assert before > 15
    assert after < 1.0
    assert qa_wav(loud).ok
