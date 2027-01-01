"""Marker definitions and the translation between positions and stored values.

The stored form is the one RadioBOSS uses; other tools are translated in automarker/playout.  Established by experiment against RadioBOSS 7.2.5.0 and its own Track Tool
(see docs/RADIOBOSS_INTEGRATION.md):

* values are integer milliseconds, -1 (or NULL on never-populated rows) = not set
* Start, End, Intro, Fade In, Mix Start and the Hooks count from the START of the file
* Outro, Fade Out and Mix count BACKWARDS FROM THE END of the file

Everywhere in this application a marker position is an absolute millisecond offset
from the start of the file.  Only encode()/decode() know about the storage form.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping, Optional

UNSET = -1


@dataclass(frozen=True)
class MarkerDef:
    key: str            # name used inside the application
    label: str          # name RadioBOSS shows in Track Tool
    column: str         # tracks2 column
    from_end: bool      # stored as distance from end of file
    color: str
    is_text: bool = False   # RadioBOSS keeps hooks in TEXT columns
    api_attr: str = ""      # attribute name in the readtag XML
    description: str = ""


MARKERS: dict[str, MarkerDef] = {m.key: m for m in (
    MarkerDef("start", "Start", "cuein", False, "#ff4d4f", api_attr="Start",
              description="Playback begins here"),
    MarkerDef("mixstart", "Mix Start", "mixstart", False, "#3aa7e0",
              description="Lined up with the previous track's Mix point"),
    MarkerDef("fadein", "Fade In", "fadein", False, "#f5a623", api_attr="FadeIn",
              description="Fade-in runs from Start to this position"),
    MarkerDef("intro", "Intro", "intro", False, "#2ecc71", api_attr="Intro",
              description="End of the talk-over intro (vocals begin)"),
    MarkerDef("outro", "Outro", "outro", True, "#1abc9c", api_attr="Outro",
              description="Beginning of the closing section (vocals finished)"),
    MarkerDef("fadeout", "Fade Out", "fadeout", True, "#e67e22", api_attr="FadeOut",
              description="Fade-out runs from this position to End"),
    MarkerDef("mix", "Mix", "mixpoint", True, "#ff5c8a", api_attr="Mix",
              description="The next item starts here"),
    MarkerDef("end", "End", "cueout", False, "#c0392b", api_attr="End",
              description="Playback stops here"),
    MarkerDef("hookin", "Hook In", "hookin", False, "#8e6bff", True, "HookIn",
              "Teaser start"),
    MarkerDef("hookout", "Hook Out", "hookout", False, "#8e6bff", True, "HookOut",
              "Teaser end"),
)}

MARKER_KEYS = tuple(MARKERS)
# Markers the analysis engine calculates.  Hooks are editable but never auto-generated.
AUTO_KEYS = ("start", "mixstart", "fadein", "intro", "outro", "fadeout", "mix", "end")
COLUMNS = tuple(m.column for m in MARKERS.values())

Positions = dict  # key -> Optional[int] absolute ms


def encode(key: str, position_ms: Optional[int], length_ms: int) -> int:
    """Absolute position -> integer RadioBOSS stores."""
    if position_ms is None:
        return UNSET
    pos = int(round(position_ms))
    if pos < 0 or pos > length_ms:
        raise ValueError(f"{MARKERS[key].label} at {pos} ms is outside the track (0-{length_ms} ms)")
    return length_ms - pos if MARKERS[key].from_end else pos


def decode(key: str, raw, length_ms: int) -> Optional[int]:
    """Stored value -> absolute position (None when not set)."""
    value = normalise_raw(raw)
    if value == UNSET:
        return None
    return length_ms - value if MARKERS[key].from_end else value


def normalise_raw(raw) -> int:
    if raw is None or raw == "":
        return UNSET
    try:
        value = int(float(raw))
    except (TypeError, ValueError):
        return UNSET
    return UNSET if value < 0 else value


def to_db(key: str, raw: int):
    """Match the storage class RadioBOSS itself uses for the column."""
    return str(raw) if MARKERS[key].is_text else int(raw)


def decode_all(raw: Mapping[str, object], length_ms: int) -> Positions:
    return {k: decode(k, raw.get(k), length_ms) for k in MARKER_KEYS}


def validate(pos: Mapping[str, Optional[int]], length_ms: int, min_play_ms: int = 3000,
             hook_limit_ms: int = 21000) -> list[str]:
    """Return human-readable problems.  An empty list means the set is safe to write."""
    problems: list[str] = []
    if length_ms <= 0:
        return ["Track length is unknown"]
    for key, value in pos.items():
        if value is None:
            continue
        if not 0 <= value <= length_ms:
            problems.append(f"{MARKERS[key].label} ({fmt(value)}) is outside the track")
    if problems:
        return problems

    get = pos.get
    start = get("start") if get("start") is not None else 0
    end = get("end") if get("end") is not None else length_ms
    if end - start < min(min_play_ms, length_ms // 2):
        problems.append(f"Only {(end - start) / 1000:.1f}s would play between Start and End")
    for key in ("mixstart", "fadein", "intro", "outro", "fadeout", "mix", "hookin", "hookout"):
        v = get(key)
        if v is not None and not start <= v <= end:
            problems.append(f"{MARKERS[key].label} ({fmt(v)}) is not between Start and End")
    if get("mixstart") is not None and get("start") is None:
        problems.append("Mix Start needs Start to be set")

    def ordered(a: str, b: str) -> None:
        if get(a) is not None and get(b) is not None and get(a) >= get(b):
            problems.append(f"{MARKERS[a].label} ({fmt(get(a))}) must come before "
                            f"{MARKERS[b].label} ({fmt(get(b))})")
    ordered("intro", "outro")
    ordered("mixstart", "mix")
    ordered("fadein", "fadeout")
    ordered("fadein", "mix")
    ordered("hookin", "hookout")
    if hook_limit_ms and get("hookin") is not None and get("hookout") is not None \
            and get("hookout") - get("hookin") > hook_limit_ms:
        problems.append(f"Hooks must be {hook_limit_ms // 1000} seconds or shorter")
    return problems


def fmt(ms: Optional[int]) -> str:
    if ms is None:
        return "–"
    sign = "-" if ms < 0 else ""
    ms = abs(int(ms))
    return f"{sign}{ms // 60000}:{ms % 60000 / 1000:05.2f}"
