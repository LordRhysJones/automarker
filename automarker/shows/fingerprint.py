"""Finds a known recording inside a long one by the pattern of its loudest frequencies.

Peaks of the spectrum are joined into pairs; each pair (two frequencies and the time between them) is a number that
survives compression, jingles and speech on top.  If a song is there, thousands of pairs agree on one time offset;
if not, a handful do by chance.  Everything runs on this computer.
"""
from __future__ import annotations

import subprocess
from dataclasses import dataclass
from typing import Callable, Optional

import numpy as np

from ..analysis.decode import NO_WINDOW
from ..analysis.model import AnalysisError
from ..config import find_tool

SR, N, HOP = 11025, 2048, 512
FPS = SR / HOP
LOW, HIGH = 15, 750         # 80 Hz to 4 kHz
FAN, REACH = 8, 64          # pairs per peak, frames between the two peaks
MIN_SCORE = 40              # by chance up to about 20 agree
SURE = 3000             # no need to try other speeds
CHUNK = HOP * 2048          # about 95 s


@dataclass
class Prints:
    hashes: np.ndarray      # sorted
    frames: np.ndarray
    seconds: float
    texture: np.ndarray     # one row per second: what the sound is like, for finding changes


@dataclass
class Hit:
    score: int
    second: int             # best score at any other place
    start_s: float          # where the song begins to be heard
    end_s: float
    speed: float = 1.0      # DJs play songs a little faster or slower


def _spectrum(x: np.ndarray) -> np.ndarray:
    frames = np.lib.stride_tricks.sliding_window_view(x, N)[::HOP]
    return np.abs(np.fft.rfft(frames * np.hanning(N).astype(np.float32), axis=1)[:, LOW:HIGH]).astype(np.float32).T / N


def _peaks(S: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    from scipy.ndimage import maximum_filter
    L = np.log1p(1000 * S)
    f, t = np.nonzero((L == maximum_filter(L, size=(31, 15))) & (L > L.mean(0, keepdims=True) * 1.5) & (L > .2))
    return t, f


def read(path: str, stop: Callable[[], bool] = lambda: False, texture: bool = False,
         progress: Callable[[float], None] = lambda s: None) -> tuple[np.ndarray, np.ndarray, float, np.ndarray]:
    """Peaks (frame, frequency), length in seconds and texture.  Works through the file in pieces."""
    cmd = [find_tool("ffmpeg"), "-nostdin", "-v", "error", "-i", path, "-map", "0:a:0", "-ac", "1", "-ar", str(SR),
           "-f", "s16le", "-"]
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, creationflags=NO_WINDOW)
    ts, fs, tex = [], [], []
    done, rest = 0, np.zeros(0, np.float32)     # samples before `rest`, samples not finished
    edge = 8        # frames at a border see only half of their neighbours
    try:
        while not stop():
            raw = p.stdout.read(CHUNK * 2)
            x = np.concatenate([rest, np.frombuffer(raw[:len(raw) // 2 * 2], np.int16).astype(np.float32) / 32768])
            last = len(raw) < CHUNK * 2
            if len(x) < N:
                done += len(x)
                break
            S = _spectrum(x)
            t, f = _peaks(S)
            first = edge if done else 0
            use = S.shape[1] - (0 if last else edge)
            keep = (t >= first) & (t < use)
            ts.append(t[keep] + done // HOP)
            fs.append(f[keep])
            if texture:
                tex.append(np.log1p(1000 * S[:, first:use]))
            if last:
                done += len(x)
                break
            start = (use - edge) * HOP
            rest, done = x[start:], done + start
            progress(done / SR)
    finally:
        p.stdout.close()
        p.kill() if p.poll() is None and stop() else None
        p.wait()
    if not ts:
        raise AnalysisError("The audio file could not be read")
    t, f = np.concatenate(ts), np.concatenate(fs)
    o = np.lexsort((f, t))
    return t[o], f[o], done / SR, _texture(tex) if texture else np.zeros((0, 0))


def _texture(parts: list[np.ndarray]) -> np.ndarray:
    """Loudness in 24 bands and 12 notes, one row per second."""
    S = np.concatenate(parts, axis=1)
    freqs = np.arange(LOW, HIGH) * SR / N
    bands = np.stack([b.mean(0) for b in np.array_split(S, 24)])
    note = np.round(12 * np.log2(freqs / 440)).astype(int) % 12
    notes = np.stack([S[(note == n) & (freqs > 150)].mean(0) for n in range(12)])
    X = np.concatenate([bands, notes - notes.mean(0)])
    n = int(X.shape[1] / FPS)
    edges = (np.arange(n + 1) * FPS).astype(int)
    return np.stack([X[:, a:b].mean(1) for a, b in zip(edges, edges[1:])]) if n else np.zeros((0, 36))


def _pairs(t: np.ndarray, f: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    hs, at = [], []
    for k in range(1, FAN + 1):
        d = t[k:] - t[:-k]
        ok = (d > 0) & (d < REACH)
        hs.append((f[:-k][ok].astype(np.int64) << 17) | (f[k:][ok].astype(np.int64) << 7) | d[ok])
        at.append(t[:-k][ok])
    return np.concatenate(hs), np.concatenate(at)


def index(path: str, stop: Callable[[], bool] = lambda: False,
          progress: Callable[[float], None] = lambda s: None) -> Prints:
    t, f, seconds, tex = read(path, stop, True, progress)
    h, at = _pairs(t, f)
    o = np.argsort(h, kind="stable")
    return Prints(h[o], at[o], seconds, tex)


def join(parts: list[Prints]) -> Prints:
    """Several files that belong together, as one recording."""
    shift, hs, fs = 0.0, [], []
    for p in parts:
        hs.append(p.hashes)
        fs.append(p.frames + int(round(shift * FPS)))
        shift += p.seconds
    h, f = np.concatenate(hs), np.concatenate(fs)
    o = np.argsort(h, kind="stable")
    return Prints(h[o], f[o], shift, np.concatenate([p.texture for p in parts]))


def _find(t: np.ndarray, f: np.ndarray, show: Prints) -> Optional[tuple[int, int, int, np.ndarray]]:
    h, at = _pairs(t, f)
    a, b = np.searchsorted(show.hashes, h, "left"), np.searchsorted(show.hashes, h, "right")
    n = np.minimum(b - a, 200)
    total = int(n.sum())
    if not total:
        return None
    place = np.repeat(a, n) + np.arange(total) - np.repeat(np.cumsum(n) - n, n)
    seen = show.frames[place]
    off = seen - np.repeat(at, n)
    low = off.min()
    c = np.bincount(off - low)
    c = c + np.r_[c[1:], 0]         # a song rarely starts exactly on a frame
    best = int(c.argmax())
    score = int(c[best])
    hits = np.sort(seen[(off - low == best) | (off - low == best + 1)])
    c[max(0, best - 40):best + 41] = 0
    return score, int(c.max()), best + int(low), hits


def _at_speed(t: np.ndarray, f: np.ndarray, show: Prints, speed: float, tune: bool):
    """`tune`: the pitch moves with the speed; otherwise it is kept ("key lock")."""
    slow = np.round(t / speed).astype(t.dtype)
    g = np.round((f + LOW) * speed).astype(f.dtype) - LOW if tune else f
    ok = (g >= 0) & (g < HIGH - LOW)
    o = np.lexsort((g[ok], slow[ok]))
    return _find(slow[ok][o], g[ok][o], show)


def find(t: np.ndarray, f: np.ndarray, show: Prints, stop: Callable[[], bool] = lambda: False) -> Optional[Hit]:
    """The song with these peaks in the show, or None."""
    best, speed = _find(t, f, show), 1.0
    if best is None or best[0] < SURE:
        # a song at another speed still gives a weak, short match at normal speed, so the best of all counts
        def attempt(s: float, tune: bool) -> None:
            nonlocal best, speed, mode
            r = _at_speed(t, f, show, s, tune)
            if r and (best is None or r[0] > best[0]):
                best, speed, mode = r, s, tune
        mode = True
        for i in range(1, 17):      # half a percent at a time, up to 8 %
            for s in (1 + i * .005, 1 - i * .005):
                if stop():
                    return None
                attempt(s, True)
                attempt(s, False)
        if best and best[0] >= MIN_SCORE:
            middle = speed
            for d in (-.00375, -.0025, -.00125, .00125, .0025, .00375):
                for tune in ((True, False) if middle == 1 else (mode,)):
                    attempt(middle + d, tune)
    if best is None or best[0] < MIN_SCORE:
        return None
    score, second, off, hits = best
    # where it is really heard: some hits close together, not single ones that are there by chance
    near = np.searchsorted(hits, hits + 3 * FPS, "right") - np.arange(len(hits))
    solid = np.nonzero(near >= 4)[0]
    if not len(solid):
        return None
    first, last = hits[solid[0]] / FPS, hits[min(len(hits) - 1, solid[-1] + near[solid[-1]] - 1)] / FPS
    begin = off / FPS
    # the first seconds are often quiet: then the calculated beginning is right.  Further apart, the DJ began later
    start = begin if 0 <= first - begin < 6 else first
    return Hit(score, second, max(0.0, start), last, speed)
