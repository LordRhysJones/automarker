"""Reads the text files that come with syndicated shows.  They are written by people, so the form varies a lot."""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

MAX_BYTES = 2_000_000
_TIME = r"(?:\d{1,2}:)?\d{1,3}:\d{2}"
# a number in front of the line: "01.", "1)", "#3", "12 -", "Track 4:"
_NUMBER = re.compile(r"^\s*(?:track\s*)?#?\s*\d{1,3}\s*(?:[.):\]]|-(?=\s)|\t)\s*", re.I)
_BULLET = re.compile(r"^\s*[*•·▪►>]+\s*")
_LEAD_TIME = re.compile(rf"^\s*[\[(]?\s*({_TIME})(?:[.,]\d+)?\s*[\])]?\s*[-–—|:]?\s*")
_TAIL_TIME = re.compile(rf"\s*[-–—|]?\s*[\[(]?\s*({_TIME})\s*[\])]?\s*$")
_SPLIT = re.compile(r"\s+[-–—−]{1,2}\s+|\t+|\s*\|\s*")
_PART = re.compile(r"^\W*(?:hour|hr|part|pt|segment|disc|cd)\W*(\d{1,2}|one|two|three|four|five|six)\b\W*$", re.I)
_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6}
_LABEL = re.compile(r"\s*\[[^\]]*\]\s*$")
_TALK = re.compile(r"^(?:id|intro|outro|jingle|sweeper|news|ads?|talk|link|break|interview|promo)$", re.I)


@dataclass
class Entry:
    artist: str
    title: str
    time_s: Optional[int] = None    # as written in the file
    part: int = 0                   # 0 = the file does not say

    @property
    def text(self) -> str:
        return f"{self.artist} - {self.title}" if self.artist else self.title


def read_text(path: str) -> str:
    data = Path(path).read_bytes()[:MAX_BYTES]
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return data.decode("utf-16", "replace")
    for enc in ("utf-8-sig", "cp1252"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            pass
    return data.decode("latin-1")


def _seconds(text: str) -> int:
    total = 0
    for p in text.split(":"):
        total = total * 60 + int(p)
    return total


def parse(text: str) -> list[Entry]:
    """Every line that looks like "artist - title", with its time if there is one."""
    out: list[Entry] = []
    part = 0
    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = raw.replace("\u00a0", " ").strip()
        if not line or "://" in line or "www." in line.lower() or "@" in line:
            continue
        m = _PART.match(line)
        if m:
            part = _WORDS.get(m[1].lower()) or int(m[1])
            continue
        line = _BULLET.sub("", line)
        at = None
        # number and time come in both orders: "01. [03:20] A - B" and "03:20 01. A - B"
        for _ in range(2):
            m = _LEAD_TIME.match(line)
            if m and at is None:
                at, line = _seconds(m[1]), line[m.end():]
            else:
                line = _NUMBER.sub("", line, count=1)
        m = _TAIL_TIME.search(line)
        if m:
            line = line[:m.start()]     # the length of the song or its time: cannot be told apart, so it is not used
        pieces = [p.strip(" \"“”") for p in _SPLIT.split(line, maxsplit=1)]
        if len(pieces) == 2 and all(pieces):
            artist, title = pieces
            if not _TALK.match(title) and len(line) < 250:
                out.append(Entry(artist, _LABEL.sub("", title) or title, at, part))
            continue
        m = re.match(r"^[\"“](.+?)[\"”]\s+by\s+(.+)$", line, re.I)
        if m:
            out.append(Entry(m[2].strip(), m[1].strip(), at, part))
    # a heading such as "My Show - Episode 12" above the list, where the songs themselves are timed or numbered
    if len(out) > 2 and re.search(r"\b(?:episode|ep|week|show|radio|tracklist|track list|\d{4})\b",
                                  out[0].text, re.I) and out[0].time_s is None and _plain_head(text):
        out.pop(0)
    times = [e.time_s for e in out]
    if any(t is not None for t in times):
        known = [t for t in times if t is not None]
        by_part: dict[int, list[int]] = {}
        for e in out:
            if e.time_s is not None:
                by_part.setdefault(e.part, []).append(e.time_s)
        if len(known) < 2 or any(b < a for v in by_part.values() for a, b in zip(v, v[1:])):
            for e in out:       # not rising: these are song lengths, not positions
                e.time_s = None
    return out


def _plain_head(text: str) -> bool:
    """The first list line has no number or time, but later ones do."""
    lines = [ln.strip() for ln in text.splitlines() if _SPLIT.search(ln.strip())]
    marked = [bool(_NUMBER.match(ln) or _LEAD_TIME.match(ln)) for ln in lines]
    return bool(marked) and not marked[0] and sum(marked) >= len(marked) * .6


def normal(text: str) -> str:
    """For comparing names: no case, brackets, accents, "feat." or punctuation."""
    import unicodedata
    t = unicodedata.normalize("NFKD", text.lower()).encode("ascii", "ignore").decode() or text.lower()
    t = re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", t)
    t = re.sub(r"\b(?:feat|ft|featuring)\b.*", " ", t)
    return re.sub(r"[^a-z0-9]+", " ", t.replace("'", "").replace("&", " and ")).strip()


def artists(text: str) -> set[str]:
    """The single artists of "A, B & C feat. D"."""
    parts = re.split(r"[,;/&×+]|\b(?:feat|ft|featuring|vs|with|and|x)\b\.?", text, flags=re.I)
    return {n for n in (normal(p) for p in parts) if n} | {normal(text)}
