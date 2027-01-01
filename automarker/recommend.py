"""Turns an analysis into marker recommendations with a confidence and a reason for each."""
from __future__ import annotations

import json
from bisect import bisect_left
from dataclasses import asdict, dataclass
from typing import Optional

from .analysis.model import TrackAnalysis
from .markers import AUTO_KEYS, fmt, validate

RECOMMEND_VERSION = 1


@dataclass
class Recommendation:
    key: str
    position: Optional[int]     # absolute ms; None = this track does not need the marker
    confidence: float
    reason: str

    @property
    def needed(self) -> bool:
        return self.position is not None


@dataclass(frozen=True)
class Profile:
    name: str
    target: float       # seconds of audible overlap that suit the style
    longest: float
    beat: float         # how much beat alignment matters


PROFILES = {p.name: p for p in (
    Profile("Dance / Electronic", 6.0, 10.0, 1.0),
    Profile("Drum and bass", 5.5, 9.0, 1.0),
    Profile("Hip-hop / R&B", 3.0, 6.0, 0.6),
    Profile("Pop", 3.5, 7.0, 0.6),
    Profile("Rock / Indie", 3.0, 6.0, 0.4),
    Profile("Acoustic / Ballad", 2.5, 5.0, 0.1),
    Profile("Classical / Instrumental", 1.5, 3.0, 0.0),
    Profile("Spoken word", 0.4, 1.0, 0.0),
)}

# order matters: the first match in the genre tag wins
_GENRES = (
    ("Spoken word", ("spoken", "speech", "podcast", "audiobook", "comedy")),
    ("Drum and bass", ("drum and bass", "drum & bass", "drum'n'bass", "drum n bass", "dnb", "jungle")),
    ("Classical / Instrumental", ("classical", "orchestral", "opera", "ambient", "new age")),
    ("Dance / Electronic", ("dance", "house", "trance", "techno", "electro", "edm", "garage", "dubstep",
                            "disco", "hardstyle", "rave")),
    ("Hip-hop / R&B", ("hip-hop", "hip hop", "rap", "r&b", "rnb", "soul", "grime", "trap", "afrobeat")),
    ("Acoustic / Ballad", ("acoustic", "ballad", "singer/songwriter", "folk", "country")),
    ("Rock / Indie", ("rock", "indie", "metal", "punk", "alternative", "grunge")),
    ("Pop", ("pop",)),
)


def choose_profile(genre: str, a: TrackAnalysis) -> Profile:
    """Genre tag first, corrected by what the audio shows."""
    g = genre.lower()
    name = next((n for n, words in _GENRES if any(w in g for w in words)), "")
    drums = sum(e - s for s, e in a.drums)
    heard = sum(e - s for s, e in a.separated) or 1
    rhythmic = drums / heard > 0.35 if a.vocal_method == "separation" else a.beat_strength > 0.4
    if name == "Spoken word":
        if not (rhythmic and a.beat_strength > 0.3):
            return PROFILES[name]
        name = "Pop"        # a comedy song is still a song
    if not name:
        if rhythmic and a.beat_strength > 0.6 and 118 <= a.bpm <= 135 and a.dynamic_range < 7:
            name = "Dance / Electronic"
        elif rhythmic:
            name = "Pop"
        else:
            name = "Classical / Instrumental" if a.instrumental else "Acoustic / Ballad"
    elif not rhythmic and name in ("Pop", "Rock / Indie", "Hip-hop / R&B", "Dance / Electronic"):
        name = "Acoustic / Ballad"      # a tagged pop song without drums behaves like a ballad
    return PROFILES[name]


def _clamp(x: float, lo: float = 0.05, hi: float = 0.99) -> float:
    return round(max(lo, min(hi, x)), 2)


def _nearest(grid: list[int], t: float) -> Optional[int]:
    if not grid:
        return None
    i = bisect_left(grid, t)
    return min(grid[max(0, i - 1):i + 1], key=lambda g: abs(g - t))


def _vocal_trust(a: TrackAnalysis) -> float:
    if a.vocal_method == "spectral":
        return 0.45
    margin = abs(a.vocal_contrast)      # how clear-cut "vocals or no vocals" was
    return 0.95 if margin >= 6 else 0.88 if margin >= 3 else 0.7


def recommend(a: TrackAnalysis, genre: str = "", max_overlap_s: float = 10.0,
              trim_long_outros: bool = False) -> dict[str, Recommendation]:
    p = choose_profile(genre, a)
    out: dict[str, Recommendation] = {}

    def add(key: str, pos: Optional[float], conf: float, why: str) -> None:
        out[key] = Recommendation(key, None if pos is None else int(round(pos)), _clamp(conf), why)

    trust = _vocal_trust(a)
    damaged = 0.1 if a.warnings and a.warnings[0].startswith("The decoder") else 0.0

    # -- Start ------------------------------------------------------------
    start = a.content_start
    silence = start / 1000
    add("start", start, 0.95 - damaged,
        "The music begins straight away" if start < 60 else
        f"Skips {silence:.2f}s of silence before the first sound")

    # -- Intro: where the vocals come in -----------------------------------
    vocal = a.first_vocal
    if vocal is None:
        add("intro", None, trust, "Instrumental: there is no vocal to talk up to")
    else:
        pos = max(start, vocal)
        lead = (pos - start) / 1000
        first_len = a.vocals[0][1] - a.vocals[0][0]
        gap = a.vocals[1][0] - a.vocals[0][1] if len(a.vocals) > 1 else 0
        conf, extra = trust, ""
        if first_len < 1200 and gap > 4000:
            conf -= 0.15
            extra = "; it is a short ad-lib, the next line follows " + fmt(a.vocals[1][0])
        add("intro", pos, conf - damaged,
            (f"Vocals start almost immediately ({lead:.1f}s)" if lead < 1.0 else
             f"{lead:.1f}s of instrumental intro before the first vocal") + extra)

    # -- Mix Start ------------------------------------------------------------
    # Everything before Mix Start plays underneath the previous track's last seconds, possibly
    # under its final vocals.  So only an opening that is barely audible may be tucked away;
    # a soft but recognisable intro is always left in the clear.
    audible = start
    for t in range(start // 100 * 100, min(start + 3000, a.content_end), 100):
        if a.level_at(t) >= a.body_db - 20:
            audible = max(start, t)
            break
    else:
        audible = start + 3000
    if vocal is not None:
        audible = max(start, min(audible, vocal - 150))
    if audible - start < 300:
        soft = a.strong_start - start
        add("mixstart", start, 0.92, "Starts exactly on the previous track's mix point" +
            ("" if soft < 1500 else f"; the soft {soft / 1000:.1f}s opening stays in the clear"))
    else:
        add("mixstart", audible, 0.82, f"The first {(audible - start) / 1000:.1f}s are barely audible, so they "
                                       "are tucked under the end of the previous track")
    # -- Fade In ------------------------------------------------------------
    if a.abrupt_start and start < 20:
        add("fadein", min(start + 250, a.length_ms), 0.7,
            "The recording begins mid-sound; a short 0.25s fade hides the cut")
    else:
        add("fadein", None, 0.9, "The track has a clean natural start, no fade needed")

    # -- End, Mix, Fade Out, Outro ------------------------------------------
    end, sung_end = a.content_end, _important_vocal_end(a)
    trimmed = False
    if trim_long_outros and sung_end and p.beat >= 1.0 and end - sung_end > 28000:
        cut = next((x for x in a.phrases if x >= sung_end + 14000), None)
        if cut and cut < end - 4000:
            end, trimmed = cut, True
    # After the song has died down for good, a quiet tail may go on for a long time.  The next item
    # must not wait for it, so the tail is faded out under that item instead.
    settled = max(a.decay_12, sung_end or 0)
    tail_cut = 0
    if not trimmed and settled > start and end - settled > _longest(a, p, max_overlap_s) * 1000 + 300:
        tail_cut = end - settled - int(_longest(a, p, max_overlap_s) * 1000)
        end -= tail_cut
    trail = (a.length_ms - end) / 1000
    add("end", end, (0.75 if trimmed else 0.85 if tail_cut else 0.93) - damaged,
        f"Leaves out the last {tail_cut / 1000:.1f}s of a long, very quiet tail" if tail_cut else
        "Shortens a long instrumental outro at a phrase boundary" if trimmed else
        f"Removes {trail:.2f}s of silence after the last sound" if trail > 0.15 else
        "The music runs to the end of the file")

    mix, conf, why = _mix_point(a, p, start, end, sung_end, max_overlap_s, trimmed)
    add("mix", mix, conf - damaged - (1 - trust) * 0.5, f"{why} [{p.name}]")

    loud_after = _loud_ms(a, mix, end, 7)
    if tail_cut and end - mix > 500:
        add("fadeout", mix, 0.85, f"Fades the quiet tail out under the next item ({(end - mix) / 1000:.1f}s)")
    elif trimmed or (a.ending == "cold" and loud_after > 1500 and end - mix > 2000):
        add("fadeout", mix, 0.8, f"The music stays loud for {(end - mix) / 1000:.1f}s after the mix point, "
                                 "so it is faded under the next item")
    else:
        add("fadeout", None, 0.88, "The song already fades out by itself" if a.ending == "fade" else
            "The last note dies away naturally" if a.ending == "ring" else
            "The song ends cleanly; a fade would spoil the ending")

    if sung_end is None:
        sec = [s for s in a.sections if end - 45000 <= s <= end - 4000 and s > a.length_ms * 0.5]
        if sec:
            add("outro", sec[-1], 0.55, "No vocals; this is the last clear change in the music")
        else:
            add("outro", None, 0.7, "No vocals and no distinct closing section")
    elif end - sung_end < 1000:
        add("outro", None, trust, "Vocals continue to the very end, so there is no outro")
    else:
        pos = min(sung_end, mix)
        add("outro", pos, trust - damaged, f"{(end - sung_end) / 1000:.1f}s of music after the last important vocal")
    return _sane(out, a)


def _important_vocal_end(a: TrackAnalysis) -> Optional[int]:
    """Last vocal a listener would miss: ad-libs already sunk in a fade do not count."""
    last = a.last_strong_vocal
    if last is None or a.ending != "fade":
        return last
    cutoff = max(a.decay_12, a.decay_start)
    kept = [min(e, cutoff) for s, e in a.strong_vocals if s < cutoff]
    return kept[-1] if kept else last


def _loud_ms(a: TrackAnalysis, s: int, e: int, below: float) -> int:
    return 100 * sum(1 for t in range(s, e, 100) if a.level_at(t) >= a.body_db - below)


def _longest(a: TrackAnalysis, p: Profile, max_overlap_s: float) -> float:
    longest = min(p.longest, max_overlap_s)
    # a faded tail is quiet, more of it may be covered
    return min(max_overlap_s, longest + 3) if a.ending == "fade" else longest


def _mix_point(a: TrackAnalysis, p: Profile, start: int, end: int, sung_end: Optional[int],
               max_overlap_s: float, trimmed: bool) -> tuple[int, float, str]:
    """Score every sensible position near the end and take the best one."""
    longest = _longest(a, p, max_overlap_s)
    lo = max(int(end - longest * 1000), start + (end - start) // 2)
    rhythmic = p.beat * min(1.0, a.beat_strength / 0.6)
    drums_end = max((e for s, e in a.drums), default=0)
    quiet = min(a.quiet_from or end, end)

    cands: dict[int, str] = {}
    for t in a.beats:
        if lo <= t < end - 150:
            cands[t] = "beat"
    for t in a.downbeats:
        if t in cands:
            cands[t] = "bar"
    for t in a.phrases:
        if t in cands:
            cands[t] = "phrase"
    for t, name in ((a.decay_12, "decay"), (a.decay_start, "decay"), (end - 120, "end"),
                    ((sung_end or 0) + 120, "vocal")):
        t = min(max(int(t), lo), end - 50)
        cands.setdefault(t, name)

    def cost(t: int) -> tuple[float, dict]:
        c: dict[str, float] = {}
        lost = sum(max(0, min(e, end) - max(s, t)) for s, e in a.strong_vocals) / 1000
        if sung_end is not None and a.ending == "fade":
            lost = max(0, sung_end - t) / 1000
        soft = 0.0 if a.ending == "fade" else sum(max(0, min(e, end) - max(s, t)) for s, e in a.vocals) / 1000
        c["vocal"] = lost * 2.5 + (0.6 if lost > 0.1 else 0) + 0.5 * max(0.0, soft - lost)
        audible = max(0, quiet - t) / 1000
        # a missing overlap matters little, except in dance music, where mixing is the style
        short = 0.6 if p.beat < 1 else 1.3
        c["overlap"] = 0.9 * abs(audible - p.target) / p.target * (short if audible < p.target else 1.0)
        # music that is still at full level fights with the next item, unless it is beat-matched
        loud = _loud_ms(a, t, end, 6) / 1000
        c["clash"] = loud * (0.35 if p.beat < 0.5 else 0.22 if p.beat < 1 else 0.10)
        # waiting after both the level and the singer have gone is dead air
        settled = max(a.decay_12, a.decay_start, 0 if a.ending == "fade" else sung_end or 0)
        gap = max(0, t - settled) / 1000
        drop = max(0.0, a.body_db - 14 - a.level_at(t)) / 10 if t > settled + 150 else 0.0
        c["gap"] = gap * 0.8 + min(2.0, drop)
        if t < drums_end - 200 and rhythmic > 0.05:
            kind = cands.get(t, "")
            c["beat"] = rhythmic * {"phrase": 0.0, "bar": 0.25, "beat": 0.6}.get(kind, 0.9)
        return sum(c.values()), c

    scored = sorted(((*cost(t), t) for t in cands), key=lambda x: x[0])
    best, parts, t = scored[0]
    overlap = (end - t) / 1000
    # a short overlap is often simply what the song allows, so it says little about certainty
    conf = 0.93 - min(0.5, (best - 0.6 * parts["overlap"]) * 0.22)
    if sung_end is not None and a.last_strong_vocal and end - a.last_strong_vocal < 700:
        why = f"Vocals run to the end, so the next item waits until they finish ({overlap:.1f}s overlap)"
    elif a.ending == "fade":
        why = f"Natural fade: mixes once the song has clearly died down ({overlap:.1f}s of fading tail)"
    elif a.ending == "ring":
        why = f"Mixes as the final note rings out ({overlap:.1f}s overlap)"
    elif overlap < 0.6:
        why = "Clean, cold ending: the next item follows immediately"
    else:
        why = f"{overlap:.1f}s overlap in the closing section"
    kind = cands[t]
    if "beat" in parts and kind in ("phrase", "bar", "beat"):
        why += {"phrase": ", on a phrase boundary", "bar": ", on the first beat of a bar",
                "beat": ", on the beat"}[kind]
    if sung_end is not None and t >= sung_end:
        why += f", {(t - sung_end) / 1000:.1f}s after the last important vocal"
    elif parts["vocal"] > 0.6:
        conf -= 0.25
        why += "; some late vocals are overlapped"
    return t, conf, why


def _sane(out: dict[str, Recommendation], a: TrackAnalysis) -> dict[str, Recommendation]:
    """Drop optional markers that contradict the essential ones instead of writing nonsense."""
    get = lambda k: out[k].position  # noqa: E731
    if get("outro") is not None and get("intro") is not None and get("outro") <= get("intro"):
        out["outro"] = Recommendation("outro", None, 0.5, "No closing section distinct from the intro")
    for _ in range(len(AUTO_KEYS)):
        problems = validate({k: r.position for k, r in out.items()}, a.length_ms)
        if not problems:
            break
        for key in ("fadein", "fadeout", "mixstart", "outro", "intro"):
            if out[key].position is None:
                continue
            kept, out[key] = out[key], Recommendation(
                key, None, 0.3, f"Left out because it conflicts with other markers: {problems[0]}")
            if len(validate({k: r.position for k, r in out.items()}, a.length_ms)) < len(problems):
                break
            out[key] = kept
    return {k: out[k] for k in AUTO_KEYS}


def to_json(recs: dict[str, Recommendation]) -> str:
    return json.dumps({k: asdict(r) for k, r in recs.items()}, ensure_ascii=False)


def from_json(text: str) -> dict[str, Recommendation]:
    return {k: Recommendation(**v) for k, v in json.loads(text).items()}
