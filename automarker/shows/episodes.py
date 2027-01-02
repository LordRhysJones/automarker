"""Finds the newest episode of a show and prepares it for RadioBOSS.

The files that arrive are only read.  Each episode gets a folder of its own with copies and cue files, and RadioBOSS
plays a playlist that always points to the newest one, so a show that is on the air is never changed.
"""
from __future__ import annotations

import ctypes
import json
import os
import re
import shutil
import threading
import time
import uuid
import zipfile
from ctypes import wintypes
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

from ..config import Settings, data_dir
from ..db import Database
from ..library import AUDIO, file_tags
from . import cuefile, fingerprint
from .audd import Audd, AuddError, Budget, Heard
from .match import FOUND, LEFT_OUT, ROUGH, Library, Match, Song, match
from .tracklist import Entry, normal, parse, read_text

QUIET_S = 30                # a file that changed more recently may still be arriving
ZIP_LIMIT = 6 * 1024 ** 3
TOGETHER_S = 24 * 3600      # parts of one episode arrive within a day
_PART = re.compile(r"[\s_.\-–(\[]*(?:\b|_)(?:part|pt|hour|hr|segment|seg|block)[\s_.\-]*(\d{1,2})(?!\d)[)\]]*", re.I)
_LIST_WORDS = {"tracklist", "tracklisting", "tracklists", "track", "tracks", "list", "listing", "playlist"}
_LAST = re.compile(r"[\s_.\-–(\[]+(\d{1,2})[)\]]*$")


class EpisodeError(Exception):
    pass


@dataclass
class Show:
    name: str
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    words: str = ""             # what its file names contain, empty = the name
    days: str = "0000000"       # Monday first
    time: str = "20:00:00"
    minutes: int = 60
    cut_in: bool = False
    scheduled: bool = False
    playlist: str = ""
    episode: str = ""           # which files the prepared episode came from
    label: str = ""
    prepared: str = ""          # when
    parts: list = field(default_factory=list)       # [{"file", "seconds", "tracks": [{title, start, status, note}]}]
    warning: str = ""           # what did not work, although the episode is ready
    folders: list = field(default_factory=list)     # made by AutoMarker, newest last

    @property
    def start_s(self) -> int:
        h, m, s = (*map(int, self.time.split(":")), 0)[:3]
        return h * 3600 + m * 60 + s


@dataclass
class Episode:
    label: str
    files: list[Path]           # in playing order
    texts: dict[int, Path]      # track lists by part, 0 = for the whole show
    newest: float
    archive: Optional[Path] = None
    numbers: list[int] = field(default_factory=list)

    @property
    def missing(self) -> str:
        """A part that has not arrived yet."""
        gaps = set(range(1, max(self.numbers, default=0) + 1)) - set(self.numbers)
        return f"Part {min(gaps)} has not arrived" if gaps else ""

    @property
    def ready(self) -> bool:
        return not self.missing and all(finished(p) for p in self.sources)

    @property
    def sources(self) -> list[Path]:
        return [self.archive] if self.archive else [*self.files, *self.texts.values()]

    @property
    def key(self) -> str:
        out = []
        for p in self.sources:
            st = p.stat()
            out.append(f"{p.name}|{st.st_size}|{int(st.st_mtime)}")
        return "\n".join(out)


def downloads_folder() -> str:
    """The user may have moved it, so Windows is asked."""
    try:
        buf = ctypes.c_wchar_p()
        guid = (ctypes.c_byte * 16).from_buffer_copy(uuid.UUID("374DE290-123F-4565-9164-39C4925E467B").bytes_le)
        if ctypes.windll.shell32.SHGetKnownFolderPath(ctypes.byref(guid), 0, None, ctypes.byref(buf)) == 0:
            path = buf.value
            ctypes.windll.ole32.CoTaskMemFree(buf)
            return path
    except OSError:
        pass
    return str(Path.home() / "Downloads")


def source_folder(s: Settings) -> str:
    return s.shows_source or downloads_folder()


def target_folder(s: Settings) -> Path:
    return Path(s.shows_folder) if s.shows_folder else Path.home() / "Music" / "AutoMarker Shows"


def finished(path: Path) -> bool:
    """False while another program still writes the file."""
    try:
        st = path.stat()
        if not st.st_size or time.time() - st.st_mtime < QUIET_S:
            return False
        create = ctypes.WinDLL("kernel32", use_last_error=True).CreateFileW
        create.restype = wintypes.HANDLE
        create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                           wintypes.DWORD, wintypes.HANDLE]
        h = create(str(path), 0x80000000, 1, None, 3, 0, None)      # read, and nobody else may be writing
        if h in (None, wintypes.HANDLE(-1).value):
            return False
        ctypes.windll.kernel32.CloseHandle(wintypes.HANDLE(h))
        return True
    except OSError:
        return False


def split_part(stem: str) -> tuple[str, int]:
    """("My Show 245", 2) for "My Show 245 - Part 2"."""
    m = _PART.search(stem)
    return (normal(stem[:m.start()] + " " + stem[m.end():]), int(m[1])) if m else (normal(stem), 0)


def _newest(files: list[Path]) -> dict[tuple[int, str], Path]:
    """One file per part: the same name often comes back every week, as "Part 1.mp3" and then "Part 1 (1).mp3"."""
    files = sorted(files, key=lambda p: -p.stat().st_mtime)
    out: dict[tuple[int, str], Path] = {}
    for p in files:
        if files[0].stat().st_mtime - p.stat().st_mtime < TOGETHER_S:
            out.setdefault((split_part(p.stem)[1], p.suffix.lower()), p)
    return out


def group(files: list[Path]) -> list[tuple[str, list[Path], list[int]]]:
    """Parts that belong together, in order: name, files, part numbers (0 = one whole show)."""
    named: dict[tuple, list[Path]] = {}
    loose = []
    for p in files:
        base, part = split_part(p.stem)
        named.setdefault((p.parent, base), []).append(p) if part else loose.append(p)
    sets = {k: _newest(v) for k, v in named.items()}
    # "Show 1", "Show 2" are parts only if they arrived together; "Show 245" is an episode
    ends: dict[tuple, dict] = {}
    for p in loose:
        m = _LAST.search(p.stem)
        if m and 1 <= int(m[1]) <= 12:
            ends.setdefault((p.parent, normal(p.stem[:m.start()])), {})[(int(m[1]), p.suffix.lower())] = p
    for key, found in ends.items():
        numbers = sorted({n for n, _ in found})
        times = [p.stat().st_mtime for p in found.values()]
        if len(numbers) > 1 and numbers == list(range(1, len(numbers) + 1)) and max(times) - min(times) < TOGETHER_S:
            sets[key] = found
            loose = [p for p in loose if p not in found.values()]
    out = []
    for (_, base), found in sets.items():
        kinds = [k for _, k in found]
        # the same parts as MP3 and WAV: one kind is enough, the one with the most parts
        kind = max(sorted(set(kinds)), key=kinds.count)
        keys = [k for k in sorted(found) if k[1] == kind]
        out.append((base, [found[k] for k in keys], [k[0] for k in keys]))
    whole: dict[tuple, Path] = {}
    for p in sorted(loose, key=lambda p: -p.stat().st_mtime):
        whole.setdefault((p.parent, normal(p.stem)), p)
    return out + [(k[1], [p], [0]) for k, p in whole.items()]


def _fits(show: Show, name: str) -> bool:
    words = normal(show.words or show.name).split()
    have = normal(re.sub(r"[_.]", " ", name))
    return bool(words) and all(re.search(rf"\b{re.escape(w)}\b", have) for w in words)


def _texts_for(base: str, files: list[Path], texts: list[Path]) -> dict[int, Path]:
    """The track lists by part (0 = for the whole show): named like the audio, or the only text in its folder."""
    near = [t for t in texts if t.parent == files[0].parent]
    want = set(base.split())

    def likeness(t: Path) -> float:
        have = set(split_part(re.sub(r"[_.]", " ", t.stem))[0].split()) - _LIST_WORDS
        return len(want & have) / max(1, len(want | have))
    near.sort(key=lambda t: (-likeness(t), -t.stat().st_mtime))
    good = [t for t in near if likeness(t) >= max(.6, likeness(near[0]))]
    out: dict[int, Path] = {}
    for t in good:
        out.setdefault(split_part(t.stem)[1], t)
    if 0 in out:
        return {0: out[0]}
    if out:
        return out
    alone = len(near) == 1 and len(files) == sum(p.suffix.lower() in AUDIO for p in files[0].parent.iterdir())
    return {0: near[0]} if alone else {}


def find_episodes(show: Show, source: str, skip: Path) -> list[Episode]:
    """All episodes of this show in the folder, newest first."""
    root, out = Path(source), []
    if not root.is_dir():
        raise EpisodeError(f"The folder for new episodes cannot be reached: {source}")
    audio, texts = [], []
    for folder, dirs, names in os.walk(root):
        here = Path(folder)
        depth = len(here.relative_to(root).parts)
        dirs[:] = [] if depth >= 3 else [d for d in dirs if not d.startswith((".", "$")) and here / d != skip]
        mine = depth > 0 and _fits(show, here.name)
        for n in names:
            p, ext = here / n, os.path.splitext(n)[1].lower()
            if ext == ".txt":
                texts.append(p)
            elif (ext in AUDIO or ext == ".zip") and (mine or _fits(show, p.stem)) and not n.startswith("._"):
                if ext == ".zip":
                    out.append(Episode(p.stem, [], {}, p.stat().st_mtime, p))
                else:
                    audio.append(p)
    for base, files, numbers in group(audio):
        out.append(Episode(split_part(files[0].stem)[0].title() if len(files) > 1 else files[0].stem, files,
                           _texts_for(base, files, texts), max(p.stat().st_mtime for p in files), None, numbers))
    return sorted(out, key=lambda e: -e.newest)


def unpack(ep: Episode, work: Path) -> Episode:
    """Only audio and text, under their plain names."""
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    try:
        with zipfile.ZipFile(ep.archive) as z:
            total = 0
            for i in z.infolist():
                name = os.path.basename(i.filename.replace("\\", "/"))
                ext = os.path.splitext(name)[1].lower()
                if i.is_dir() or name.startswith("._") or ext not in AUDIO | {".txt"}:
                    continue
                total += i.file_size
                if total > ZIP_LIMIT:
                    raise EpisodeError("The ZIP file is larger than a show can be")
                with z.open(i) as src, open(work / re.sub(r'[<>:"|?*]', "_", name), "xb") as dst:
                    shutil.copyfileobj(src, dst, 1 << 20)
    except (zipfile.BadZipFile, OSError, RuntimeError) as e:
        raise EpisodeError(f"The ZIP file cannot be read: {e}") from e
    files = [p for p in work.iterdir() if p.suffix.lower() in AUDIO]
    if not files:
        raise EpisodeError("The ZIP file contains no audio")
    groups = group(files)
    base, parts, numbers = max(groups, key=lambda g: sum(p.stat().st_size for p in g[1]))
    texts = [p for p in work.iterdir() if p.suffix.lower() == ".txt"]
    lists = _texts_for(base, parts, texts) or ({0: texts[0]} if len(texts) == 1 else {})
    out = Episode(ep.label, parts, lists, ep.newest, None, numbers)
    if out.missing:
        raise EpisodeError(f"{out.missing} (it is not in the ZIP file)")
    return out


def file_name(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", text)).strip(" .") or "Show"


class ShowBook:
    """All shows, kept in one file in the data folder."""
    def __init__(self, path: Optional[Path] = None):
        self.path = path or data_dir() / "shows.json"
        self.lock = threading.RLock()
        self.shows: list[Show] = []
        if self.path.is_file():
            known = {f.name for f in fields(Show)}
            self.shows = [Show(**{k: v for k, v in d.items() if k in known})
                          for d in json.loads(self.path.read_text("utf-8"))]

    def save(self) -> None:
        with self.lock:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps([asdict(s) for s in self.shows], indent=1, ensure_ascii=False), "utf-8")
            os.replace(tmp, self.path)

    def get(self, show_id: str) -> Optional[Show]:
        return next((s for s in self.shows if s.id == show_id), None)


def audd_budget(s: Settings) -> Budget:
    return Budget(data_dir() / "audd-usage.json", s.shows_audd_limit)


def audd_for(s: Settings) -> Optional[Audd]:
    key = s.tool_secret("audd", "key") if s.shows_audd else ""
    return Audd(key, data_dir() / "audd-answers", audd_budget(s)) if key else None


def songs(db: Database) -> list[Song]:
    return [Song(r["path"], r["title"] or "", r["artist"] or "")
            for r in db.all("SELECT path, title, artist, length_ms FROM tracks WHERE present = 1")
            if not r["length_ms"] or 60_000 <= r["length_ms"] <= 1_200_000]


def _publish(show: Show, folder: Path) -> None:
    """Point the playlist to the files of this episode."""
    lines = ["#EXTM3U"]
    for p in show.parts:
        lines += [f"#EXTINF:{round(p['seconds'])},{show.name}", p["file"]]
    target = folder / f"{file_name(show.name)}.m3u8"
    tmp = target.with_suffix(".tmp")
    tmp.write_bytes(b"\xef\xbb\xbf" + ("\r\n".join(lines) + "\r\n").encode("utf-8"))
    os.replace(tmp, target)
    show.playlist = str(target)


def write_cues(name: str, parts: list[dict]) -> None:
    for p in parts:
        cues = [cuefile.Cue(t["title"], t["start"]) for t in p["tracks"] if t["start"] is not None]
        cuefile.write(p["file"], cuefile.prepare(cues, name, p["seconds"]))


def _by_part(ms: list[Match], starts: list[float]) -> list[list[dict]]:
    out: list[list[dict]] = [[] for _ in starts]
    at = 0
    for m in ms:
        if m.start_s is not None:
            # a song that begins in the last moments belongs to the next part
            near = .5 if m.status == FOUND else 4
            at = max(i for i, s in enumerate(starts) if s <= m.start_s + near)
        t = {"title": m.entry.text, "start": None if m.start_s is None else round(max(0.0, m.start_s - starts[at]), 2),
             "status": m.status, "note": m.note}
        out[at].append(t)
    for part in out:
        # songs without a position stay beside their neighbours in the list
        known = [t for t in part if t["start"] is not None]
        known.sort(key=lambda t: t["start"])
        rest = iter(known)
        part[:] = [next(rest) if t["start"] is not None else t for t in part]
    return out


def analyse(files: list[Path], texts: dict[int, Path], library: Library,
            progress: Callable[[str], None] = lambda t: None, stop: Callable[[], bool] = lambda: False,
            audd: Optional[Audd] = None, warn: Callable[[str], None] = lambda t: None) -> list[dict]:
    """The parts of a show with their songs, as kept in Show.parts."""
    entries: list[Entry] = []
    for number, text in sorted(texts.items()):
        some = parse(read_text(str(text)))
        for e in some:
            e.part = number or e.part
        entries += some
    prints, lengths = [], []
    for i, f in enumerate(files, 1):
        progress(f"Listening to part {i} of {len(files)}")
        pr = fingerprint.index(str(f), stop)
        if stop():
            raise EpisodeError("Stopped")
        said = file_tags(str(f))["length_ms"] / 1000
        if said and pr.seconds < said * .97 - 2:
            raise EpisodeError(f"{f.name} is incomplete: {pr.seconds / 60:.0f} of {said / 60:.0f} minutes. "
                               "Download it again")
        prints.append(pr)
        lengths.append(pr.seconds)
    starts = [sum(lengths[:i]) for i in range(len(lengths))]
    refused = []

    def ask(lo: float, hi: float) -> list[Heard]:
        out = []
        for f, a, n in zip(files, starts, lengths):
            x, y = max(0.0, lo - a), min(n, hi - a)
            if y - x < 12 or refused:
                continue
            try:
                for h in audd.listen(str(f), x, y):
                    out.append(Heard(h.start_s + a, h.end_s + a, h.begin_s + a, h.artist, h.title, h.score))
            except AuddError as e:      # the show is still usable, with estimates
                refused.append(str(e))
                warn(str(e))
        return out
    if audd:
        audd.stop, audd.progress = stop, progress
    ms = match(entries, fingerprint.join(prints), library, starts, stop,
               lambda a, b: progress(f"Looking for song {a} of {b}"), ask=ask if audd else None) if entries else []
    if stop():
        raise EpisodeError("Stopped")
    return [{"file": str(f), "seconds": s, "tracks": t} for f, s, t in zip(files, lengths, _by_part(ms, starts))]


def prepare(show: Show, ep: Episode, s: Settings, library: Library, progress: Callable[[str], None] = lambda t: None,
            stop: Callable[[], bool] = lambda: False, audd: Optional[Audd] = None) -> Show:
    """Copies the episode, finds its songs and writes the cue files.  Returns the show with the new episode."""
    work = data_dir() / "shows-work" / show.id
    base = target_folder(s) / file_name(show.name)
    folder = base / f"{datetime.now():%Y-%m-%d %H%M%S}"
    complete = False
    try:
        key = ep.key
        if ep.archive:
            progress("Unpacking")
            ep = unpack(ep, work)
        warnings: list[str] = []
        parts = analyse(ep.files, ep.texts, library, progress, stop, audd, warnings.append)
        progress("Saving")
        folder.mkdir(parents=True)
        out = Show(**asdict(show))
        out.parts, out.warning = parts, " ".join(warnings)
        for i, (p, f) in enumerate(zip(parts, ep.files), 1):
            dst = folder / (file_name(show.name) + (f" - Part {i}" if len(parts) > 1 else "") + f.suffix.lower())
            shutil.copyfile(f, dst)
            if dst.stat().st_size != f.stat().st_size:
                raise EpisodeError("The copy of the show is incomplete. Is the disk full?")
            p["file"] = str(dst)
        write_cues(out.name, parts)
        _publish(out, base)
        complete = True
        out.episode, out.label, out.prepared = key, ep.label, f"{datetime.now():%Y-%m-%d %H:%M}"
        # the episode before stays, because it may be on the air.  Older ones were made by AutoMarker and go
        out.folders = [*show.folders, str(folder)]
        for old in map(Path, out.folders[:-2]):
            if old.parent == base and re.fullmatch(r"\d{4}-\d\d-\d\d \d{6}", old.name):
                shutil.rmtree(old, ignore_errors=True)
        out.folders = [f for f in out.folders[:-2] if Path(f).exists()] + out.folders[-2:]
        return out
    except OSError as e:
        raise EpisodeError(f"The episode could not be prepared: {e.strerror or e} {e.filename or ''}".strip()) from e
    except cuefile.CueError as e:
        raise EpisodeError(str(e)) from e
    finally:
        shutil.rmtree(work, ignore_errors=True)
        if not complete:
            shutil.rmtree(folder, ignore_errors=True)


def summary(show: Show) -> str:
    tracks = [t for p in show.parts for t in p["tracks"]]
    if not show.prepared:
        return ""
    if not tracks:
        return "No track list"
    n = {}
    for t in tracks:
        kind = "rough guesses" if ROUGH in t["note"] else t["status"]
        n[kind] = n.get(kind, 0) + 1
    return ", ".join(f"{v} {k}" for k, v in sorted(n.items(), key=lambda kv: (kv[0] == LEFT_OUT, -kv[1])))
