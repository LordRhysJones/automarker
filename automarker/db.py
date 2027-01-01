"""The application's own database: queue, analysis cache, backups, change log and reports.

Completely separate from the playout tool's storage.  Each tool has its own file.  Every state change is committed immediately,
so a crash or power cut loses at most the track being processed.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Iterable, Optional

from .config import data_dir


class Status:
    PENDING = "Pending"
    ANALYSING = "Analysing"
    GENERATED = "Markers generated"
    WRITING = "Writing markers"
    VERIFYING = "Verifying markers"
    COMPLETED = "Successfully completed"
    PARTIAL = "Partially completed"
    VERIFY_FAILED = "Verification failed"
    ANALYSIS_FAILED = "Analysis failed"
    SKIPPED = "Skipped"

    ACTIVE = (ANALYSING, GENERATED, WRITING, VERIFYING)
    FAILED = (PARTIAL, VERIFY_FAILED, ANALYSIS_FAILED)
    FINAL = (COMPLETED, PARTIAL, VERIFY_FAILED, ANALYSIS_FAILED, SKIPPED)


SCHEMA = """
CREATE TABLE IF NOT EXISTS tracks (
    key TEXT PRIMARY KEY, path TEXT NOT NULL, title TEXT DEFAULT '', artist TEXT DEFAULT '',
    album TEXT DEFAULT '', genre TEXT DEFAULT '', bpm TEXT DEFAULT '', length_ms INTEGER DEFAULT 0,
    in_tool INTEGER DEFAULT 0, excluded TEXT DEFAULT '', present INTEGER DEFAULT 1,
    status TEXT DEFAULT '', error TEXT DEFAULT '', confidence REAL, review TEXT DEFAULT '',
    updated TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS analysis (
    key TEXT PRIMARY KEY, size INTEGER, mtime REAL, engine INTEGER, length_ms INTEGER,
    data TEXT NOT NULL, peaks BLOB, created TEXT);
CREATE TABLE IF NOT EXISTS recommendations (
    key TEXT PRIMARY KEY, length_ms INTEGER, data TEXT NOT NULL, created TEXT);
CREATE TABLE IF NOT EXISTS sessions (
    id INTEGER PRIMARY KEY, mode TEXT, state TEXT, started TEXT, finished TEXT,
    active_s REAL DEFAULT 0, settings TEXT, snapshot TEXT DEFAULT '', discovered INTEGER DEFAULT 0,
    note TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS queue (
    session_id INTEGER NOT NULL, key TEXT NOT NULL, position INTEGER, status TEXT, attempts INTEGER DEFAULT 0,
    analysed INTEGER DEFAULT 0, error TEXT DEFAULT '', started TEXT, finished TEXT,
    PRIMARY KEY (session_id, key)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS queue_status ON queue (session_id, status, position);
CREATE TABLE IF NOT EXISTS marker_log (
    id INTEGER PRIMARY KEY, session_id INTEGER, key TEXT, marker TEXT, length_ms INTEGER,
    previous INTEGER, intended INTEGER, verified INTEGER, status TEXT, attempts INTEGER,
    confidence REAL, reason TEXT, error TEXT, source TEXT, at TEXT);
CREATE INDEX IF NOT EXISTS marker_log_key ON marker_log (key, id);
CREATE INDEX IF NOT EXISTS marker_log_state ON marker_log (session_id, status, key);
CREATE TABLE IF NOT EXISTS backups (
    id INTEGER PRIMARY KEY, session_id INTEGER, key TEXT, path TEXT, length_ms INTEGER,
    data TEXT, reason TEXT, at TEXT);
CREATE INDEX IF NOT EXISTS backups_key ON backups (key, id);
CREATE INDEX IF NOT EXISTS backups_session ON backups (session_id);
CREATE TABLE IF NOT EXISTS applied (
    key TEXT, marker TEXT, raw INTEGER, at TEXT, PRIMARY KEY (key, marker)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY, at TEXT, level TEXT, session_id INTEGER, key TEXT, message TEXT);
"""


def now() -> str:
    return datetime.now().isoformat(sep=" ", timespec="seconds")


class Database:
    def __init__(self, path: Optional[Path] = None):
        self.path = Path(path) if path else data_dir() / "automarker.db"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.con = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None, timeout=15)
        self.con.row_factory = sqlite3.Row
        self.con.execute("PRAGMA journal_mode=WAL")
        self.con.execute("PRAGMA synchronous=FULL")     # survive power loss, not only crashes
        self.con.executescript(SCHEMA)
        if any(r["name"] == "in_radioboss" for r in self.con.execute("PRAGMA table_info(tracks)")):    # version 1.0
            self.con.execute("ALTER TABLE tracks RENAME COLUMN in_radioboss TO in_tool")

    def close(self) -> None:
        with self._lock:
            self.con.close()

    @contextmanager
    def tx(self):
        with self._lock:
            if self.con.in_transaction:     # nested use joins the outer transaction
                yield self.con
                return
            self.con.execute("BEGIN IMMEDIATE")
            try:
                yield self.con
                self.con.execute("COMMIT")
            except BaseException:
                if self.con.in_transaction:
                    self.con.execute("ROLLBACK")
                raise

    def all(self, sql: str, args: Iterable = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self.con.execute(sql, tuple(args)).fetchall()

    def one(self, sql: str, args: Iterable = ()) -> Optional[sqlite3.Row]:
        with self._lock:
            return self.con.execute(sql, tuple(args)).fetchone()

    def run(self, sql: str, args: Iterable = ()) -> int:
        with self.tx() as c:
            return c.execute(sql, tuple(args)).lastrowid

    # -- events -----------------------------------------------------------
    def event(self, message: str, level: str = "info", session: Optional[int] = None, key: str = "") -> None:
        self.run("INSERT INTO events (at, level, session_id, key, message) VALUES (?,?,?,?,?)",
                 (now(), level, session, key, message))

    # -- tracks -----------------------------------------------------------
    def sync_tracks(self, items: list[dict]) -> None:
        """Replace the library view, keeping each track's processing status."""
        with self.tx() as c:
            c.execute("UPDATE tracks SET present = 0")
            c.executemany(
                "INSERT INTO tracks (key, path, title, artist, album, genre, bpm, length_ms, in_tool, "
                "excluded, present) VALUES (:key,:path,:title,:artist,:album,:genre,:bpm,:length_ms,"
                ":in_tool,:excluded,1) ON CONFLICT(key) DO UPDATE SET path=excluded.path, "
                "title=excluded.title, artist=excluded.artist, album=excluded.album, genre=excluded.genre, "
                "bpm=excluded.bpm, length_ms=CASE WHEN excluded.length_ms > 0 THEN excluded.length_ms "
                "ELSE tracks.length_ms END, in_tool=excluded.in_tool, excluded=excluded.excluded, "
                "present=1", items)

    def track(self, key: str) -> Optional[sqlite3.Row]:
        return self.one("SELECT * FROM tracks WHERE key = ?", (key,))

    def set_track(self, key: str, **values) -> None:
        values["updated"] = now()
        sets = ", ".join(f"{k} = ?" for k in values)
        self.run(f"UPDATE tracks SET {sets} WHERE key = ?", (*values.values(), key))

    # -- analysis cache ---------------------------------------------------
    def cached_analysis(self, key: str, size: int, mtime: float, engine: int, length_ms: int) -> Optional[str]:
        r = self.one("SELECT * FROM analysis WHERE key = ?", (key,))
        if r and r["size"] == size and abs(r["mtime"] - mtime) < 2 and r["engine"] == engine \
                and (not length_ms or r["length_ms"] == length_ms):
            return r["data"]
        return None

    def save_analysis(self, key: str, size: int, mtime: float, engine: int, length_ms: int,
                      data: str, peaks: bytes) -> None:
        self.run("INSERT OR REPLACE INTO analysis VALUES (?,?,?,?,?,?,?,?)",
                 (key, size, mtime, engine, length_ms, data, peaks, now()))

    def save_recommendation(self, key: str, length_ms: int, data: str) -> None:
        self.run("INSERT OR REPLACE INTO recommendations VALUES (?,?,?,?)", (key, length_ms, data, now()))

    # -- sessions and queue ------------------------------------------------
    def create_session(self, mode: str, settings: dict, keys: list[str], skipped: list[tuple[str, str]],
                       discovered: int, snapshot: str = "") -> int:
        """The whole queue is committed in one go: either the session exists completely or not."""
        with self.tx() as c:
            sid = c.execute("INSERT INTO sessions (mode, state, started, settings, discovered, snapshot) "
                            "VALUES (?,?,?,?,?,?)",
                            (mode, "running", now(), json.dumps(settings), discovered, snapshot)).lastrowid
            c.executemany("INSERT INTO queue (session_id, key, position, status) VALUES (?,?,?,?)",
                          [(sid, k, i, Status.PENDING) for i, k in enumerate(keys)])
            c.executemany("INSERT INTO queue (session_id, key, position, status, error, finished) "
                          "VALUES (?,?,?,?,?,?)",
                          [(sid, k, len(keys) + i, Status.SKIPPED, why, now())
                           for i, (k, why) in enumerate(skipped)])
        return sid

    def set_session(self, sid: int, **values) -> None:
        sets = ", ".join(f"{k} = ?" for k in values)
        self.run(f"UPDATE sessions SET {sets} WHERE id = ?", (*values.values(), sid))

    def unfinished_session(self) -> Optional[sqlite3.Row]:
        return self.one("SELECT * FROM sessions WHERE state IN ('running','paused','stopped') "
                        "ORDER BY id DESC LIMIT 1")

    def reset_interrupted(self, sid: int) -> int:
        """Tracks caught mid-way by a crash go back to the queue.  Their analysis is cached and
        writing is repeatable, so no work is lost and no half-written track is left unnoticed."""
        with self.tx() as c:
            marks = ",".join("?" * len(Status.ACTIVE))
            c.execute(f"UPDATE tracks SET status = ? WHERE status IN ({marks})", (Status.PENDING, *Status.ACTIVE))
            return c.execute(f"UPDATE queue SET status = ? WHERE session_id = ? AND status IN ({marks})",
                             (Status.PENDING, sid, *Status.ACTIVE)).rowcount

    def set_queue(self, sid: int, key: str, status: str, error: str = "", **extra) -> None:
        values = {"status": status, "error": error, **extra}
        if status in Status.FINAL:
            values["finished"] = now()
        sets = ", ".join(f"{k} = ?" for k in values)
        with self.tx() as c:
            c.execute(f"UPDATE queue SET {sets} WHERE session_id = ? AND key = ?",
                      (*values.values(), sid, key))
            if status != Status.SKIPPED:    # a skip does not erase what was achieved earlier
                c.execute("UPDATE tracks SET status = ?, error = ?, updated = ? WHERE key = ?",
                          (status, error, now(), key))

    def next_pending(self, sid: int, exclude: set[str], limit: int) -> list[str]:
        rows = self.all("SELECT key FROM queue WHERE session_id = ? AND status = ? ORDER BY position LIMIT ?",
                        (sid, Status.PENDING, limit + len(exclude)))
        return [r["key"] for r in rows if r["key"] not in exclude][:limit]

    def session_counts(self, sid: int) -> dict:
        counts = {r["status"]: r["n"] for r in self.all(
            "SELECT status, count(*) n FROM queue WHERE session_id = ? GROUP BY status", (sid,))}
        m = {r["status"]: r["n"] for r in self.all(
            "SELECT status, count(*) n FROM marker_log WHERE session_id = ? GROUP BY status", (sid,))}
        updated = self.one("SELECT count(DISTINCT key) n FROM marker_log WHERE session_id = ? "
                           "AND status = 'verified'", (sid,))["n"]
        analysed = self.one("SELECT count(*) n FROM queue WHERE session_id = ? AND analysed = 1", (sid,))["n"]
        review = self.one("SELECT count(DISTINCT key) n FROM marker_log WHERE session_id = ? "
                          "AND status = 'review'", (sid,))["n"]
        total = sum(counts.values())
        skipped = counts.get(Status.SKIPPED, 0)
        return {"total": total, "eligible": total - skipped, "skipped": skipped,
                "pending": counts.get(Status.PENDING, 0) + sum(counts.get(s, 0) for s in Status.ACTIVE),
                "analysed": analysed, "updated": updated, "completed": counts.get(Status.COMPLETED, 0),
                "partial": counts.get(Status.PARTIAL, 0),
                "failed": counts.get(Status.VERIFY_FAILED, 0) + counts.get(Status.ANALYSIS_FAILED, 0),
                "analysis_failed": counts.get(Status.ANALYSIS_FAILED, 0),
                "verify_failed": counts.get(Status.VERIFY_FAILED, 0), "review": review,
                "markers_verified": m.get("verified", 0), "markers_failed": m.get("failed", 0),
                "markers_unchanged": m.get("unchanged", 0), "markers_preserved": m.get("preserved", 0),
                "markers_review": m.get("review", 0)}

    def library_counts(self) -> dict:
        r = self.one(
            "SELECT count(*) total, sum(excluded <> '') excluded, "
            "sum(EXISTS(SELECT 1 FROM analysis a WHERE a.key = t.key)) analysed, "
            "sum(EXISTS(SELECT 1 FROM applied p WHERE p.key = t.key)) marked, "
            "sum(status = ?) verified, sum(status IN (?,?,?)) attention, "
            "sum(excluded = '' AND (status = '' OR status = ?)) waiting FROM tracks t WHERE present = 1",
            (Status.COMPLETED, *Status.FAILED, Status.PENDING))
        return {k: r[k] or 0 for k in r.keys()}

    # -- markers ------------------------------------------------------------
    def log_marker(self, **v) -> None:
        v["at"] = now()
        cols = ", ".join(v)
        self.run(f"INSERT INTO marker_log ({cols}) VALUES ({','.join('?' * len(v))})", v.values())

    def record_applied(self, key: str, values: dict[str, int]) -> None:
        with self.tx() as c:
            c.executemany("INSERT OR REPLACE INTO applied VALUES (?,?,?,?)",
                          [(key, m, raw, now()) for m, raw in values.items()])

    def forget_applied(self, key: str, markers: Iterable[str]) -> None:
        with self.tx() as c:
            c.executemany("DELETE FROM applied WHERE key = ? AND marker = ?", [(key, m) for m in markers])

    def applied(self, key: str) -> dict[str, int]:
        return {r["marker"]: r["raw"] for r in self.all("SELECT * FROM applied WHERE key = ?", (key,))}

    # -- backups --------------------------------------------------------------
    def backup(self, session: Optional[int], key: str, path: str, length_ms: int,
               raw_rows: dict[int, dict[str, int]], reason: str) -> int:
        """Once per track and session: the state before the session first touched it."""
        if session is not None:
            old = self.one("SELECT id FROM backups WHERE session_id = ? AND key = ?", (session, key))
            if old:
                return old["id"]
        return self.run("INSERT INTO backups (session_id, key, path, length_ms, data, reason, at) "
                        "VALUES (?,?,?,?,?,?,?)",
                        (session, key, path, length_ms, json.dumps(raw_rows), reason, now()))

    def prune_events(self, keep: int = 50000) -> None:
        self.run("DELETE FROM events WHERE id <= (SELECT max(id) FROM events) - ?", (keep,))

