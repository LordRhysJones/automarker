"""Decoding, signal measurements and recommendations.  Uses generated audio with known answers."""
import subprocess

import numpy as np
import pytest
import soundfile as sf

from automarker import recommend as rec
from automarker import transition
from automarker.analysis import engine, vocals
from automarker.analysis.decode import decode
from automarker.analysis.model import AnalysisError
from automarker.config import find_tool
from automarker.markers import validate
from tests.helpers import analysis, tone

SR = 44100


def silence(s):
    return np.zeros((int(s * SR), 2), np.float32)


@pytest.fixture
def no_model(monkeypatch):
    """Measurements that do not need the neural network."""
    def unavailable(_gpu=True):
        raise vocals.SeparationUnavailable("not loaded in this test")
    monkeypatch.setattr(vocals, "load", unavailable)


# -- files ---------------------------------------------------------------------------
def test_damaged_files(tmp_path):
    cases = {"empty.mp3": b"", "text.mp3": b"this is not audio " * 500, "zero.flac": b"\0" * 50_000}
    for name, data in cases.items():
        p = tmp_path / name
        p.write_bytes(data)
        with pytest.raises(AnalysisError):
            decode(str(p))
    with pytest.raises(AnalysisError, match="missing"):
        decode(str(tmp_path / "nope.mp3"))


def test_truncated_file_is_detected(tmp_path, no_model):
    wav, mp3 = tmp_path / "a.wav", tmp_path / "Ünï.mp3"
    sf.write(wav, tone(30), SR)
    subprocess.run([find_tool("ffmpeg"), "-v", "error", "-i", str(wav), str(mp3)], check=True)
    audio, _ = decode(str(mp3))
    assert abs(len(audio) / SR - 30) < 0.1
    data = mp3.read_bytes()
    mp3.write_bytes(data[:len(data) // 2])
    with pytest.raises(AnalysisError, match="Damaged"):
        engine.analyse(str(mp3), 30_000)


def test_original_file_is_untouched(tmp_path, no_model):
    p = tmp_path / "a.wav"
    sf.write(p, tone(10), SR)
    before, stat = p.read_bytes(), p.stat().st_mtime_ns
    engine.analyse(str(p))
    assert p.read_bytes() == before and p.stat().st_mtime_ns == stat


# -- measurements -----------------------------------------------------------------------
def test_silence_at_both_ends(no_model):
    a, _ = engine.analyse_audio(np.concatenate([silence(1.5), tone(20), silence(2.5)]))
    assert abs(a.content_start - 1500) <= 60 and abs(a.content_end - 21_500) <= 120
    assert a.ending == "cold"


def test_silent_and_short(no_model):
    with pytest.raises(AnalysisError, match="silence"):
        engine.analyse_audio(silence(10))
    with pytest.raises(AnalysisError, match="not enough"):
        engine.analyse_audio(tone(1))


def clicks(seconds, bpm):
    out = tone(seconds, 110, 0.05)
    hit = np.random.default_rng(1).normal(0, 0.5, int(.05 * SR)) * np.exp(-np.linspace(0, 8, int(.05 * SR)))
    step = 60 / bpm
    for i in range(int(seconds / step)):
        s = int(i * step * SR)
        out[s:s + len(hit)] += hit[:len(out) - s, None]
    return out


def test_fade_and_tempo(no_model):
    x = clicks(60, 120)
    n = 10 * SR
    x[-n:] *= (10 ** (-np.linspace(0, 50, n) / 20))[:, None]
    a, peaks = engine.analyse_audio(x.astype(np.float32))
    assert abs(a.bpm - 120) < 2 and len(peaks) == 4000
    assert a.decay_12 > 51_000 and a.decay_start > 49_500
    beats = np.diff(a.beats)
    assert abs(np.median(beats) - 500) < 15


def test_loudness_reference(no_model):
    """-20 dBFS 997 Hz stereo sine reads about -20 LUFS (EBU reference: -23 gives -23)."""
    a, _ = engine.analyse_audio(tone(20, 997, 0.1))
    assert abs(a.lufs + 20) < 0.6


# -- recommendations ---------------------------------------------------------------------
def test_ordinary_song():
    a = analysis()
    r = rec.recommend(a, "Pop")
    assert r["intro"].position == 10_000 and r["end"].position == 198_000 and r["outro"].position == 180_000
    assert 180_000 <= r["mix"].position < 198_000
    assert not r["fadein"].needed and not r["fadeout"].needed
    assert validate({k: x.position for k, x in r.items()}, a.length_ms) == []
    assert all(x.reason and 0 < x.confidence < 1 for x in r.values())


def test_vocals_to_the_end_are_not_covered():
    a = analysis()
    a.vocals[-1][1] = a.strong_vocals[-1][1] = 197_600
    r = rec.recommend(a, "Pop")
    assert r["mix"].position >= 197_500 and not r["outro"].needed


def test_cold_loud_ending():
    a = analysis()
    a.ending, a.decay_start, a.decay_12, a.quiet_from = "cold", 197_800, 197_900, 198_000
    a.level = [-10] * 1979 + [-60] * 21
    a.drums = [[500, 198_000]]
    r = rec.recommend(a, "House")
    assert r["fadeout"].needed == (198_000 - r["mix"].position > 2000)
    assert r["mix"].position in a.beats


def test_long_quiet_tail_is_not_dead_air():
    """17 s of music 20 dB down after the last loud note: mix at the drop, fade the tail, end earlier."""
    a = analysis()
    a.decay_start, a.decay_12, a.quiet_from = 180_500, 181_000, 194_000
    a.level = [-10] * 1805 + [-30] * 135 + [-45] * 60
    a.drums = [[500, 180_000]]
    r = rec.recommend(a, "R&B")
    assert 180_000 <= r["mix"].position <= 183_000
    assert r["end"].position < 190_000 and r["fadeout"].position == r["mix"].position
    assert r["mix"].confidence > 0.7


def test_instrumental_has_no_intro_marker():
    a = analysis()
    a.vocals, a.strong_vocals, a.instrumental = [], [], True
    r = rec.recommend(a, "")
    assert not r["intro"].needed and r["mix"].needed


def test_genres_differ():
    a = analysis()
    a.ending, a.decay_start, a.decay_12, a.quiet_from = "cold", 197_800, 197_900, 198_000
    a.level = [-10] * 1979 + [-60] * 21
    a.drums = [[500, 198_000]]
    dance = rec.recommend(a, "Trance")["mix"].position
    assert rec.choose_profile("Comedy", a).name == "Pop"
    a.drums, a.beat_strength = [], 0.1
    speech = rec.recommend(a, "Podcast")["mix"].position
    assert 198_000 - dance > 3000 > 1100 > 198_000 - speech


def test_weak_vocal_detection_lowers_confidence():
    a = analysis()
    good = rec.recommend(a, "Pop")["intro"].confidence
    a.vocal_method = "spectral"
    assert rec.recommend(a, "Pop")["intro"].confidence < 0.5 < good


def test_random_analyses_never_give_invalid_markers():
    rng = np.random.default_rng(3)
    for _ in range(300):
        a = analysis()
        n = a.length_ms = int(rng.integers(20_000, 400_000))
        a.content_start = int(rng.integers(0, n // 4))
        a.content_end = int(rng.integers(n // 2, n + 1))
        marks = np.sort(rng.integers(a.content_start, a.content_end, 3))
        a.decay_start, a.decay_12, a.quiet_from = map(int, marks)
        v = np.sort(rng.integers(0, n, 2 * int(rng.integers(0, 4)))).reshape(-1, 2).tolist()
        a.vocals, a.strong_vocals = v, v[-1:]
        a.beats = sorted(rng.integers(0, n, 200).tolist())
        a.downbeats, a.phrases, a.sections = a.beats[::4], a.beats[::32], a.beats[::50]
        a.ending = str(rng.choice(["fade", "ring", "cold"]))
        a.abrupt_start = bool(rng.integers(0, 2))
        r = rec.recommend(a, str(rng.choice(["Pop", "House", "Classical", "", "Spoken word"])),
                          trim_long_outros=bool(rng.integers(0, 2)))
        assert validate({k: x.position for k, x in r.items()}, n) == []


# -- transitions --------------------------------------------------------------------------
def test_transition_timing_and_render():
    a, b = tone(20, 220, .2), tone(20, 440, .2)
    out = {"start": 0, "mix": 15_000, "end": 18_000, "fadeout": 15_000}
    nxt = {"start": 1000, "mixstart": 1500}
    t = transition.plan(out, 20_000, nxt, 20_000)
    assert (t.next_at, t.overlap) == (14_500, 3500)
    mix, origin = transition.render(t, a, out, b, nxt, 5000, 5000)
    assert origin == 10_000
    level = lambda ms: float(np.abs(mix[int((ms - origin) * 44.1):][:2000]).max())  # noqa: E731
    assert level(12_000) == pytest.approx(.2, abs=.02) and level(15_200) > .3 and level(19_000) == pytest.approx(.2, abs=.02)
