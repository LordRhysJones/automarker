"""Turns a track list and the audio of a show into positions.

In this order: found in the audio, given in the text file, recognised by AudD (only if the user wants that), estimated
between the two neighbours, left out.
Every position says which of these it is.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Callable, Iterable, Optional

import numpy as np

from ..analysis.model import AnalysisError
from . import fingerprint as fp
from .audd import PIECE_S, STEP_S, Heard
from .tracklist import Entry, artists, normal

ROUGH = "rough guess, can be off by a whole song"
FOUND, UNSURE, WRITTEN, ESTIMATED, LEFT_OUT = "found", "weak match", "text file", "estimated", "left out"
AUDD = "found by AudD"
WEAK = 300              # the right recording gives thousands, another version of the same song sometimes about 200
EVEN = .5               # how much songs of similar length count against a clear change of the sound
MIN_SONG_S = 45         # an estimate closer than this to its neighbours would be a wild guess


@dataclass
class Song:
    """A song of the station's own library."""
    path: str
    title: str
    artist: str


@dataclass
class Match:
    entry: Entry
    status: str
    start_s: Optional[float] = None     # in the whole show, all parts one after the other
    end_s: Optional[float] = None
    path: str = ""
    score: int = 0
    note: str = ""


class Library:
    """Looks up songs by the names people write in track lists."""
    def __init__(self, songs: Iterable[Song]):
        self.by_title: dict[str, list[Song]] = {}
        for s in songs:
            if s.title:
                self.by_title.setdefault(normal(s.title), []).append(s)

    def candidates(self, e: Entry, limit: int = 5) -> list[Song]:
        out: list[tuple[float, Song]] = []
        want, who = normal(e.title), artists(e.artist)
        if not want:
            return []
        titles = [want] if want in self.by_title else [
            t for t in self.by_title if abs(len(t) - len(want)) <= 4 and t[:1] == want[:1]
            and SequenceMatcher(None, t, want).ratio() > .85]
        for t in titles:
            for s in self.by_title[t]:
                theirs = artists(s.artist)
                near = bool(who & theirs) or any(SequenceMatcher(None, a, b).ratio() > .85 for a in who for b in theirs)
                if near:
                    # the same version first: "(Extended Mix)" and so on
                    out.append((SequenceMatcher(None, s.title.lower(), e.title.lower()).ratio(), s))
        out.sort(key=lambda p: -p[0])
        seen: set[str] = set()
        return [s for _, s in out if not (s.path in seen or seen.add(s.path))][:limit]


def _locate(e: Entry, lib: Library, show: fp.Prints, stop) -> Match:
    songs = lib.candidates(e)
    if not songs:
        return Match(e, LEFT_OUT, note="Not in your library")
    best: Optional[tuple[fp.Hit, Song]] = None
    problem = ""
    for s in songs:
        if stop():
            break
        try:
            t, f, _, _ = fp.read(s.path, stop)
        except (AnalysisError, OSError):
            problem = "Its file in your library could not be read"
            continue
        hit = fp.find(t, f, show, stop)
        if hit and (best is None or hit.score > best[0].score):
            best = hit, s
            if hit.score >= fp.SURE:
                break
    if best is None:
        return Match(e, LEFT_OUT, note=problem or "In your library, but not heard in the show (another version?)")
    hit, song = best
    note = f"Played at {hit.speed * 100:.1f} % speed" if abs(hit.speed - 1) > .002 else ""
    if hit.score < WEAK:
        note = "Perhaps another version of the song, please listen" + (f". {note}" if note else "")
    return Match(e, UNSURE if hit.score < WEAK else FOUND, hit.start_s, hit.end_s, song.path, hit.score, note)


def changes(texture: np.ndarray, width: int = 20) -> np.ndarray:
    """How different the 20 seconds after each second sound from the 20 seconds before it."""
    n = len(texture)
    out = np.zeros(n)
    if n < width * 2:
        return out
    X = (texture - texture.mean(0)) / (texture.std(0) + 1e-6)
    c = np.cumsum(np.vstack([np.zeros(X.shape[1]), X]), axis=0)
    i = np.arange(width, n - width)
    out[i] = np.linalg.norm((c[i + width] - c[i]) - (c[i] - c[i - width]), axis=1) / width
    return out / (out.max() or 1)


def _spread(lo: float, hi: float, n: int, change: np.ndarray, first_fixed: bool) -> Optional[list[float]]:
    """n song starts between two positions, where the sound changes most and the songs have similar lengths."""
    if n <= 0 or (hi - lo) / n < MIN_SONG_S:
        return None
    step = (hi - lo) / n
    grid = np.arange(int(lo), int(hi))
    gain = change[np.minimum(grid, len(change) - 1)] if len(change) else np.zeros(len(grid))
    cost = [np.where(np.arange(len(grid)) == 0, 0.0, np.inf)] if first_fixed else \
        [((np.arange(len(grid)) / step) ** 2) * EVEN - gain]
    back = []
    gaps = np.arange(MIN_SONG_S, max(MIN_SONG_S + 1, int(step * 2)))
    price = EVEN * ((gaps - step) / step) ** 2
    for _ in range(1, n):
        prev, new, src = cost[-1], np.full(len(grid), np.inf), np.zeros(len(grid), int)
        for g, p in zip(gaps, price):
            if g >= len(grid):
                break
            c = prev[:-g] + p
            better = c < new[g:]
            new[g:][better] = c[better]
            src[g:][better] = np.nonzero(better)[0]
        cost.append(new - gain)
        back.append(src)
    left = (len(grid) - np.arange(len(grid))) / step
    end = cost[-1] + EVEN * (left - 1) ** 2
    end[left * step < MIN_SONG_S * .7] = np.inf
    i = int(end.argmin())
    if not np.isfinite(end[i]):
        return [lo + k * step for k in range(n)]
    places = [i]
    for src in reversed(back):
        places.append(int(src[places[-1]]))
    return [float(grid[p]) for p in reversed(places)]


def _in_order(ms: list[Match]) -> set[int]:
    """Indexes of found songs that follow the order of the list; the rest are not used as fixed points."""
    idx = [i for i, m in enumerate(ms) if m.start_s is not None]
    best: list[list[int]] = []
    for i in idx:
        before = [b for b in best if ms[b[-1]].start_s < ms[i].start_s]
        best.append(max(before, key=len, default=[]) + [i])
    return set(max(best, key=len, default=[]))


def estimate(ms: list[Match], show: fp.Prints, starts: Iterable[float] = (0.0,)) -> None:
    fixed = _in_order(ms)
    change = changes(show.texture)
    edges = [*starts, show.seconds]
    parted = len({m.entry.part for m in ms if m.entry.part}) > 1

    def limits(m: Match) -> tuple[float, float]:
        p = m.entry.part
        return (edges[p - 1], edges[p]) if parted and 0 < p < len(edges) else (0.0, show.seconds)
    i = 0
    while i < len(ms):
        if ms[i].start_s is not None:
            i += 1
            continue
        j = i
        while j < len(ms) and ms[j].start_s is None and limits(ms[j]) == limits(ms[i]):
            j += 1
        before = max((k for k in fixed if k < i), default=None)
        after = min((k for k in fixed if k >= j), default=None)
        a, b = (ms[before] if before is not None else None), (ms[after] if after is not None else None)
        # a song heard out of order between them makes the gap unclear, which the distances below then show
        hi = b.start_s if b else show.seconds
        lo = 0.0 if a is None else a.end_s if a.status in (FOUND, UNSURE, AUDD) and a.end_s else min(a.start_s + 180, hi)
        first, last = limits(ms[i])
        fixed_start = a is not None and lo >= first
        places = _spread(max(lo, first), min(hi, last), j - i, change, fixed_start)
        for k in range(i, j):
            if places:
                ms[k].status, ms[k].start_s = ESTIMATED, places[k - i]
                ms[k].note = (ms[k].note + "; " if ms[k].note else "") + (
                    "estimated between its neighbours" if j - i <= 2 and (a or b) else ROUGH)
            else:
                ms[k].note = (ms[k].note + "; " if ms[k].note else "") + "no room between its neighbours"
        i = j


def unknown(ms: list[Match], starts: list[float], seconds: float) -> list[tuple[float, float]]:
    """The stretches of the show where songs without a position must be."""
    edges = [*starts, seconds]
    parted = len({m.entry.part for m in ms if m.entry.part}) > 1
    fixed = _in_order(ms)
    out: list[tuple[float, float]] = []
    for i, m in enumerate(ms):
        if m.start_s is not None and m.status != UNSURE:
            continue
        sure = [k for k in fixed if ms[k].status != UNSURE]
        before = max((k for k in sure if k < i), default=None)
        after = min((k for k in sure if k > i), default=None)
        lo = 0.0 if before is None else (ms[before].end_s or ms[before].start_s) - 10
        hi = seconds if after is None else ms[after].start_s + 10
        if parted and 0 < m.entry.part < len(edges):
            lo, hi = max(lo, edges[m.entry.part - 1]), min(hi, edges[m.entry.part])
        lo = max(0.0, lo)
        if hi - lo < STEP_S:
            continue
        if out and lo <= out[-1][1]:
            out[-1] = min(lo, out[-1][0]), max(hi, out[-1][1])
        else:
            out.append((lo, hi))
    return out


def _pieces(run: list[Heard]) -> int:
    n, last = 0, -PIECE_S
    for h in run:
        if h.start_s >= last + PIECE_S:
            n, last = n + 1, h.start_s
    return n


def place(ms: list[Match], heard: list[Heard]) -> None:
    """Give the songs AudD recognised their positions."""
    names = Library(Song(str(i), h.title, h.artist) for i, h in enumerate(heard))
    for m in ms:
        if m.start_s is not None and m.status != UNSURE:
            continue
        mine = sorted((heard[int(s.path)] for s in names.candidates(m.entry, 10 ** 6)), key=lambda h: h.start_s)
        runs: list[list[Heard]] = []
        for h in mine:
            if runs and h.start_s - runs[-1][-1].end_s < 90:
                runs[-1].append(h)
            else:
                runs.append([h])
        if not runs:
            if m.status != UNSURE:
                m.note += "; not recognised by AudD" if m.note else "Not recognised by AudD"
            continue
        # AudD may name several releases of the song for one piece: that is still one piece
        n, run = max(((_pieces(r), r) for r in runs), key=lambda p: p[0])
        first = run[0].start_s
        # the piece before was not listened to, so the song may have begun up to there; its own clock tells where,
        # if two pieces agree: in music made of loops AudD may find each piece in another place of the song
        earlier = [h.end_s for h in heard if h.end_s <= first and h not in mine]
        floor = max([first - STEP_S - PIECE_S, *earlier[-1:]])
        begin = run[0].begin_s
        sure = floor <= begin <= first and any(abs(h.begin_s - begin) < 4 and h.start_s > first + PIECE_S for h in run)
        m.start_s = begin if sure else (floor + first) / 2
        m.start_s, m.end_s = max(0.0, m.start_s), run[-1].end_s
        m.status, m.score = (AUDD, n) if n > 1 else (UNSURE, 1)
        m.note = "" if n > 1 else "AudD heard it only once, please listen"


def match(entries: list[Entry], show: fp.Prints, library: Library, starts: list[float],
          stop: Callable[[], bool] = lambda: False, progress: Callable[[int, int], None] = lambda a, b: None,
          workers: int = 3, ask: Optional[Callable[[float, float], list[Heard]]] = None) -> list[Match]:
    """`starts` are the beginnings of the single files in the whole show.  `ask` recognises songs in a stretch of it."""
    done = [0]

    def one(e: Entry) -> Match:
        m = _locate(e, library, show, stop)
        done[0] += 1
        progress(done[0], len(entries))
        return m
    with ThreadPoolExecutor(workers, "match") as pool:
        ms = list(pool.map(one, entries))
    parted = len({e.part for e in entries if e.part}) > 1
    for m in ms:
        t = m.entry.time_s
        if m.status != FOUND and t is not None:
            # times start again in every part, if the list is divided into parts
            base = starts[m.entry.part - 1] if parted and 0 < m.entry.part <= len(starts) else 0.0
            if base + t < show.seconds:
                m.status, m.start_s = WRITTEN, base + t
                m.note = (m.note + "; " if m.note else "") + "time from the text file"
    if ask and not stop():
        place(ms, [h for lo, hi in unknown(ms, starts, show.seconds) for h in ask(lo, hi)])
    estimate(ms, show, starts)
    return ms
