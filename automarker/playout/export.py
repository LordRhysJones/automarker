"""Tools that take markers from a file: Myriad, PlayIt Live (CSV), StationPlaylist, and a plain CSV for anything else.

The markers are first kept in a small database of AutoMarker's own, where they can be checked and edited like
any others.  Export writes them to a file in the tool's own format and reads that file back.  Whether the tool
then imported it is something AutoMarker cannot know, and it never claims to.
"""
from __future__ import annotations

import csv
import io
import json
import os
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from ..config import data_dir
from ..markers import MARKER_KEYS, MARKERS
from .base import (ConflictError, ConnectionState, Diagnostic, Field, PlayoutService, Store, StoreError, ToolInfo,
                   TrackRef, TrackRow, UnsupportedStorage, path_key)
from .cues import from_raw, to_raw

Pos = dict[str, Optional[int]]


@dataclass
class Item:
    """One line of the list the user exported from the playout tool."""
    path: str                                   # "" = no audio file found for it
    values: dict[str, str]                      # every column as it was
    length_ms: int = 0
    title: str = ""
    artist: str = ""
    album: str = ""
    genre: str = ""
    kind: str = ""
    pos: Pos = field(default_factory=dict)      # markers the list already contains


# -- reading lists -----------------------------------------------------------------------------
def head(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def parse_time(text: str, ms: bool = False) -> Optional[int]:
    """"1.5", "3:45.12", "00:03:45.987" -> ms.  None = empty or not a time."""
    text = (text or "").strip().replace(",", ".")
    if not re.fullmatch(r"(\d+:)?(\d*:)?\d*\.?\d*", text) or not re.search(r"\d", text):
        return None
    parts = text.split(":")
    total = 0.0
    for p in parts:
        total = total * 60 + float(p or 0)
    return round(total if ms and len(parts) == 1 else total * 1000)


def read_list(path: str) -> tuple[list[str], list[dict[str, str]]]:
    """Any CSV or TSV: comma, semicolon or tab; UTF-8, UTF-16 or Windows text."""
    try:
        data = Path(path).read_bytes()
    except OSError as e:
        raise StoreError(f"{path} cannot be read: {e.strerror}") from e
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        text = data.decode("utf-16", "replace")
    else:
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = data.decode("cp1252", "replace")
    first = text.lstrip("\r\n").split("\n", 1)[0]
    sep = max(",;\t", key=first.count)
    csv.field_size_limit(10_000_000)
    rows = [r for r in csv.reader(io.StringIO(text.lstrip("\r\n"), newline=""), delimiter=sep) if any(r)]
    if len(rows) < 1 or len(rows[0]) < 2:
        raise UnsupportedStorage(f"{path} is not a list with columns")
    names = [n.strip() for n in rows[0]]
    return names, [dict(zip(names, r + [""] * (len(names) - len(r)))) for r in rows[1:]]


def write_list(names: list[str], rows: list[dict[str, str]], sep: str) -> bytes:
    out = io.StringIO(newline="")
    w = csv.writer(out, delimiter=sep, lineterminator="\r\n")
    w.writerow(names)
    w.writerows([r.get(n, "") for n in names] for r in rows)
    return b"\xef\xbb\xbf" + out.getvalue().encode("utf-8")


class FileFinder:
    """Finds the audio file for a name without a folder, in the user's music folders."""

    def __init__(self, folders: list[str]):
        self.folders = folders
        self.names: Optional[dict[str, list[str]]] = None

    def find(self, name: str) -> str:
        if not name:
            return ""
        if re.match(r"([a-zA-Z]:|\\)\\", name.replace("/", "\\")):
            return name
        if self.names is None:
            from ..library import scan_folder
            self.names = {}
            for f in self.folders:
                for p in scan_folder(f):
                    self.names.setdefault(path_key(os.path.basename(p)), []).append(p)
        hits = self.names.get(path_key(os.path.basename(name.replace("/", "\\"))), [])
        return hits[0] if len(hits) == 1 else ""        # two files with one name: do not guess


# -- the formats ----------------------------------------------------------------------------------
class Format:
    """How one tool writes and reads lists."""
    needs_source = False

    def load(self, path: str, finder: FileFinder) -> tuple[list[str], list[Item]]:
        raise NotImplementedError

    def render(self, names: list[str], tracks: list[tuple[str, int, str, str, Pos, Pos, Optional[Item]]],
               options) -> bytes:
        """tracks: (path, length, title, artist, positions, positions in the source list, source line)"""
        raise NotImplementedError

    def reread(self, data: bytes) -> list[Pos]:
        """The markers as they stand in a finished file, in the same order."""
        raise NotImplementedError


class Myriad(Format):
    """List for the "Update Media Item" wizard of Myriad Playout 6.  Column names from Broadcast Radio's help pages;
    a header that ends in "ms" means milliseconds."""
    needs_source = True
    IDS = ("mediaid", "cartnumber", "cart", "cutid", "cut", "id")
    REFS = ("externalref", "externalreference", "extref", "reference")
    FILES = ("filename", "file", "filepath", "fullpath", "path", "audiofile", "audiofilename")
    TIMES = {"start": ("audiostart", "mediastart", "overallstart", "starttime", "trimstart"),
             "end": ("audioend", "mediaend", "overallend", "endtime", "trimend"),
             "intro": ("introend", "intro"), "mix": ("extro", "extrostart"), "hookin": ("hookstart",), "hookout": ("hookend",)}
    OUT = {"start": "AudioStartms", "end": "AudioEndms", "intro": "IntroEndms", "mix": "Extroms",
           "hookin": "HookStartms", "hookout": "HookEndms"}

    def load(self, path, finder):
        names, rows = read_list(path)
        by = {head(n): n for n in names}

        def col(options):
            return next((by[o] for o in options if o in by), None)
        ident, ref, file = col(self.IDS), col(self.REFS), col(self.FILES)
        if not ident and not ref:
            raise UnsupportedStorage("The list has no Media ID or External Reference column. Its columns are: "
                                     + ", ".join(names))
        if not file:
            raise UnsupportedStorage("The list has no column with the audio file names. Its columns are: "
                                     + ", ".join(names))
        relative = col(("relativetimes", "relativetimings", "timingsarerelative"))
        items = []
        for r in rows:
            pos: Pos = {}
            for key, options in self.TIMES.items():
                for o in options:
                    name = by.get(o + "ms") or by.get(o)
                    if name:
                        pos[key] = parse_time(r[name], head(name).endswith("ms")) or None
                        break
            if relative and r[relative].strip().lower() in ("1", "true", "yes", "y", "-1") and pos.get("start"):
                for k in ("intro", "mix", "hookin", "hookout"):
                    if pos.get(k) is not None:
                        pos[k] += pos["start"]

            def text(*options):
                n = col(options)
                return r[n].strip() if n else ""
            audio = finder.find(r[file].strip())
            length = parse_time(text("totallengthms"), True) or parse_time(text("totallength", "filelength")) or 0
            if audio and not length:        # needed to tell whether End or Extro are really set
                from ..library import file_tags
                length = file_tags(audio)["length_ms"]
            items.append(Item(audio, {
                "MediaId": r[ident].strip() if ident else "", "ExternalRef": r[ref].strip() if ref else ""},
                length, text("itemtitle", "title", "songtitle"), text("artist", "artists", "artist1", "artistname"),
                text("album", "albumtitle"), text("genre"), pos=pos))
        return names, items

    def render(self, names, tracks, options):
        rows = []
        for _path, length, _t, _a, pos, old, item in tracks:
            r = {k: v for k, v in item.values.items() if v}
            for key, name in self.OUT.items():
                if pos.get(key) is not None:
                    r[name] = str(pos[key])
                elif old.get(key) is not None:      # Myriad clears a time with 0; an empty cell leaves it alone
                    r[name] = str(length) if key == "end" else "0"
            rows.append(r)
        ids = [n for n in ("MediaId", "ExternalRef") if any(r.get(n) for r in rows)]
        return write_list(ids + [n for n in self.OUT.values() if any(n in r for r in rows)], rows, "\t")

    def reread(self, data):
        text = data.decode("utf-8-sig")
        return [{k: int(r[n]) if r.get(n) not in (None, "", "0") else None for k, n in self.OUT.items()}
                for r in csv.DictReader(io.StringIO(text, newline=""), delimiter="\t")]


class PlayItCsv(Format):
    """The list PlayIt Live's Manage Tracks window exports, with new cue points and everything else as it was.
    Decimal seconds.  Intro is a length that starts at Cue In; Cue Out is where the next track begins."""
    needs_source = True
    COLUMNS = {"start": "Cue In", "intro": "Intro", "mix": "Cue Out", "hookin": "Hook Start", "hookout": "Hook End"}

    def load(self, path, finder):
        names, rows = read_list(path)
        by = {head(n): n for n in names}
        length = by.get("duration") or by.get("durationseconds")
        if "path" not in by or not length:
            raise UnsupportedStorage("The list needs the columns Path and Duration. Its columns are: " + ", ".join(names))
        items = []
        for r in rows:
            n = parse_time(r[length]) or 0
            pos: Pos = {k: parse_time(r[by[head(c)]]) if head(c) in by else None for k, c in self.COLUMNS.items()}
            pos = {k: v or None for k, v in pos.items()}
            if pos["intro"] is not None:
                pos["intro"] += pos["start"] or 0
            if pos["mix"] is not None and n and pos["mix"] >= n:
                pos["mix"] = None

            def text(name):
                return r[by[name]].strip() if name in by else ""
            items.append(Item(text("path"), r, n, text("title"), text("artist"), text("album"), text("genre"),
                              text("type"), pos))
        return names, items

    def render(self, names, tracks, options):
        by = {head(n): n for n in names}
        names = list(names)
        for c in self.COLUMNS.values():
            if head(c) not in by:
                by[head(c)] = c
                names.append(c)
        rows = []
        for _path, _length, _t, _a, pos, _old, item in tracks:
            r = dict(item.values)
            for key, c in self.COLUMNS.items():
                v = pos.get(key)
                if key == "intro" and v is not None:
                    v -= pos.get("start") or 0
                r[by[head(c)]] = f"{v / 1000:.3f}" if v is not None else "0" if key == "start" else ""
            rows.append(r)
        return write_list(names, rows, ",")

    def reread(self, data):
        out = []
        for r in csv.DictReader(io.StringIO(data.decode("utf-8-sig"), newline="")):
            by = {head(n): v for n, v in r.items()}
            p = {k: parse_time(by[head(c)]) for k, c in self.COLUMNS.items()}
            p["start"] = p["start"] or None
            if p["intro"] is not None:
                p["intro"] += p["start"] or 0
            out.append(p)
        return out


class TrackToolCommands(Format):
    """A command file for StationPlaylist's Track Tool.  StationPlaylist keeps cue points inside the audio files;
    AutoMarker never changes those, so the user lets StationPlaylist's own program do it."""
    NAMES = {"start": "Cue", "mix": "Segue", "intro": "Intro"}

    def render(self, names, tracks, options):
        tool = options("tracktool")
        lines = ["@echo off", "chcp 65001 >nul", "rem Cue points calculated by AutoMarker.",
                 "rem This lets StationPlaylist's Track Tool store them in the tags of the audio files.",
                 f'set "TT={self._quote(tool)}"',
                 'if not exist "%TT%" (echo Track Tool was not found: "%TT%"& pause& exit /b 1)']
        for path, length, _t, _a, pos, _old, _item in tracks:
            # Segue is the moment the next track starts.  Intro is a length that starts at Cue.
            values = {"Cue": pos.get("start") or 0, "Segue": pos.get("mix") if pos.get("mix") is not None
                      else pos.get("end") if pos.get("end") is not None else length}
            if pos.get("intro") is not None:
                values["Intro"] = pos["intro"] - values["Cue"]
            lines.append(f'start "" /wait "%TT%" /f "{self._quote(path)}" '
                         + " ".join(f'/settag "{n}={v}"' for n, v in values.items()))
        return ("\r\n".join([*lines, "echo Finished.", "pause"]) + "\r\n").encode("utf-8")

    @staticmethod
    def _quote(text: str) -> str:
        if '"' in text or "\n" in text or "\r" in text:
            raise StoreError(f"This file name cannot be used in a command file: {text}")
        return text.replace("%", "%%")

    def reread(self, data):
        out = []
        for line in data.decode("utf-8").splitlines():
            if line.startswith("start "):
                v = {n: int(x) for n, x in re.findall(r'/settag "(\w+)=(\d+)"', line)}
                out.append({"start": v["Cue"] or None, "mix": v["Segue"],
                            "intro": v["Intro"] + v["Cue"] if "Intro" in v else None})
        return out


class PlainCsv(Format):
    """Every marker in seconds from the start of the file, for any other program."""

    def render(self, names, tracks, options):
        rows = []
        for path, length, title, artist, pos, _old, _item in tracks:
            r = {"Path": path, "Artist": artist, "Title": title, "Duration": f"{length / 1000:.3f}"}
            r |= {MARKERS[k].label: f"{v / 1000:.3f}" for k, v in pos.items() if v is not None}
            rows.append(r)
        return write_list(["Path", "Artist", "Title", "Duration", *(m.label for m in MARKERS.values())], rows, ",")

    def reread(self, data):
        return [{k: parse_time(r[m.label]) for k, m in MARKERS.items()}
                for r in csv.DictReader(io.StringIO(data.decode("utf-8-sig"), newline=""))]


# -- markers waiting for export -----------------------------------------------------------------------
class PreparedStore(Store):
    snapshot_ext = ".db"

    def __init__(self, path: Path, items: list[Item] = (), names: list[str] = ()):
        self.path, self.names = Path(path), list(names)
        self.items = {path_key(i.path): i for i in items if i.path}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with closing(self._connect()) as con:
                con.execute("CREATE TABLE IF NOT EXISTS prepared (key TEXT PRIMARY KEY, path TEXT, length_ms INTEGER, "
                            "title TEXT, artist TEXT, markers TEXT, before TEXT)")
        except sqlite3.Error as e:
            raise StoreError(f"{self.path} cannot be used: {e}") from e

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.path, isolation_level=None, timeout=10)
        con.row_factory = sqlite3.Row
        return con

    def available(self) -> bool:
        return self.path.is_file()

    def can_write(self) -> tuple[bool, str]:
        try:
            with closing(self._connect()) as con:
                con.execute("BEGIN IMMEDIATE")
                con.execute("ROLLBACK")
            return True, f"Markers are collected in {self.path}"
        except sqlite3.Error as e:
            return False, str(e)

    def _merge(self, key: str, r: Optional[sqlite3.Row]) -> Optional[TrackRow]:
        item = self.items.get(key)
        if r is None and item is None:
            return None
        pos = dict(item.pos) if item else {}
        n = item.length_ms if item else 0
        if r is not None:
            before = json.loads(r["before"])
            # a list exported later may contain changes made by hand; those are newer than ours
            if (item is None or _same(item.pos, before) or _same(item.pos, json.loads(r["markers"]))) \
                    and (not n or abs(n - r["length_ms"]) <= 50):
                n = n or r["length_ms"]
                pos = json.loads(r["markers"])
        path = item.path if item else r["path"]
        kind = item.kind if item else ""
        return TrackRow(key, {0: path}, {0: to_raw(pos, n)}, n, item.title if item else r["title"],
                        item.artist if item else r["artist"], item.album if item else "", item.genre if item else "",
                        identifier="" if kind.lower() in ("", "song") else kind, native={0: json.dumps(pos)})

    def _rows(self) -> dict[str, sqlite3.Row]:
        try:
            with closing(self._connect()) as con:
                return {r["key"]: r for r in con.execute("SELECT * FROM prepared")}
        except sqlite3.Error as e:
            raise StoreError(f"The prepared markers cannot be read: {e}") from e

    def read_all(self) -> dict[str, TrackRow]:
        rows = self._rows()
        keys = self.items if self.items else rows
        return {k: self._merge(k, rows.get(k)) for k in keys}

    def read_track(self, path: str) -> Optional[TrackRow]:
        key = path_key(path)
        try:
            with closing(self._connect()) as con:
                r = con.execute("SELECT * FROM prepared WHERE key = ?", (key,)).fetchone()
        except sqlite3.Error as e:
            raise StoreError(f"The prepared markers cannot be read: {e}") from e
        return self._merge(key, r)

    def write_markers(self, path, changes, expected=None, ref=TrackRef()) -> None:
        key = path_key(path)
        try:
            with closing(self._connect()) as con:
                con.execute("BEGIN IMMEDIATE")
                try:
                    row = self._merge(key, con.execute("SELECT * FROM prepared WHERE key = ?", (key,)).fetchone())
                    if expected is not None and (row.raw if row else {}) != expected:
                        raise ConflictError("The prepared markers changed while the track was analysed")
                    n = (row.length_ms if row else 0) or ref.length_ms
                    if not n:
                        raise StoreError("The length of the track is unknown")
                    item = self.items.get(key)
                    # a list without lengths cannot place its own markers until now
                    have = {k: v for k, v in (row.positions() if row and row.length_ms else
                                              item.pos if item else {}).items() if v is not None}
                    pos = {**have, **from_raw(changes, n)}
                    con.execute("INSERT OR REPLACE INTO prepared VALUES (?,?,?,?,?,?,?)", (
                        key, path, n, item.title if item else ref.title, item.artist if item else ref.artist,
                        json.dumps({k: pos.get(k) for k in MARKER_KEYS}), json.dumps(item.pos if item else {})))
                    con.execute("COMMIT")
                except BaseException:
                    if con.in_transaction:
                        con.execute("ROLLBACK")
                    raise
        except sqlite3.Error as e:
            raise StoreError(f"The prepared markers cannot be saved: {e}") from e

    def waiting(self) -> list[tuple[str, int, str, str, Pos, Pos, Optional[Item]]]:
        """Tracks whose prepared markers differ from what the tool had."""
        out = []
        for key, r in self._rows().items():
            item = self.items.get(key)
            row = self._merge(key, r) if item or not self.items else None
            if row is None or json.loads(row.native[0]) != json.loads(r["markers"]):
                continue
            pos = json.loads(r["markers"])
            if _same(pos, item.pos if item else {}):
                continue
            out.append((item.path if item else r["path"], row.length_ms, row.title, row.artist, pos,
                        item.pos if item else {}, item))
        return sorted(out, key=lambda t: (t[3].lower(), t[2].lower(), t[0]))

    def snapshot(self, destination: Path) -> Path:
        destination.parent.mkdir(parents=True, exist_ok=True)
        try:
            with closing(self._connect()) as src, closing(sqlite3.connect(destination)) as dst:
                src.backup(dst)
        except sqlite3.Error as e:
            raise StoreError(f"Backup failed: {e}") from e
        return destination


def _same(a: Pos, b: Pos) -> bool:
    return all(abs((a.get(k) or 0) - (b.get(k) or 0)) <= 1 for k in MARKER_KEYS)


class ExportService(PlayoutService):
    format: type[Format]

    def _connect(self, diag):
        names, items = [], []
        folders = self.settings.folders
        if self.format.needs_source:
            source = self.option("source")
            if not source:
                return ConnectionState.DISCONNECTED, f"Choose the track list you exported from {self.info.name}"
            try:
                names, items = self.format().load(source, FileFinder(folders))
            except StoreError as e:
                diag.append(Diagnostic("Track list", False, str(e)))
                return ConnectionState.ERROR, str(e)
            found = [i for i in items if i.path]
            diag.append(Diagnostic("Track list", True, f"{source}, {len(items)} tracks"))
            diag.append(Diagnostic("Columns", None, ", ".join(names)))
            if len(found) < len(items):
                diag.append(Diagnostic("Audio files", bool(found), f"{len(items) - len(found)} lines have no folder in "
                            "their file name, and no or several files with that name are in your music folders"))
            if not found:
                return ConnectionState.ERROR, ("The audio files in the list were not found. Add their folder under "
                                               "Settings > Music library")
        elif not folders:
            return ConnectionState.DISCONNECTED, "Add your music folders (Settings > Music library)"
        try:
            store = PreparedStore(data_dir() / "prepared" / f"{self.info.id}.db", items, names)
        except StoreError as e:
            return ConnectionState.ERROR, str(e)
        n = len(store.waiting())
        return self._open(store, diag, f"{n} track(s) are ready to export")

    def export(self, path: str) -> int:
        """Write the file, read it back and compare every marker.  Returns the number of tracks."""
        store: PreparedStore = self.require_store()
        fmt, tracks = self.format(), store.waiting()
        if not tracks:
            raise StoreError("There is nothing to export yet. Analyse and mark some tracks first")
        data = fmt.render(store.names, tracks, self.option)
        target = Path(path)
        tmp = target.with_name(target.name + ".tmp")
        try:
            tmp.write_bytes(data)
            seen = fmt.reread(tmp.read_bytes())
            good = len(seen) == len(tracks) and all(self._agrees(p, t) for p, t in zip(seen, tracks))
            if good:
                tmp.replace(target)
        except OSError as e:
            raise StoreError(f"{target} cannot be written: {e.strerror}") from e
        finally:
            tmp.unlink(missing_ok=True)
        if not good:
            raise StoreError("The file did not contain the same markers when it was read back, so it was not kept. "
                             "Please report this")
        return len(tracks)

    def _agrees(self, seen: Pos, track) -> bool:
        length, pos, old = track[1], track[4], track[5]
        for k in self.info.markers:
            want, have = pos.get(k), seen.get(k)
            if want is None and have is not None:
                # written out because the tool needs a value, or to replace an earlier one
                want = length if k == "end" and old.get(k) is not None else \
                    (pos.get("end") or length) if k == "mix" else None
            if (want or 0) != (have or 0) and abs((want or 0) - (have or 0)) > 1:
                return False
        return True


SOURCE = Field("source", "Exported track list", "file")


class MyriadService(ExportService):
    format = Myriad
    info = ToolInfo(
        "myriad", "Myriad Playout", tuple(Myriad.OUT), exports=True, fields=(SOURCE,), sets_own=True,
        export_name="AutoMarker for Myriad.tsv", export_filter="Tab separated list (*.tsv)", known_only=True,
        how="Myriad does not let other programs write its timings directly. Export your Media Library from Myriad as CSV, "
            "with Media ID and file name, and choose that file below. AutoMarker then creates a list for Myriad's own "
            "update wizard.",
        after="In Myriad Playout 6.8.2 or newer, open the Update Media wizard from the View menu and choose the exported "
              "list. AutoMarker's Mix becomes Myriad's Extro.")


class PlayItCsvService(ExportService):
    format = PlayItCsv
    info = ToolInfo(
        "playitlive_csv", "PlayIt Live (CSV file)", tuple(PlayItCsv.COLUMNS), exports=True, fields=(SOURCE,),
        sets_own=True, export_name="AutoMarker for PlayIt Live.csv", export_filter="CSV (*.csv)", known_only=True,
        how="In PlayIt Live's Manage Tracks window use Export to CSV, and choose that file below. AutoMarker creates the "
            "same list with new cue points.",
        after="Back up PlayIt Live first. Then use Add New Tracks > From a CSV Import File and choose “Replace any "
              "tracks with the same file path”.")


class StationPlaylistService(ExportService):
    format = TrackToolCommands
    info = ToolInfo(
        "stationplaylist", "StationPlaylist", tuple(TrackToolCommands.NAMES), exports=True, uses_folders=True,
        export_name="AutoMarker for StationPlaylist.cmd", export_filter="Command file (*.cmd)",
        fields=(Field("tracktool", "Track Tool program", "file",
                      r"C:\Program Files (x86)\StationPlaylist\TrackTool.exe"),),
        how="StationPlaylist keeps cue points inside the audio files, which AutoMarker never changes. It creates a command "
            "file instead that lets StationPlaylist's own Track Tool store them.",
        after="Back up your music, close StationPlaylist Studio and run the exported file. Track Tool then changes the "
              "tags of those audio files.")


class CsvService(ExportService):
    format = PlainCsv
    info = ToolInfo(
        "csv", "Other (CSV file)", MARKER_KEYS, exports=True, uses_folders=True, hook_limit_ms=0,
        export_name="AutoMarker markers.csv", export_filter="CSV (*.csv)",
        how="For any other program: AutoMarker analyses your music folders and writes a list with all markers in seconds "
            "from the start of each file.")
