"""Shared test tools.

The RadioBOSS database used here is a real SQLite file with the table layout copied from
RadioBOSS 7.2.5 (radioboss_schema_12.sql).  Faults are real as well: locked files, triggers that
alter or refuse values, processes that die.
"""
from __future__ import annotations

import os
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

from automarker.analysis.model import TrackAnalysis
from automarker.config import Settings
from automarker.db import Database
from automarker.markers import MARKERS
from automarker.processor import BulkProcessor
from automarker.playout import ConnectionState, RadioBossService, StoreError, path_key
from automarker.playout.radioboss import RadioBossStore

SCHEMA = Path(__file__).with_name("radioboss_schema_12.sql").read_text("utf-8")
LENGTH = 200_000


def make_radioboss(path: Path, files: list[str], length: int = LENGTH) -> None:
    con = sqlite3.connect(path)
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(SCHEMA)
    con.execute("INSERT INTO version VALUES (12)")
    for f in files:
        add_track(con, f, length)
    con.commit()
    con.close()


def add_track(con, fn: str, length: int = LENGTH, **markers) -> int:
    """A row as RadioBOSS leaves it after scanning: markers NULL unless given."""
    cols = {MARKERS[k].column: v for k, v in markers.items()}
    names = "".join(f", {c}" for c in cols)
    tid = con.execute(f"INSERT INTO tracks2 (fn, valid, playcount, rating{names}) VALUES "
                      f"(?, ?, 7, 4{', ?' * len(cols)})", (fn, 1 if cols else None, *cols.values())).lastrowid
    con.execute("INSERT INTO taginfo (track_id, title, artist, album, genre, length) VALUES (?,?,?,?,?,?)",
                (tid, Path(fn).stem, "Artist", "Album", "Pop", length))
    return tid


class DbService(RadioBossService):
    """The real service, pointed at a given database file instead of the installed RadioBOSS."""
    def __init__(self, path: Path, settings: Settings):
        super().__init__(settings)
        self.db_path = path

    def _connect(self, diag):
        store = RadioBossStore(self.db_path, busy_timeout=0.2)
        try:
            store.check_schema()
        except StoreError as e:
            return ConnectionState.ERROR, str(e)
        self.store = store
        ok, why = store.can_write()
        return (ConnectionState.CONNECTED if ok else ConnectionState.READ_ONLY), why


def analysis(length: int = LENGTH) -> TrackAnalysis:
    """A plain pop song: intro 10 s, last vocal at 180 s, ends at 198 s."""
    beats = list(range(500, 198_000, 500))
    return TrackAnalysis(
        length_ms=length, lufs=-9.0, dynamic_range=6.0, body_db=-10.0, content_start=500, content_end=198_000,
        strong_start=500, bpm=120, beat_strength=0.8, beats=beats, downbeats=beats[::4], phrases=beats[::32],
        sections=beats[::64], vocals=[[10_000, 60_000], [70_000, 180_000]],
        strong_vocals=[[10_000, 60_000], [70_000, 180_000]], drums=[[500, 194_000]], separated=[[0, length]],
        vocal_contrast=8.0, vocal_method="separation", ending="ring", decay_start=194_000, decay_12=195_000,
        quiet_from=197_000, level=[-10] * 1940 + [-14] * 10 + [-24] * 20 + [-40] * 30)


class Bench:
    """Application database, RadioBOSS database and processor in a temporary folder."""
    def __init__(self, tmp: Path, count: int = 3, **settings):
        self.tmp = tmp
        os.environ["AUTOMARKER_DATA"] = str(tmp / "data")
        self.music = tmp / "music"
        self.music.mkdir(exist_ok=True)
        self.files = []
        for i in range(count):
            f = self.music / f"song {i:02d}.mp3"
            f.write_bytes(b"audio")
            self.files.append(path_key(str(f)))
        self.rb = tmp / "tracks.db"
        if not self.rb.exists():
            make_radioboss(self.rb, self.files)
        self.settings = Settings(retry_delay_s=0.01, **settings)
        self.open()

    def open(self) -> None:
        self.service = DbService(self.rb, self.settings)
        self.service.connect()
        self.db = Database(self.tmp / "data" / "automarker.db")
        self.events: list = []
        self.analysed: list[str] = []
        self.proc = BulkProcessor(self.service, self.db, self.settings, lambda k, i: self.events.append((k, dict(i))))
        self.proc.reconnect_s = 0.05
        self.proc._get_pool = self._pool
        self.result = lambda path: self.ok()
        self.delay = 0.0

    def ok(self, a: TrackAnalysis | None = None) -> dict:
        a = a or analysis()
        return {"ok": True, "data": a.to_json(), "peaks": b"\0" * 20, "size": 5, "mtime": time.time(),
                "engine": a.engine, "length_ms": a.length_ms}

    def _pool(self):
        """Analysis results come from `self.result`; everything after the analysis is the real code."""
        if self.proc._pool is None:
            pool = ThreadPoolExecutor(2)

            class Wrapper:
                _processes: dict = {}

                def submit(_self, _fn, path, _length):
                    def work():
                        self.analysed.append(path)
                        time.sleep(self.delay)
                        r = self.result(path)
                        if r["ok"]:
                            r["mtime"] = os.stat(path).st_mtime
                        return r
                    return pool.submit(work)

                def shutdown(_self, **kw):
                    pool.shutdown(**kw)
            self.proc._pool = Wrapper()
        return self.proc._pool

    def run(self, mode: str = "missing", keys=None, timeout: float = 30) -> dict:
        self.proc.start(mode, keys)
        self.proc.thread.join(timeout)
        assert not self.proc.running, "processing did not finish"
        errors = [i["message"] for k, i in self.events if k == "error"]
        assert not errors, errors
        return self.counts()

    def counts(self) -> dict:
        return self.db.session_counts(self.proc.session)

    def sql(self, text: str, *args) -> list:
        con = sqlite3.connect(self.rb, isolation_level=None)
        try:
            return con.execute(text, args).fetchall()
        finally:
            con.close()

    def raw(self, i: int) -> dict:
        return self.service.store.read_track(self.files[i]).markers_raw

    def status(self, i: int):
        return self.db.track(self.files[i])


def tone(seconds: float, freq: float = 220.0, level: float = 0.3, sr: int = 44100) -> np.ndarray:
    t = np.arange(int(seconds * sr)) / sr
    return np.repeat((level * np.sin(2 * np.pi * freq * t)).astype(np.float32)[:, None], 2, 1)


def wait_for(cond, timeout: float = 10.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    return False
