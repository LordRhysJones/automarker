"""Analyses one audio file from its actual sound.

The stages are independent functions, so a detector can be replaced without touching the rest.
"""
from __future__ import annotations

import numpy as np
import scipy.ndimage as ndi

from . import features, vocals
from .decode import SR, decode, peaks
from .features import db, frame_rms, ranges
from .model import AnalysisError, TrackAnalysis

HOP_MS = 50
HEAD_FIRST, HEAD_STEP = 45_000, 60_000
TAIL_FIRST, TAIL_STEP = 60_000, 60_000


def analyse(path: str, expected_ms: int = 0, use_gpu: bool = True, gpu_lock=None,
            timeout: float = 240.0) -> tuple[TrackAnalysis, bytes]:
    """Returns (analysis, waveform overview bytes)."""
    audio, notes = decode(path, timeout=timeout)
    return analyse_audio(audio, expected_ms, use_gpu, gpu_lock, notes)


def analyse_audio(audio: np.ndarray, expected_ms: int = 0, use_gpu: bool = True, gpu_lock=None,
                  notes: list[str] | None = None) -> tuple[TrackAnalysis, bytes]:
    decoded_ms = int(len(audio) * 1000 / SR)
    # some tools measure end-based markers from THEIR idea of the length
    a = TrackAnalysis(length_ms=expected_ms or decoded_ms)
    if decoded_ms < 3000:
        raise AnalysisError(f"Only {decoded_ms / 1000:.1f} s of audio - not enough to analyse")
    if expected_ms and abs(decoded_ms - expected_ms) > max(1500, expected_ms * 0.01):
        raise AnalysisError(f"Damaged file or outdated library data: {decoded_ms / 1000:.1f} s could be decoded, "
                            f"the playout software expects {expected_ms / 1000:.1f} s")
    if notes:
        a.warnings.append(f"The decoder reported {len(notes)} problem(s), first: {notes[0][:140]}")

    a.lufs, a.dynamic_range = (round(v, 1) for v in features.loudness(audio, SR))
    c = features.content(audio, SR)
    if c["silent"]:
        raise AnalysisError("The file contains only silence")
    a.body_db = round(c["body"], 1)
    a.content_start, a.content_end = c["start"], min(c["end"], a.length_ms)
    a.strong_start, a.abrupt_start = c["strong"], c["abrupt"]
    a.decay_start, a.decay_12, a.quiet_from = (min(c[k], a.content_end) for k in ("d3", "d12", "d25"))
    a.level = c["curve"]

    import soxr
    y = soxr.resample(audio.mean(axis=1), SR, 22050, quality="HQ").astype(np.float32)
    r = features.rhythm(y, 22050)
    a.bpm, a.beat_strength = r["bpm"], r["strength"]
    a.beats, a.downbeats, a.phrases, a.sections = r["beats"], r["downbeats"], r["phrases"], r["sections"]

    _find_vocals(audio, a, use_gpu, gpu_lock)
    a.ending = _ending(a)
    return a, peaks(audio).tobytes()


def _ending(a: TrackAnalysis) -> str:
    """fade = music keeps playing while the level sinks; ring = last note dies away; cold = stops."""
    if a.content_end - a.decay_12 < 700 and a.content_end - a.decay_start < 1500:
        return "cold"
    span = a.content_end - a.decay_start
    drums_after = sum(max(0, e - max(s, a.decay_start + 800)) for s, e in a.drums)
    sung_after = sum(max(0, e - max(s, a.decay_start + 800)) for s, e in a.vocals)
    # a real fade takes its time to lose the first 12 dB; an echo tail drops at once
    # and keeps sinking after that; a quiet last verse that simply stops does not
    slow = a.decay_12 - a.decay_start >= 1200 and a.quiet_from - a.decay_12 >= 1000
    if span >= 3000 and slow and (drums_after > span * 0.3 or sung_after > span * 0.3):
        return "fade"
    # a fade is slow: the first 6 dB take a good share of the whole decay
    return "fade" if span >= 5000 and slow and (a.decay_12 - a.decay_start) > 0.45 * span else "ring"


# -- vocals -----------------------------------------------------------------
def _find_vocals(audio: np.ndarray, a: TrackAnalysis, use_gpu: bool, gpu_lock) -> None:
    try:
        vocals.load(use_gpu)
    except vocals.SeparationUnavailable as e:
        a.warnings.append(str(e))
        _spectral_vocals(audio, a)
        return
    a.vocal_method = "separation"
    total = int(len(audio) * 1000 / SR)
    n = total // HOP_MS
    hop = SR * HOP_MS // 1000
    mix = db(frame_rms(audio, hop))[:n]
    stem = {k: np.full(n, -100.0) for k in ("vocals", "drums")}
    done = np.zeros(n, bool)

    def run(s: int, e: int) -> None:
        s, e = max(0, s), min(total, e)
        if e - s < 500:
            return
        # a little context avoids edge artefacts
        cs, ce = max(0, s - 1000) // HOP_MS * HOP_MS, min(total, e + 1000)
        parts = vocals.separate(audio, cs, ce, gpu_lock)
        i0 = cs // HOP_MS
        lo, hi = s // HOP_MS, min(n, e // HOP_MS)
        for k in stem:
            lv = db(frame_rms(parts[k], hop))[lo - i0:hi - i0]
            stem[k][lo:lo + len(lv)] = lv
        done[lo:hi] = True
        a.separated.append([s, e])

    head, tail = min(a.content_start + HEAD_FIRST, total), max(0, a.content_end - TAIL_FIRST)
    if tail - head < 15_000:
        run(0, total)
        head, tail = total, 0
    else:
        run(0, head)
        run(tail, total)
    # keep looking inwards until the first and the last vocal are known, or everything was searched
    while head < tail and not _vocal_ranges(stem["vocals"], mix, done, 0, head, a)[0]:
        nxt = min(head + HEAD_STEP, tail)
        run(head, nxt)
        head = nxt
    while tail > head and not _vocal_ranges(stem["vocals"], mix, done, tail, total, a)[0]:
        nxt = max(tail - TAIL_STEP, head)
        run(nxt, tail)
        tail = nxt
    a.separated.sort()

    a.vocals, a.strong_vocals = _vocal_ranges(stem["vocals"], mix, done, 0, total, a)
    a.instrumental = not a.vocals
    drum = ndi.maximum_filter1d(stem["drums"], 12)
    a.drums = ranges(done & (drum > np.maximum(a.body_db - 22, mix - 20)), HOP_MS, 0, 600, 800)


def _vocal_ranges(voc: np.ndarray, mix: np.ndarray, done: np.ndarray, s: int, e: int,
                  a: TrackAnalysis) -> tuple[list, list]:
    """(all vocal ranges, those at a level a listener would mind losing)."""
    lo, hi = s // HOP_MS, max(s // HOP_MS + 1, e // HOP_MS)
    use = done.copy()
    use[:lo] = False
    use[hi:] = False
    if not use.any():
        return [], []
    v = 10 * np.log10(np.maximum(ndi.uniform_filter1d(10 ** (voc / 10), 3), 0) + 1e-10)
    known = v[done]
    ref = float(np.percentile(known, 92))                   # level of clear singing
    # separation leaves a residue of other instruments about 20 dB below the mix
    limit = max(a.body_db - 17, -48.0)
    a.vocal_contrast = round(ref - limit, 1)
    if ref < limit:
        return [], []
    on = use & (v > max(ref - 19, a.body_db - 27, -52)) & (v > mix - 13)
    allr = ranges(on, HOP_MS, 0, 300, 450)
    # loud singing, or soft singing that carries the music at that moment
    strong = ranges(on & ((v > ref - 11) | (v > mix - 5)), HOP_MS, 0, 250, 450)
    # a lone blip is not "the vocals"
    if sum(x[1] - x[0] for x in allr) < 900:
        return [], []
    return allr, strong or allr


def _spectral_vocals(audio: np.ndarray, a: TrackAnalysis) -> None:
    """Fallback without the separation model: centre-panned mid-band energy that moves like a
    voice.  Much less reliable; the recommendation engine lowers its confidence accordingly."""
    import scipy.signal as sig
    a.vocal_method = "spectral"
    sos = sig.butter(4, [250, 3500], "bandpass", fs=SR, output="sos")
    hop = SR * HOP_MS // 1000
    mid = sig.sosfilt(sos, audio.mean(axis=1))
    side = sig.sosfilt(sos, (audio[:, 0] - audio[:, 1]) / 2)
    m, s = db(frame_rms(mid, hop)), db(frame_rms(side, hop))
    full = db(frame_rms(audio, hop))
    movement = ndi.generic_filter(m, np.std, 20)
    score = ndi.uniform_filter1d((m - full) + np.clip(m - s, 0, 12) * 0.4 + movement * 0.6, 12)
    gate = m > a.body_db - 20
    thr = np.percentile(score[gate], 45) if gate.any() else 0
    a.vocals = ranges(gate & (score > thr), HOP_MS, 0, 800, 900)
    a.strong_vocals = a.vocals
    a.instrumental = not a.vocals
    a.separated = [[0, int(len(audio) * 1000 / SR)]]
