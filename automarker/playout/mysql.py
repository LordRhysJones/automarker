"""RadioDJ and SAM Broadcaster: cue points in a MySQL or MariaDB database."""
from __future__ import annotations

from contextlib import closing
from pathlib import Path
from typing import Iterable, Optional

import pymysql
from pymysql.constants import CLIENT
from pymysql.cursors import DictCursor

from .base import (ConflictError, ConnectionState, Diagnostic, Field, PlayoutService, Store, StoreError, ToolInfo,
                   TrackRef, TrackRow, UnsupportedStorage, path_key)
from .cues import RadioDJCues, SamCues, from_raw, to_raw

Errors = (pymysql.MySQLError, OSError, RuntimeError)     # RuntimeError: a login method that is not supported


def _reason(e: Exception) -> str:
    if "auth_gssapi" in str(e):     # MariaDB on Windows offers this after a wrong password
        return "Access denied. The user name or password is wrong"
    return str(e.args[1]) if len(e.args) > 1 else str(e)


class CueStore(Store):
    """One table whose rows hold a file path, a length and a cue text.  Only these columns are ever changed:
    the cue text and, for RadioDJ, the playing time that follows from it."""
    snapshot_ext = ".sql"
    tool = table = id_col = path_col = cue_col = ""
    columns: dict[str, str] = {}        # TrackRow field -> column
    cues = RadioDJCues

    def __init__(self, login: dict):
        self.login = login
        self.cue_chars = 0
        self.have: set[str] = set()

    # -- connection -------------------------------------------------------
    def _connect(self):
        try:
            return closing(pymysql.connect(**self.login, charset="utf8mb4", autocommit=True, connect_timeout=5,
                                           read_timeout=60, write_timeout=30, cursorclass=DictCursor,
                                           client_flag=CLIENT.FOUND_ROWS))
        except Errors as e:
            raise StoreError(f"The {self.tool} database cannot be reached: {_reason(e)}") from e

    def databases(self) -> list[str]:
        """Databases on the server that contain this tool's table."""
        with self._connect() as con, con.cursor() as c:
            c.execute("SELECT DISTINCT table_schema AS s FROM information_schema.columns "
                      "WHERE table_name = %s AND column_name = %s", (self.table, self.cue_col))
            return [r["s"] for r in c.fetchall()]

    def version(self) -> str:
        with self._connect() as con, con.cursor() as c:
            c.execute("SELECT VERSION() AS v")
            return c.fetchone()["v"]

    def check_schema(self) -> None:
        try:
            with self._connect() as con, con.cursor() as c:
                c.execute("SELECT column_name AS n, character_maximum_length AS size FROM information_schema.columns "
                          "WHERE table_schema = DATABASE() AND table_name = %s", (self.table,))
                found = {r["n"].lower(): r["size"] for r in c.fetchall()}
        except Errors as e:
            raise StoreError(f"Cannot read the {self.tool} database: {_reason(e)}") from e
        need = {self.id_col, self.path_col, self.cue_col, self.columns["length_ms"]}
        missing = sorted(n for n in need if n.lower() not in found)
        if missing:
            raise UnsupportedStorage(f"The database “{self.login['database']}” is not a {self.tool} database AutoMarker "
                                     f"knows: table “{self.table}” lacks {', '.join(missing)}")
        self.have = set(found)
        self.cue_chars = found[self.cue_col.lower()] or 0

    def can_write(self) -> tuple[bool, str]:
        """Runs an update that matches no row: it needs the permission but changes nothing."""
        try:
            with self._connect() as con, con.cursor() as c:
                c.execute(f"UPDATE `{self.table}` SET `{self.cue_col}` = `{self.cue_col}` WHERE 1 = 0")
            return True, "Allowed to update the track table"
        except (StoreError, *Errors) as e:
            return False, _reason(e)

    # -- reading ----------------------------------------------------------
    def _length(self, r: dict) -> int:
        raise NotImplementedError

    def _select(self) -> str:
        names = {"id": self.id_col, "path": self.path_col, "cue": self.cue_col, **self.columns}
        return ("SELECT " + ", ".join(f"`{c}` AS `{n}`" for n, c in names.items() if c.lower() in self.have)
                + f" FROM `{self.table}`")

    def _identifier(self, r: dict) -> str:
        return str(r.get("identifier") or "")

    def _merge(self, rows: Iterable[dict]) -> dict[str, TrackRow]:
        out: dict[str, TrackRow] = {}
        for r in rows:
            if not r["path"]:
                continue
            key, rid, n = path_key(r["path"]), r["id"], self._length(r)
            t = out.setdefault(key, TrackRow(key))
            if t.length_ms and n and n != t.length_ms:
                n = t.length_ms         # several entries for one file: one length for all of them
            t.length_ms = t.length_ms or n
            t.rows[rid], t.native[rid] = r["path"], r["cue"] or ""
            t.raw[rid] = to_raw(self.cues.decode(t.native[rid], n), n)
            for name in ("title", "artist", "album", "genre", "bpm"):
                if r.get(name) and not getattr(t, name):
                    setattr(t, name, str(r[name]))
            t.identifier = t.identifier or self._identifier(r)
        return out

    def read_all(self) -> dict[str, TrackRow]:
        try:
            with self._connect() as con, con.cursor() as c:
                c.execute(self._select())
                return self._merge(c.fetchall())
        except Errors as e:
            raise StoreError(f"Reading the {self.tool} library failed: {_reason(e)}") from e

    def _find(self, c, path: str) -> list[dict]:
        """Rows of one file.  Paths may be stored with other slashes or capitals."""
        key = path_key(path)
        forms = {key, key.replace("\\", "/"), str(path), str(path).replace("\\", "/")}
        c.execute(f"{self._select()} WHERE LOWER(`{self.path_col}`) IN ({','.join(['LOWER(%s)'] * len(forms))}) "
                  f"ORDER BY `{self.id_col}`", tuple(forms))
        return [r for r in c.fetchall() if path_key(r["path"]) == key]

    def read_track(self, path: str) -> Optional[TrackRow]:
        try:
            with self._connect() as con, con.cursor() as c:
                return next(iter(self._merge(self._find(c, path)).values()), None)
        except Errors as e:
            raise StoreError(f"Reading markers failed: {_reason(e)}") from e

    # -- writing ----------------------------------------------------------
    def preview(self, row, changes, length_ms):
        if row is None or not length_ms:
            return dict(changes)        # the write itself explains what is missing
        text = self.cues.encode(row.native[row.primary_id], from_raw(changes, length_ms), length_ms)
        after = to_raw(self.cues.decode(text, length_ms), length_ms)
        return {k: after[k] for k in changes}

    def _more(self, r: dict, old: str, new: str, length: int) -> dict:
        """Other columns that depend on the cue text."""
        return {}

    def write_markers(self, path, changes, expected=None, ref=TrackRef()) -> None:
        if not changes:
            return
        try:
            with self._connect() as con, con.cursor() as c:
                rows = self._find(c, path)
                if not rows:
                    raise StoreError(f"{self.tool} does not have this file. Add it to its library first")
                track = next(iter(self._merge(rows).values()))
                if not track.length_ms:
                    raise StoreError(f"{self.tool} has no length for this track, so its cue points cannot be placed")
                if expected is not None and track.raw != expected:
                    raise ConflictError(f"The cue points were edited in {self.tool} while the track was analysed")
                updates = []
                for r in rows:
                    old = r["cue"] or ""
                    new = self.cues.encode(old, from_raw(changes, track.length_ms), track.length_ms)
                    if self.cue_chars and len(new) > self.cue_chars:
                        raise StoreError(f"{self.tool} has room for {self.cue_chars} characters of cue points, "
                                         f"{len(new)} are needed")
                    if new != old:
                        updates.append((r, {self.cue_col: new, **self._more(r, old, new, track.length_ms)}))
                con.begin()
                try:
                    for r, values in updates:
                        sets = ", ".join(f"`{n}` = %s" for n in values)
                        # only if nobody changed the text in this very moment; works without row locks too
                        n = c.execute(f"UPDATE `{self.table}` SET {sets} WHERE `{self.id_col}` = %s AND "
                                      f"BINARY `{self.cue_col}` <=> BINARY %s", (*values.values(), r["id"], r["cue"]))
                        if n != 1:
                            raise ConflictError(f"The cue points were edited in {self.tool} at the same time")
                    con.commit()
                except BaseException:
                    con.rollback()
                    raise
        except Errors as e:
            raise StoreError(f"{self.tool} database error: {_reason(e)}") from e

    def snapshot(self, destination: Path) -> Path:
        """An SQL file that puts back every cue text, for use in any MySQL program."""
        destination.parent.mkdir(parents=True, exist_ok=True)
        cols = [self.cue_col] + [c for n, c in self.columns.items() if n == "played" and c.lower() in self.have]
        try:
            with self._connect() as con, con.cursor() as c, open(destination, "w", encoding="utf-8", newline="\n") as f:
                f.write(f"-- Cue points of {self.tool} before AutoMarker changed them.\n-- Running this file in the "
                        f"database `{self.login['database']}` restores all of them.\nSET NAMES utf8mb4;\n")
                c.execute(f"SELECT {', '.join(f'`{n}`' for n in [self.id_col, *cols])} FROM `{self.table}`")
                rows = c.fetchall()
                for r in rows:
                    sets = ", ".join(f"`{n}` = %s" for n in cols)
                    f.write(c.mogrify(f"UPDATE `{self.table}` SET {sets} WHERE `{self.id_col}` = %s",
                                      (*(r[n] for n in cols), r[self.id_col])) + ";\n")
                f.write(f"-- {len(rows)} tracks\n")
        except (*Errors, UnicodeError) as e:
            raise StoreError(f"Backup failed: {_reason(e)}") from e
        return destination


class RadioDJStore(CueStore):
    tool, table, id_col, path_col, cue_col = "RadioDJ", "songs", "ID", "path", "cue_times"
    columns = {"length_ms": "duration", "played": "duration", "original": "original_duration", "title": "title",
               "artist": "artist", "album": "album", "bpm": "bpm", "identifier": "song_type"}

    def _length(self, r: dict) -> int:
        # `duration` is the playing time between the cue points, `original_duration` the whole file
        return round(float(r.get("original") or r["length_ms"] or 0) * 1000)

    def _identifier(self, r: dict) -> str:
        kind = r.get("identifier")
        return "music" if kind is None or str(kind) == "0" else f"song_type {kind}"

    def _more(self, r, old, new, length):
        """RadioDJ keeps the playing time next to the cue points.  Keep it in step, but only if it really
        follows from them: some libraries count up to the next track's start, others up to the end."""
        if "original_duration" not in self.have or not r.get("original"):
            return {}
        before, after = (self._times(t, length) for t in (old, new))
        for a, b in zip(before, after):
            if abs(float(r["length_ms"] or 0) * 1000 - a) <= 50:
                return {"duration": b / 1000}
        return {}

    @classmethod
    def _times(cls, text: str, length: int) -> tuple[int, int]:
        p = cls.cues.decode(text, length)
        start, end = p["start"] or 0, p["end"] if p["end"] is not None else length
        return end - start, (p["mix"] if p["mix"] is not None else end) - start


class SamStore(CueStore):
    tool, table, id_col, path_col, cue_col = "SAM Broadcaster", "songlist", "ID", "filename", "xfade"
    columns = {"length_ms": "duration", "title": "title", "artist": "artist", "album": "album", "genre": "genre",
               "identifier": "songtype"}
    cues = SamCues

    def _length(self, r: dict) -> int:
        return int(r["length_ms"] or 0)

    def _identifier(self, r: dict) -> str:
        kind = str(r.get("identifier") or "S").upper()
        return "music" if kind == "S" else f"song type {kind}"


def _fields(user: str, database: str) -> tuple[Field, ...]:
    return (Field("host", "Server", default="localhost"), Field("port", "Port", "number", "3306"),
            Field("user", "User name", default=user), Field("password", "Password", "password"),
            Field("database", "Database", hint=f"Usually {database}. Empty = find it"))


class SqlService(PlayoutService):
    store_class: type[CueStore]

    def _connect(self, diag):
        if not self.settings.tools.get(self.info.id):
            return ConnectionState.DISCONNECTED, (f"Enter the database settings of {self.info.name} on the page "
                                                  "Playout Software. They are the same as in its own database setup")
        try:
            port = int(self.option("port"))
        except ValueError:
            return ConnectionState.ERROR, "The port must be a number, normally 3306"
        login = {"host": self.option("host"), "port": port, "user": self.option("user"),
                 "password": self.option("password")}
        where = f"{login['host']}:{port}"
        store = self.store_class(login)
        try:
            version = store.version()
            diag.append(Diagnostic("Database server", True, f"{where}, version {version}"))
            name = self.option("database")
            if not name:
                found = store.databases()
                if len(found) != 1:
                    text = (f"Several {self.info.name} databases were found: {', '.join(found)}. Enter the right one"
                            if found else f"No {self.info.name} database was found on {where}")
                    diag.append(Diagnostic("Database", False, text))
                    return ConnectionState.ERROR, text
                name = found[0]
            login["database"] = name
            store.check_schema()
            rows = store.read_all()
        except StoreError as e:
            diag.append(Diagnostic("Database", False, str(e)))
            return ConnectionState.ERROR, str(e)
        diag.append(Diagnostic("Database", True, f"{name}, table {store.table}, {len(rows)} tracks"))
        none = sum(not r.length_ms for r in rows.values())
        if none:
            diag.append(Diagnostic("Tracks without a length", None, f"{none} cannot be marked"))
        return self._open(store, diag, f"{self.info.name} database “{name}” - {len(rows)} tracks")


class RadioDJService(SqlService):
    store_class = RadioDJStore
    info = ToolInfo(
        "radiodj", "RadioDJ", ("start", "fadein", "intro", "outro", "fadeout", "mix", "end", "hookin", "hookout"),
        how="Cue points are written into RadioDJ's MySQL or MariaDB database (songs.cue_times) and read back.",
        after="Tracks that are already in RadioDJ's playlist may keep their old cue points until they are loaded again.",
        fields=_fields("root", "radiodj or radiodj2"), known_only=True, sets_own=True)


class SamService(SqlService):
    store_class = SamStore
    info = ToolInfo(
        "sam", "SAM Broadcaster", ("start", "intro", "outro", "mix", "end"),
        how="Cue points are written into SAM's MySQL or MariaDB database (songlist.xfade) and read back. SAM with a "
            "Firebird, PostgreSQL or SQL Server database is not supported.",
        after="Tracks that are already in SAM's queue may keep their old cue points.",
        fields=_fields("root", "samdb"), known_only=True, sets_own=True)
