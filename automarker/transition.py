"""Works out and renders how one track hands over to the next, following the playout tool's rules."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

import numpy as np

from .analysis.decode import SR
from .analysis.model import TrackAnalysis


@dataclass
class Transition:
    """All times in ms.  `next_at` is the outgoing track's time at which the next one starts."""
    out_mix: int
    out_end: int
    next_start: int
    next_mixstart: int
    next_at: int
    kind: str = ""
    notes: list[str] = field(default_factory=list)

    @property
    def overlap(self) -> int:
        return max(0, self.out_end - self.next_at)

    @property
    def gap(self) -> int:
        return max(0, self.next_at - self.out_end)


def plan(out: dict, out_len: int, nxt: dict, nxt_len: int, a_out: Optional[TrackAnalysis] = None,
         a_nxt: Optional[TrackAnalysis] = None, short_out: bool = False, short_next: bool = False,
         tool: str = "RadioBOSS", default_mix_ms: int = 2500) -> Transition:
    notes = []
    end = out.get("end") if out.get("end") is not None else out_len
    mix = out.get("mix")
    if mix is None:
        mix = max(0, end - default_mix_ms)
        notes.append(f"The outgoing track has no Mix marker, so {tool} decides by itself; this preview "
                     f"assumes {default_mix_ms / 1000:.1f} s of overlap")
    mix = min(mix, end)
    start = nxt.get("start") or 0
    ms = nxt.get("mixstart")
    ms = start if ms is None or ms < start else ms
    t = Transition(mix, end, start, ms, mix - (ms - start), notes=notes)
    names = ["Jingle" if s else "Song" for s in (short_out, short_next)]
    style = "gap" if t.gap > 20 else "direct hand-over" if t.overlap < 600 else "crossfade"
    if style == "crossfade" and a_out is not None:
        style = {"fade": "under the natural fade", "ring": "over the ringing end"}.get(a_out.ending, style)
    t.kind = f"{names[0]} → {names[1]}, {style}"

    if a_out is not None and a_nxt is not None:
        last = [(s, e) for s, e in a_out.strong_vocals if e > t.next_at and s < end]
        shift = t.next_at - start
        first = [(s + shift, e + shift) for s, e in a_nxt.vocals if s + shift < end]
        clash = sum(max(0, min(e, e2, end) - max(s, s2)) for s, e in last for s2, e2 in first)
        if clash > 300:
            notes.append(f"Both tracks sing at the same time for {clash / 1000:.1f} s")
        elif last and sum(min(e, end) - max(s, t.next_at) for s, e in last) > 300:
            notes.append("The next track starts while the outgoing one is still singing")
        if t.overlap > 2000 and a_out.beat_strength > 0.4 and a_nxt.beat_strength > 0.4 \
                and a_out.bpm and a_nxt.bpm:
            diff = abs(a_out.bpm - a_nxt.bpm) / a_out.bpm
            notes.append(f"Tempo {a_out.bpm:.0f} → {a_nxt.bpm:.0f} BPM" +
                         (" (close enough to blend)" if diff < 0.04 else ""))
    if t.gap > 20:
        notes.append(f"{t.gap / 1000:.2f} s of silence between the tracks")
    return t


def _gain(n: int, rate_start: int, markers: dict, start: int, end: int) -> np.ndarray:
    """Volume envelope for samples beginning at `rate_start` ms: fades and the Start/End limits."""
    t = rate_start + np.arange(n) * 1000 / SR
    g = ((t >= start) & (t < end)).astype(np.float32)
    fi, fo = markers.get("fadein"), markers.get("fadeout")
    if fi is not None and fi > start:
        g *= np.clip((t - start) / (fi - start), 0, 1).astype(np.float32)
    if fo is not None and fo < end:
        x = np.clip((t - fo) / (end - fo), 0, 1)
        g *= (1 - x * x).astype(np.float32)     # RadioBOSS's default curve, "parabola down"
    return g


def render(t: Transition, a: np.ndarray, out: dict, b: np.ndarray, nxt: dict,
           lead_ms: int = 8000, tail_ms: int = 10000) -> tuple[np.ndarray, int]:
    """Mix both tracks around the hand-over.  Returns (audio, outgoing-track time of sample 0)."""
    begin = max(0, t.out_mix - lead_ms)
    begin = min(begin, max(0, t.next_at))
    finish = max(t.out_end, t.next_at) + tail_ms
    n = int((finish - begin) * SR / 1000)
    buf = np.zeros((n, 2), np.float32)

    i = int(begin * SR / 1000)
    part = a[i:i + n]
    start = out.get("start") or 0
    buf[:len(part)] += part * _gain(len(part), begin, out, start, t.out_end)[:, None]

    at = int((t.next_at - begin) * SR / 1000)
    j = int(t.next_start * SR / 1000)
    part = b[j:j + n - at]
    end = nxt.get("end") if nxt.get("end") is not None else int(len(b) * 1000 / SR)
    buf[at:at + len(part)] += part * _gain(len(part), t.next_start, nxt, t.next_start, end)[:, None]
    return np.clip(buf, -1, 1), begin
