"""Reads and writes RadioBOSS's own track database (tracks.db).

This is the store RadioBOSS's Track Tool - itself a separate process - writes to while
RadioBOSS is running.  Only marker columns are ever changed on populated rows.
Every read opens a fresh connection, so a read-back never sees this process's own cache.
"""
from __future__ import annotations

import re
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Callable, Iterable, Optional

from ...markers import MARKERS, normalise_raw, to_db
from ..base import ConflictError, Store, StoreError, TrackRef, TrackRow, UnsupportedStorage, path_key

SUPPORTED_SCHEMA = 12     # RadioBOSS 7.2.5.0
REQUIRED = {"track_id", "fn", "valid", *(m.column for m in MARKERS.values())}

# What RadioBOSS 7.2.5 stores in the other columns when Track Tool first saves a track.
ROW_DEFAULTS = {
    "bpm": "", "rating": 0, "gender": 0, "language": "", "lastplayed": "", "playcount": 0,
    "level": 0.0, "identifier": "", "disablesong": 0, "startdate": "", "enddate": "",
    "voiceins": "-1", "voiceinsparams": "", "field1": "", "field2": "", "field3": "",
    "field4": "", "field5": "", "dateadded": "", "tagslist": "", "lastplayedhistory": "",
    "daypart": "",
}


class RadioBossStore(Store):
    snapshot_ext = ".db"

    def __init__(self, path: Path, busy_timeout: float = 5.0):
        self.path = Path(path)
        self.busy_timeout = busy_timeout

    # -- connections ------------------------------------------------------
    def _uri(self, mode: str) -> str:
        return self.path.resolve().as_uri() + f"?mode={mode}"

    def _connect(self, mode: str) -> sqlite3.Connection:
        try:
            con = sqlite3.connect(self._uri(mode), uri=True, timeout=self.busy_timeout,
                                  isolation_level=None)
            con.row_factory = sqlite3.Row
            return con
        except sqlite3.Error as e:
            raise StoreError(f"Cannot open {self.path}: {e}") from e

    # -- health -----------------------------------------------------------
    def check_schema(self) -> None:
        """Raise unless the database looks exactly like the one this code was verified with."""
        if not self.path.is_file():
            raise StoreError(f"RadioBOSS database not found: {self.path}")
        try:
            with closing(self._connect("ro")) as con:
                cols = {r["name"] for r in con.execute("PRAGMA table_info(tracks2)")}
                tags = {r["name"] for r in con.execute("PRAGMA table_info(taginfo)")}
                row = con.execute("SELECT ver FROM version").fetchone()
        except sqlite3.Error as e:
            raise StoreError(f"Cannot read the RadioBOSS database: {e}") from e
        missing = REQUIRED - cols
        if missing or "length" not in tags:
            raise UnsupportedStorage("This RadioBOSS database has an unknown layout (missing: "
                                     + ", ".join(sorted(missing) or ["taginfo.length"]) + ")")
        if row is None or row["ver"] != SUPPORTED_SCHEMA:
            raise UnsupportedStorage(
                f"RadioBOSS database version {row['ver'] if row else '?'} has not been verified "
                f"with this application (expected {SUPPORTED_SCHEMA})")

    def can_write(self) -> tuple[bool, str]:
        """Take and release a real write lock without changing anything."""
        try:
            with closing(self._connect("rw")) as con:
                con.execute("BEGIN IMMEDIATE")
                con.execute("ROLLBACK")
            return True, "Write lock obtained"
        except (sqlite3.Error, StoreError) as e:
            return False, str(e)

    def counts(self) -> dict[str, int]:
        with closing(self._connect("ro")) as con:
            return {"tracks": con.execute("SELECT count(*) FROM tracks2").fetchone()[0],
                    "libraries": con.execute("SELECT count(*) FROM libraries").fetchone()[0]}

    def available(self) -> bool:
        return self.path.is_file()

    def change_token(self) -> tuple:
        """Cheap value that changes when RadioBOSS or anyone else writes to the database."""
        out = []
        for suffix in ("", "-wal"):
            try:
                st = Path(str(self.path) + suffix).stat()
                out += [st.st_size, st.st_mtime_ns]
            except OSError:
                out += [0, 0]
        return tuple(out)

    # -- reading ----------------------------------------------------------
    _SELECT = ("SELECT T.track_id, T.fn, T.bpm, T.identifier, "
               + ", ".join(f"T.{m.column}" for m in MARKERS.values())
               + ", I.title, I.artist, I.album, I.genre, I.length "
                 "FROM tracks2 T LEFT JOIN taginfo I ON I.track_id = T.track_id")

    def _merge(self, rows: Iterable[sqlite3.Row]) -> dict[str, TrackRow]:
        out: dict[str, TrackRow] = {}
        for r in rows:
            key = path_key(r["fn"])
            t = out.setdefault(key, TrackRow(key))
            tid = r["track_id"]
            t.rows[tid] = r["fn"]
            t.raw[tid] = {k: normalise_raw(r[m.column]) for k, m in MARKERS.items()}
            t.length_ms = max(t.length_ms, int(r["length"] or 0))
            for name in ("title", "artist", "album", "genre", "bpm", "identifier"):
                if r[name] and not getattr(t, name):
                    setattr(t, name, str(r[name]))
        return out

    def read_all(self) -> dict[str, TrackRow]:
        try:
            with closing(self._connect("ro")) as con:
                return self._merge(con.execute(self._SELECT))
        except sqlite3.Error as e:
            raise StoreError(f"Reading the RadioBOSS library failed: {e}") from e

    def _ids(self, con: sqlite3.Connection, path: str) -> list[int]:
        key = path_key(path)
        direct = [r[0] for r in con.execute("SELECT track_id FROM tracks2 WHERE fn = ?", (key,))]
        # aliases: the same path with a doubled backslash after the drive ("z:\\\\artist")
        alias = re.sub(r"^([a-z]:)\\", r"\1\\\\", key)
        direct += [r[0] for r in con.execute(
            "SELECT track_id FROM tracks2 WHERE fn = ? AND fn <> ?", (alias, key))]
        return direct

    def read_track(self, path: str) -> Optional[TrackRow]:
        """Independent read of one file through a brand-new connection."""
        try:
            with closing(self._connect("ro")) as con:
                ids = self._ids(con, path)
                if not ids:
                    return None
                marks = ",".join("?" * len(ids))
                rows = con.execute(f"{self._SELECT} WHERE T.track_id IN ({marks})", ids).fetchall()
            return next(iter(self._merge(rows).values()), None)
        except sqlite3.Error as e:
            raise StoreError(f"Reading markers failed: {e}") from e

    def other_paths(self, on_error: Callable[[str], None]) -> list[str]:
        """Files in RadioBOSS's music libraries."""
        out: list[str] = []
        with closing(self._connect("ro")) as con:
            for r in con.execute("SELECT id, name FROM libraries").fetchall():
                try:
                    out += [x[0] for x in con.execute(f"SELECT fn FROM library_{int(r['id'])}")]
                except sqlite3.Error as e:
                    on_error(f"Music library “{r['name']}” could not be read: {e}")
        return out

    # -- writing ----------------------------------------------------------
    def write_markers(self, path: str, changes: dict[str, int], expected: Optional[dict] = None,
                      ref: TrackRef = TrackRef()) -> None:
        """Write raw marker values for every row of this file, in one transaction."""
        if not changes:
            return
        bad = set(changes) - set(MARKERS)
        if bad:
            raise ValueError(f"Unknown markers: {bad}")
        try:
            with closing(self._connect("rw")) as con:
                con.execute("BEGIN IMMEDIATE")
                try:
                    ids = self._ids(con, path)
                    if expected is not None and set(expected) != set(ids):
                        raise ConflictError("The track's database rows changed while it was analysed")
                    if not ids:
                        cur = con.execute("INSERT INTO tracks2 (fn) VALUES (?)", (path_key(path),))
                        ids = [cur.lastrowid]
                    for tid in ids:
                        self._write_row(con, tid, changes, (expected or {}).get(tid))
                    con.execute("COMMIT")
                except BaseException:
                    if con.in_transaction:
                        con.execute("ROLLBACK")
                    raise
        except sqlite3.Error as e:
            raise StoreError(f"RadioBOSS database error: {e}") from e

    @staticmethod
    def _write_row(con: sqlite3.Connection, tid: int, changes: dict[str, int],
                   expected: Optional[dict[str, int]]) -> None:
        row = con.execute("SELECT * FROM tracks2 WHERE track_id = ?", (tid,)).fetchone()
        current = {k: normalise_raw(row[m.column]) for k, m in MARKERS.items()}
        if expected is not None and current != expected:
            raise ConflictError("The markers were edited in RadioBOSS while the track was analysed")
        values = {MARKERS[k].column: to_db(k, v) for k, v in changes.items()}
        if not row["valid"]:
            # Never populated by RadioBOSS: complete the row exactly as Track Tool would.
            for k, m in MARKERS.items():
                if row[m.column] is None:
                    values.setdefault(m.column, to_db(k, -1))
            for col, default in ROW_DEFAULTS.items():
                if col in row.keys() and row[col] is None:
                    values[col] = default
            values["valid"] = 1
        sets = ", ".join(f"{c} = ?" for c in values)
        cur = con.execute(f"UPDATE tracks2 SET {sets} WHERE track_id = ?", (*values.values(), tid))
        if cur.rowcount != 1:
            raise StoreError("RadioBOSS database did not accept the update")

    # -- backup -----------------------------------------------------------
    def snapshot(self, destination: Path) -> Path:
        """Consistent copy of the whole database, safe while RadioBOSS is running."""
        destination.parent.mkdir(parents=True, exist_ok=True)
        try:
            with closing(self._connect("ro")) as src, closing(sqlite3.connect(destination)) as dst:
                src.backup(dst)
                ok = dst.execute("PRAGMA integrity_check").fetchone()[0]
        except sqlite3.Error as e:
            raise StoreError(f"Backup failed: {e}") from e
        if ok != "ok":
            raise StoreError(f"Backup copy failed its integrity check: {ok}")
        return destination
