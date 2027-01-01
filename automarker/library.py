"""Builds the list of tracks from the playout tool and any extra folders."""
from __future__ import annotations

import os
from typing import Callable, Optional

from .config import Settings
from .db import Database
from .playout.base import PlayoutService, TrackRow, path_key

AUDIO = {".mp3", ".mp2", ".flac", ".wav", ".aac", ".m4a", ".mp4", ".ogg", ".oga", ".opus", ".wma",
         ".aif", ".aiff", ".ape", ".wv", ".mpc"}


def exclusion(key: str, length_ms: int, identifier: str, s: Settings, tool: str = "RadioBOSS") -> str:
    """Why this file is not treated as a music track ('' = eligible)."""
    folder = os.path.dirname(key)       # folders only: "Jingle Bell Rock" is a song
    for word in s.exclude_words:
        w = word.strip().lower()
        if w and w in folder:
            return f"Folder name contains “{word.strip()}”"
    if identifier and identifier.lower() not in ("music", "general"):
        return f"{tool} file type is “{identifier}”"
    if length_ms and length_ms < s.min_duration_s * 1000:
        return f"Shorter than {s.min_duration_s} s (jingle, sweeper or effect)"
    if length_ms > s.max_duration_s * 1000:
        return f"Longer than {s.max_duration_s // 60} min (show or continuous mix)"
    if os.path.splitext(key)[1] not in AUDIO:
        return "Not a supported audio file"
    return ""


def scan_folder(folder: str, stop: Callable[[], bool] = lambda: False,
                on_error: Callable[[str], None] = lambda m: None):
    for root, dirs, files in os.walk(folder, onerror=lambda e: on_error(f"Cannot read {e.filename}: {e.strerror}")):
        if stop():
            return
        dirs.sort()
        for name in sorted(files):
            if os.path.splitext(name)[1].lower() in AUDIO and not name.startswith("._"):
                yield os.path.join(root, name)


def file_tags(path: str) -> dict:
    """Title, artist ... for files the playout tool has not seen yet.  Read-only."""
    out = {"title": "", "artist": "", "album": "", "genre": "", "length_ms": 0}
    try:
        import mutagen
        f = mutagen.File(path, easy=True)
        if f is not None:
            for name in ("title", "artist", "album", "genre"):
                v = (f.tags or {}).get(name)
                if v:
                    out[name] = ", ".join(map(str, v)) if isinstance(v, list) else str(v)
            out["length_ms"] = int((f.info.length or 0) * 1000)
    except Exception:       # damaged tags must not stop a scan; the analysis reports real damage
        pass
    return out


def refresh(service: PlayoutService, db: Database, s: Settings,
            progress: Callable[[int, str], None] = lambda n, what: None,
            stop: Callable[[], bool] = lambda: False, folders: bool = True) -> dict[str, TrackRow]:
    """Read the playout tool (and folders) into the application's library.  Returns the tool's rows."""
    store, info = service.require_store(), service.info
    rows = store.read_all()
    items: dict[str, dict] = {}

    def item(key: str, path: str, t: Optional[TrackRow], tags: dict) -> dict:
        length = t.length_ms if t and t.length_ms else tags.get("length_ms", 0)
        return {"key": key, "path": path, "title": (t and t.title) or tags.get("title", ""),
                "artist": (t and t.artist) or tags.get("artist", ""),
                "album": (t and t.album) or tags.get("album", ""),
                "genre": (t and t.genre) or tags.get("genre", ""), "bpm": t.bpm if t else "",
                "length_ms": length, "in_tool": 1 if t else 0,
                "excluded": f"Not in {info.name}'s library" if info.known_only and t is None else
                exclusion(key, length, t.identifier if t else "", s, info.name)}

    if s.include_known_tracks:
        for key, t in rows.items():
            items[key] = item(key, key if info.id == "radioboss" else t.rows[t.primary_id], t, {})
        progress(len(items), info.name)
    for p in store.other_paths(lambda m: db.event(m, "warning")):
        k = path_key(p)
        items.setdefault(k, item(k, k, rows.get(k), {}))
    known = {r["key"]: dict(r) for r in db.all("SELECT * FROM tracks")}
    for folder in s.folders if folders else []:
        if not os.path.isdir(folder):
            db.event(f"Folder is not available: {folder}", "warning")
            # a disconnected drive must not make its tracks disappear
            base = path_key(folder).rstrip("\\") + "\\"
            for k, old in known.items():
                if k.startswith(base) and k not in items:
                    items[k] = {n: old[n] for n in ("key", "path", "title", "artist", "album", "genre", "bpm",
                                                    "length_ms", "in_tool", "excluded")}
            continue
        for path in scan_folder(folder, stop, lambda m: db.event(m, "warning")):
            k = path_key(path)
            if k in items:
                items[k]["path"] = path
                continue
            old = known.get(k)
            tags = old if old and old["length_ms"] else file_tags(path)
            items[k] = item(k, path, rows.get(k), tags)
            if len(items) % 25 == 0:
                progress(len(items), folder)
    if stop():
        return rows
    db.sync_tracks(list(items.values()))
    progress(len(items), "done")
    return rows
