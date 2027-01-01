"""Cue points kept as "&key=value&key=value" text in a MySQL column: RadioDJ and SAM Broadcaster."""
from __future__ import annotations

from typing import Optional

from ..markers import MARKER_KEYS, decode, encode

Positions = dict[str, Optional[int]]        # absolute ms, None = not set


class CueText:
    """The text as an editable list.  Everything that is not changed stays exactly as it was."""

    def __init__(self, text: str):
        self.parts = text.split("&") if text else []

    def get(self, key: str) -> Optional[float]:
        for p in self.parts:
            k, eq, v = p.partition("=")
            if eq and k == key:     # the tools use the first occurrence
                try:
                    n = float(v.replace(",", "."))
                except ValueError:
                    return None
                return n if abs(n) < 1e9 else None      # also rejects NaN and infinity
        return None

    def set(self, key: str, value: str) -> None:
        for i, p in enumerate(self.parts):
            if p.partition("=")[0] == key:
                self.parts[i] = f"{key}={value}"
                return
        self.parts = (self.parts or [""]) + [f"{key}={value}"]

    def remove(self, key: str) -> None:
        self.parts = [p for p in self.parts if p.partition("=")[0] != key]

    def __str__(self) -> str:
        return "&".join(self.parts)


def to_raw(pos: Positions, length: int) -> dict[str, int]:
    """Positions -> AutoMarker's stored integers.  Rounding may put a value just past the end."""
    return {k: -1 if pos.get(k) is None or not length else encode(k, min(max(0, pos[k]), length), length)
            for k in MARKER_KEYS}


def from_raw(raw: dict[str, int], length: int) -> Positions:
    return {k: decode(k, v, length) for k, v in raw.items()}


class RadioDJCues:
    """songs.cue_times, seconds with a decimal point.

        &sta=0.1&int=18.1&out=146.3&xta=177.7&end=178.8&fin=0&fou=1.1

    sta start, int intro, out outro, xta next track starts, end end, hin/hou hook; all counted from the
    start of the file.  fin and fou are the LENGTHS of the fades.  RadioDJ always writes sta, xta, end, fin
    and fou, so "not set" is written as their neutral value.
    """
    TIMES = {"start": "sta", "intro": "int", "outro": "out", "mix": "xta", "end": "end", "hookin": "hin",
             "hookout": "hou"}
    ALWAYS = ("sta", "xta", "end", "fin", "fou")

    @staticmethod
    def _ms(c: CueText, key: str) -> Optional[int]:
        v = c.get(key)
        return None if v is None or v < 0 else round(v * 1000)

    @staticmethod
    def _text(ms: int) -> str:
        return f"{ms / 1000:.3f}".rstrip("0").rstrip(".")

    @classmethod
    def decode(cls, text: str, length: int) -> Positions:
        c = CueText(text)
        pos: Positions = {k: cls._ms(c, name) for k, name in cls.TIMES.items()}
        pos["start"] = pos["start"] or None
        if pos["end"] is not None and (pos["end"] == 0 or pos["end"] >= length - 1):
            pos["end"] = None
        end = pos["end"] if pos["end"] is not None else length
        if pos["mix"] is not None and (pos["mix"] == 0 or pos["mix"] >= end - 1):
            pos["mix"] = None       # the next track simply starts at the end
        fin, fou = cls._ms(c, "fin"), cls._ms(c, "fou")
        pos["fadein"] = (pos["start"] or 0) + fin if fin else None
        pos["fadeout"] = max(0, end - fou) if fou else None
        return pos

    @classmethod
    def encode(cls, text: str, changes: Positions, length: int) -> str:
        c, old = CueText(text), cls.decode(text, length)
        new = {**old, **changes}
        for key in ("intro", "outro", "hookin", "hookout"):
            if key in changes:
                if new[key] is None:
                    c.remove(cls.TIMES[key])
                else:
                    c.set(cls.TIMES[key], cls._text(new[key]))
        start = new["start"] or 0
        end = new["end"] if new["end"] is not None else length
        neutral = {"sta": start, "xta": new["mix"] if new["mix"] is not None else end, "end": end,
                   "fin": new["fadein"] - start if new["fadein"] is not None else 0,
                   "fou": end - new["fadeout"] if new["fadeout"] is not None else 0}
        # a value is rewritten only if it really differs, so RadioDJ's own precision survives
        for name in cls.ALWAYS:
            want, have = max(0, neutral[name]), cls._ms(c, name)
            if have is None or abs(have - want) > 1:
                c.set(name, cls._text(want))
        return str(c)


class SamCues:
    """songlist.xfade, whole milliseconds.

        &c=1232&e=241788&i=25425&o=235141&x=238000&xf=1

    c start, i intro, o outro, e end, x the fixed point where the next track starts (negative = counted from
    the end), xf the kind of cross-fade (1 = use x).  Volumes, curves and fade lengths are left alone.
    """
    TIMES = {"start": "c", "intro": "i", "outro": "o", "end": "e"}

    @classmethod
    def decode(cls, text: str, length: int) -> Positions:
        c = CueText(text)
        pos: Positions = {}
        for key, name in cls.TIMES.items():
            v = c.get(name)
            pos[key] = None if v is None or v <= 0 else round(v)
        x, kind = c.get("x"), c.get("xf")
        pos["mix"] = None if x is None or x == 0 or kind not in (None, 1) else \
            max(0, round(length + x if x < 0 else x))
        return pos

    @classmethod
    def encode(cls, text: str, changes: Positions, length: int) -> str:
        c, old = CueText(text), cls.decode(text, length)
        for key, value in changes.items():
            if value == old.get(key) or (key == "start" and not value and old["start"] is None):
                continue
            if key == "mix":
                if value:
                    c.set("x", str(value))
                    c.set("xf", "1")
                else:
                    c.remove("x")
                    c.remove("xf")
            elif value:
                c.set(cls.TIMES[key], str(value))
            else:
                c.remove(cls.TIMES[key])
        return str(c)
