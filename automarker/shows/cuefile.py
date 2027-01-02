"""CUE files in the form RadioBOSS itself writes beside its stream archive.

RadioBOSS reads `show.cue` beside `show.mp3` while the file plays and sends out the title of the current entry.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

from .tracklist import read_text

MAX_TRACKS = 99         # limit of the CUE format


class CueError(Exception):
    pass


@dataclass
class Cue:
    title: str
    start_s: float


def _stamp(s: float) -> str:
    frames = max(0, round(s * 75))
    return f"{frames // 4500:02d}:{frames // 75 % 60:02d}:{frames % 75:02d}"


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace('"', "'")).strip()


def render(audio_name: str, cues: list[Cue]) -> str:
    kind = {".wav": "WAVE", ".aif": "AIFF", ".aiff": "AIFF"}.get(Path(audio_name).suffix.lower(), "MP3")
    lines = ['REM COMMENT "Created by AutoMarker"', f'FILE "{audio_name}" {kind}']
    for i, c in enumerate(cues, 1):
        lines += [f"  TRACK {i:02d} AUDIO", f'    TITLE "{_clean(c.title)}"', f"    INDEX 01 {_stamp(c.start_s)}"]
    return "\r\n".join(lines) + "\r\n"


def parse(text: str) -> list[Cue]:
    out: list[Cue] = []
    for block in re.split(r"(?mi)^\s*TRACK\s+\d+\s+AUDIO\s*$", text)[1:]:
        t = re.search(r'(?mi)^\s*TITLE\s+"?(.*?)"?\s*$', block)
        p = re.search(r'(?mi)^\s*PERFORMER\s+"?(.*?)"?\s*$', block)
        at = re.search(r"(?mi)^\s*INDEX\s+01\s+(\d+):(\d{2}):(\d{2})", block)
        if at:
            title = " - ".join(x[1] for x in (p, t) if x and x[1])
            out.append(Cue(title, int(at[1]) * 60 + int(at[2]) + int(at[3]) / 75))
    return out


def prepare(cues: list[Cue], show: str, seconds: float) -> list[Cue]:
    """Sorted, inside the file, and with the name of the show until the first song begins."""
    cues = sorted((c for c in cues if c.start_s < seconds - 1), key=lambda c: c.start_s)
    out: list[Cue] = []
    for c in cues:
        if out and c.start_s - out[-1].start_s < 1:
            out[-1] = c
        else:
            out.append(c)
    if not out or out[0].start_s > 2:
        out.insert(0, Cue(show, 0.0))
    else:
        out[0] = Cue(out[0].title, 0.0)
    return out[:MAX_TRACKS]


def write(audio: str, cues: list[Cue]) -> Path:
    """Writes the file beside the audio and reads it back.  The audio itself is not touched."""
    target = Path(audio).with_suffix(".cue")
    text = render(Path(audio).name, cues)
    tmp = target.with_name(target.name + ".tmp")
    try:
        tmp.write_bytes(b"\xef\xbb\xbf" + text.encode("utf-8"))
        os.replace(tmp, target)
        back = parse(read_text(str(target)))
    except OSError as e:
        tmp.unlink(missing_ok=True)
        raise CueError(f"The cue file could not be written: {e.strerror or e}") from e
    if len(back) != len(cues) or any(b.title != _clean(c.title) or abs(b.start_s - c.start_s) > .02
                                     for b, c in zip(back, cues)):
        raise CueError("The cue file on the disk differs from what was written")
    return target
