"""Bulk processing: analyse in worker processes, then write and verify one track at a time."""
from __future__ import annotations

import json
import multiprocessing as mp
import os
import shutil
import threading
import time
from collections import deque
from concurrent.futures import FIRST_COMPLETED, Future, ProcessPoolExecutor, wait
from concurrent.futures.process import BrokenProcessPool
from datetime import datetime
from typing import Callable, Optional

from . import recommend as rec
from . import worker
from .analysis.model import ENGINE_VERSION, TrackAnalysis
from .config import Settings, data_dir
from .db import Database, Status, now
from .library import refresh
from .markers import MARKERS, decode, encode, normalise_raw, validate
from .playout.base import PlayoutService, StoreError, ToolInfo, TrackRef, TrackRow

MODES = {
    "full": "Full Library Scan",
    "missing": "Missing Markers Only",
    "reanalyse": "Reanalyse Entire Library",
    "failed": "Failed Tracks Only",
    "selected": "Selected Tracks",
}


class ProcessingError(Exception):
    pass


def check_disk(path, need_mb: int = 300) -> None:
    free = shutil.disk_usage(path).free // 2 ** 20
    if free < need_mb:
        raise ProcessingError(f"Only {free} MB free on the disk that holds {path}; at least {need_mb} MB is needed")


def _keep_awake(on: bool) -> None:
    """Windows must not go to sleep in the middle of an overnight run (the screen still may)."""
    import ctypes
    ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | (1 if on else 0))


class Planner:
    """Decides, marker by marker, what may be written.  Pure logic, no side effects."""

    def __init__(self, s: Settings, mode: str, info: ToolInfo):
        self.s, self.mode, self.info = s, mode, info

    def plan(self, recs: dict[str, rec.Recommendation], current: TrackRow | None, applied: dict[str, int],
             length_ms: int, wanted: dict[str, int]) -> tuple[dict[str, int], dict[str, tuple[str, str]]]:
        """Returns (changes to write, {marker: (status, explanation)} for everything else).

        `wanted` are the recommended values in the form the tool will return them."""
        raw = current.markers_raw if current else {k: -1 for k in MARKERS}
        changes: dict[str, int] = {}
        notes: dict[str, tuple[str, str]] = {}
        for key, want in wanted.items():
            r = recs[key]
            # the tool may hold several rows for one file; look at the value in every one of them
            values = {v[key] for v in current.raw.values()} if current else {-1}
            found = {v for v in values if v >= 0}
            if values == {want}:
                if r.needed:
                    notes[key] = ("unchanged", f"Already correct in {self.info.name}")
                continue
            have = raw[key] if raw[key] >= 0 or not found else min(found)
            ours = key in applied and found <= {applied[key]}
            same_everywhere = len(values) == 1
            if found:
                if not ours and self.s.preserve_manual:
                    notes[key] = ("preserved", "Set manually, kept")
                    continue
                if ours and not self.s.replace_automatic:
                    notes[key] = ("preserved", "Set by an earlier run, kept")
                    continue
                if self.mode == "missing" and same_everywhere and not replaces_all(self.s, self.info):
                    notes[key] = ("preserved", "Already set")
                    continue
                if r.needed and same_everywhere and abs(have - want) < self.s.min_change_ms:
                    notes[key] = ("unchanged", "Within the minimum change")
                    continue
            if r.confidence < self.s.medium_confidence or \
                    (r.confidence < self.s.high_confidence and not self.s.apply_medium):
                notes[key] = ("review", f"Confidence {r.confidence:.0%} is below the limit for automatic use")
                continue
            changes[key] = want
        self._keep_consistent(changes, notes, raw, length_ms)
        return changes, notes

    def _keep_consistent(self, changes, notes, raw, length_ms) -> None:
        """The new values must also make sense next to the markers that stay as they are."""
        def problems() -> list[str]:
            return validate({k: decode(k, changes.get(k, raw[k]), length_ms) for k in MARKERS}, length_ms,
                            hook_limit_ms=self.info.hook_limit_ms)
        before = {k: v for k, v in changes.items()}
        for _ in range(len(before)):
            found = problems()
            if not found:
                return
            for key in ("fadein", "fadeout", "mixstart", "outro", "intro", "mix", "end", "start"):
                if key not in changes:
                    continue
                kept = changes.pop(key)
                if len(problems()) < len(found):
                    notes[key] = ("review", f"Conflicts with an existing marker: {found[0]}")
                    break
                changes[key] = kept
            else:
                break
        if problems():
            reason = problems()[0]
            for key in list(changes):
                del changes[key]
                notes[key] = ("review", f"Not written, the result would be inconsistent: {reason}")


def replaces_all(s: Settings, info: ToolInfo) -> bool:
    """The tool sets cue points by itself, and the user wants AutoMarker's instead."""
    return info.sets_own and not s.preserve_manual


class BulkProcessor:
    """One session at a time.  `notify(kind, payload)` is called from the processing thread."""
    reconnect_s = 5.0
    drive_wait_s = 600.0

    def __init__(self, service: PlayoutService, db: Database, settings: Settings,
                 notify: Callable[[str, dict], None] = lambda kind, payload: None):
        self.service, self.db, self.s, self.notify = service, db, settings, notify
        self.session: Optional[int] = None
        self.thread: Optional[threading.Thread] = None
        self.current: dict[str, str] = {}
        self._pause = threading.Event()
        self._stop = threading.Event()
        self._pool: Optional[ProcessPoolExecutor] = None
        self._recent: deque = deque(maxlen=40)
        self._crashes: dict[str, int] = {}
        self._solo: deque = deque()
        self._offline: dict[str, float] = {}    # drive -> when it was first found missing
        self.mode = "full"

    # -- control ------------------------------------------------------------
    @property
    def running(self) -> bool:
        return self.thread is not None and self.thread.is_alive()

    @property
    def paused(self) -> bool:
        return self.running and self._pause.is_set()

    def start(self, mode: str, keys: Optional[list[str]] = None) -> None:
        self._launch(lambda: self._new_session(mode, keys))

    def resume_session(self, sid: int) -> None:
        self._launch(lambda: self._reopen(sid))

    def _launch(self, prepare: Callable[[], int]) -> None:
        if self.running:
            raise ProcessingError("Processing is already running")
        if not self.service.writable:
            raise ProcessingError(f"{self.service.info.name} is not ready for writing: {self.service.message}")
        self._pause.clear()
        self._stop.clear()
        self.thread = threading.Thread(target=self._main, args=(prepare,), name="bulk", daemon=True)
        self.thread.start()

    def pause(self) -> None:
        if self.running:
            self._pause.set()
            if self.session:
                self.db.set_session(self.session, state="paused")
            self.notify("state", {"state": "paused"})

    def resume(self) -> None:
        if self._pause.is_set():
            self._pause.clear()
            if self.session:
                self.db.set_session(self.session, state="running")
            self.notify("state", {"state": "running"})

    def stop(self, wait_s: float = 0) -> None:
        """Finish the write in progress, then stop.  Unfinished tracks stay in the queue."""
        self._stop.set()
        self._pause.clear()
        if wait_s and self.thread:
            self.thread.join(wait_s)

    def cancel(self, sid: int) -> None:
        """Give up a stopped session so it is no longer offered for resuming."""
        self.db.set_session(sid, state="cancelled", finished=now())

    # -- session set-up -------------------------------------------------------
    def _new_session(self, mode: str, keys: Optional[list[str]]) -> int:
        check_disk(data_dir())
        self.notify("state", {"state": "scanning"})
        rows = refresh(self.service, self.db, self.s, stop=self._stop.is_set,
                       progress=lambda n, what: self.notify("scan", {"count": n, "where": what}))
        if self._stop.is_set():
            return 0
        tracks = self.db.all("SELECT * FROM tracks WHERE present = 1 ORDER BY artist COLLATE NOCASE, "
                             "title COLLATE NOCASE, key")
        if keys is not None:
            wanted = set(keys)
            tracks = [t for t in tracks if t["key"] in wanted]
        if mode == "failed":
            tracks = [t for t in tracks if t["status"] in Status.FAILED]
        todo, skipped = [], []
        for t in tracks:
            if t["excluded"] and mode != "selected":
                skipped.append((t["key"], t["excluded"]))
            elif mode == "missing" and not self._missing(t, rows.get(t["key"])):
                skipped.append((t["key"], "All required markers are already set"))
            else:
                todo.append(t["key"])
        # a complete copy of the storage, on top of the per-track backups;
        # without it no session is created
        target = ""
        if todo:
            target = data_dir() / "snapshots" / f"{self.service.info.id}-{datetime.now():%Y%m%d-%H%M%S-%f}"
            target = target.with_suffix(self.service.require_store().snapshot_ext)
            self.service.require_store().snapshot(target)
        sid = self.db.create_session(mode, self.s.without_secrets(), todo, skipped, len(tracks), str(target))
        self.db.event(f"{MODES[mode]} started: {len(todo)} tracks to process, {len(skipped)} skipped", session=sid)
        return sid

    def _missing(self, track, row: Optional[TrackRow]) -> bool:
        raw = row.markers_raw if row else {}
        ours = self.db.applied(track["key"]) if replaces_all(self.s, self.service.info) else raw
        gaps = [k for k in self.service.enabled_markers() if normalise_raw(raw.get(k)) < 0 or k not in ours]
        if not gaps:
            return False
        r = self.db.one("SELECT data FROM recommendations WHERE key = ?", (track["key"],))
        if r and track["status"] == Status.COMPLETED:
            # markers that were found to be unnecessary for this song are not "missing"
            recs = rec.from_json(r["data"])
            return any(recs[k].needed for k in gaps if k in recs)
        return True

    def _reopen(self, sid: int) -> int:
        check_disk(data_dir())
        n = self.db.reset_interrupted(sid)
        self.db.set_session(sid, state="running", finished=None)
        self.db.event(f"Session resumed; {n} interrupted track(s) returned to the queue", session=sid)
        return sid

    # -- main loop --------------------------------------------------------------
    def _main(self, prepare: Callable[[], int]) -> None:
        sid = 0
        state = "stopped"
        lock = None
        try:
            lock = self._claim()
            _keep_awake(True)
            sid = prepare()
            if not sid:
                self.notify("finished", {"session": None, "state": "stopped"})
                return
            self.session = sid
            self.mode = self.db.one("SELECT mode FROM sessions WHERE id = ?", (sid,))["mode"]
            self.notify("state", {"state": "running", "session": sid})
            self._process(sid)
            if not self._stop.is_set():
                if self.s.final_audit:
                    self._audit(sid)
                state = "finished"
        except Exception as e:      # shown to the user; the session stays resumable
            state = "error"
            self.db.event(f"Processing stopped: {e}", "error", sid or None)
            self.notify("error", {"message": str(e)})
        finally:
            self._shutdown_pool()
            _keep_awake(False)
            if lock:
                lock.close()
            self.current.clear()
            if sid:
                self.db.reset_interrupted(sid)
                self.db.set_session(sid, state="finished" if state == "finished" else "stopped",
                                    finished=now() if state == "finished" else None,
                                    note="" if state != "error" else "Stopped by an error")
                self.db.event(f"Session {state}", session=sid)
            self.notify("finished", {"session": sid or None, "state": state})

    @staticmethod
    def _claim():
        """Only one copy of the program may process at a time.  Windows frees the lock if it dies."""
        import msvcrt
        f = open(data_dir() / "processing.lock", "a+")
        try:
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            f.close()
            raise ProcessingError("Another copy of AutoMarker is already processing") from None
        return f

    def _process(self, sid: int) -> None:
        running: dict[Future, tuple[str, float]] = {}
        workers = max(1, min(self.s.workers, 8))
        last = time.monotonic()
        while True:
            t = time.monotonic()
            if not self._pause.is_set():
                self.db.run("UPDATE sessions SET active_s = active_s + ? WHERE id = ?", (t - last, sid))
            last = t
            if self._stop.is_set():
                for f in running:
                    f.cancel()
                return
            busy = {k for k, _ in running.values()}
            if not self._pause.is_set():
                room = workers - len(running)
                if self._solo:          # suspected of crashing a worker: analysed alone
                    if not running:
                        self._submit(sid, self._solo.popleft(), running)
                elif room > 0:
                    for key in self.db.next_pending(sid, busy, room):
                        self._submit(sid, key, running)
                if not running and not self._solo and not self.db.next_pending(sid, set(), 1):
                    return
            if not running:
                self._stop.wait(0.3)
                continue
            done, _ = wait(running, timeout=0.5, return_when=FIRST_COMPLETED)
            broken: list[str] = []
            for f in done:
                key, _started = running.pop(f)
                try:
                    result = f.result()
                except BrokenProcessPool:
                    broken.append(key)
                    continue
                self._finish_track(sid, key, result)
                self._recent.append(time.monotonic())
                self.notify("progress", self.progress())
            limit = self.s.analysis_timeout_s
            late = [f for f, (_, st) in running.items() if time.monotonic() - st > limit]
            if late:
                for f in late:
                    key, _ = running.pop(f)
                    self._record_failure(sid, key, f"Analysis took longer than {limit} s")
                # the remaining analyses are lost with the pool and simply run again
                for key, _ in running.values():
                    self.db.set_queue(sid, key, Status.PENDING)
                running.clear()
                self._shutdown_pool(kill=True)
            elif broken:
                broken += [k for k, _ in running.values()]
                running.clear()
                self._shutdown_pool(kill=True)
                self._after_crash(sid, broken)

    def _after_crash(self, sid: int, keys: list[str]) -> None:
        for key in keys:
            self._crashes[key] = self._crashes.get(key, 0) + 1
            if len(keys) == 1 and self._crashes[key] >= 2:
                self._record_failure(sid, key, "This file repeatedly crashed the audio analysis")
            else:
                self.db.set_queue(sid, key, Status.PENDING)
                if key not in self._solo:
                    self._solo.append(key)
        self.db.event(f"An analysis process stopped unexpectedly; {len(keys)} track(s) will be tried one by one",
                      "warning", sid)

    def _submit(self, sid: int, key: str, running: dict) -> None:
        t = self.db.track(key)
        title = f"{t['artist']} – {t['title']}".strip(" –") or os.path.basename(t["path"])
        self.current[key] = title
        self.db.set_queue(sid, key, Status.ANALYSING, started=now())
        self._stage(key, Status.ANALYSING)
        # the cached analysis is used only if the file has not changed since
        if self.mode != "reanalyse":
            try:
                st = os.stat(t["path"])
                data = self.db.cached_analysis(key, st.st_size, st.st_mtime, ENGINE_VERSION, t["length_ms"]
                                               if t["in_tool"] else 0)
            except OSError:
                data = None
            if data:
                f: Future = Future()
                f.set_result({"ok": True, "data": data, "cached": True})
                running[f] = (key, time.monotonic())
                return
        try:
            f = self._get_pool().submit(worker.analyse, t["path"], t["length_ms"] if t["in_tool"] else 0)
        except BrokenProcessPool:
            self._shutdown_pool(kill=True)
            f = self._get_pool().submit(worker.analyse, t["path"], t["length_ms"] if t["in_tool"] else 0)
        running[f] = (key, time.monotonic())

    def _get_pool(self) -> ProcessPoolExecutor:
        if self._pool is None:
            ctx = mp.get_context("spawn")
            n = max(1, min(self.s.workers, 8))
            threads = max(1, (os.cpu_count() or 4) // 2 // n)
            self._pool = ProcessPoolExecutor(n, mp_context=ctx, initializer=worker.init,
                                             initargs=(ctx.Lock(), self.s.use_gpu, threads))
        return self._pool

    def _shutdown_pool(self, kill: bool = False) -> None:
        pool, self._pool = self._pool, None
        if pool is None:
            return
        procs = list((getattr(pool, "_processes", None) or {}).values())
        pool.shutdown(wait=False, cancel_futures=True)
        if kill or self._stop.is_set():
            for p in procs:
                if p.is_alive():
                    p.terminate()

    # -- one track ----------------------------------------------------------------
    def _stage(self, key: str, stage: str) -> None:
        self.notify("stage", {"key": key, "title": self.current.get(key, key), "stage": stage})

    def _record_failure(self, sid: int, key: str, error: str) -> None:
        self.db.set_queue(sid, key, Status.ANALYSIS_FAILED, error)
        self.db.event(f"{self.current.get(key, key)}: {error}", "error", sid, key)
        self.current.pop(key, None)
        self.notify("track", {"key": key, "status": Status.ANALYSIS_FAILED, "error": error})

    def _finish_track(self, sid: int, key: str, result: dict) -> None:
        try:
            if not result["ok"]:
                if self._drive_lost(sid, key, result):
                    return
                q = self.db.one("SELECT attempts FROM queue WHERE session_id = ? AND key = ?", (sid, key))
                if result.get("retry") and q["attempts"] < self.s.analysis_retries:
                    self.db.set_queue(sid, key, Status.PENDING, result["error"], attempts=q["attempts"] + 1)
                    return
                self._record_failure(sid, key, result["error"])
                return
            if not result.get("cached"):
                self.db.save_analysis(key, result["size"], result["mtime"], result["engine"],
                                      result["length_ms"], result["data"], result["peaks"])
            self.db.set_queue(sid, key, Status.GENERATED, analysed=1)
            self._stage(key, Status.GENERATED)
            status, error = self.apply(sid, key, TrackAnalysis.from_json(result["data"]), self.mode)
            if status in (Status.VERIFY_FAILED, Status.PARTIAL) and self._tool_lost(sid, key):
                return
            self.db.set_queue(sid, key, status, error)
            self.notify("track", {"key": key, "status": status, "error": error})
        except ProcessingError:
            raise           # disk full and the like: stop safely instead of failing every track
        except Exception as e:
            if isinstance(e, StoreError) and self._tool_lost(sid, key):
                return
            # recorded, and the library goes on
            self.db.set_queue(sid, key, Status.VERIFY_FAILED, str(e))
            self.db.event(f"{self.current.get(key, key)}: {e}", "error", sid, key)
            self.notify("track", {"key": key, "status": Status.VERIFY_FAILED, "error": str(e)})
        finally:
            self.current.pop(key, None)

    # -- interruptions --------------------------------------------------------------
    def _tool_lost(self, sid: int, key: str) -> bool:
        """If the storage itself is out of reach, wait for it instead of failing track after track."""
        try:
            self.service.require_store().check_schema()
            ok, why = self.service.store.can_write()
        except StoreError as e:
            ok, why = False, str(e)
        if ok:
            return False
        self.db.set_queue(sid, key, Status.PENDING, why)
        self.db.event(f"{self.service.info.name} cannot be reached, waiting: {why}", "error", sid)
        self.notify("state", {"state": "waiting", "message": f"Waiting for {self.service.info.name}: {why}"})
        while not self._stop.wait(self.reconnect_s):
            self.service.connect()
            if self.service.writable:
                self.db.event(f"{self.service.info.name} is available again", session=sid)
                self.notify("state", {"state": "running"})
                break
        return True

    def _drive_lost(self, sid: int, key: str, result: dict) -> bool:
        """A disconnected music drive gets some time to return; after that its tracks are
        reported as failed so that the rest of the library can go on."""
        drive = os.path.splitdrive(self.db.track(key)["path"])[0]
        if not drive or os.path.exists(drive + "\\"):
            self._offline.pop(drive, None)
            return False
        first = self._offline.setdefault(drive, time.monotonic())
        if first and time.monotonic() - first < self.drive_wait_s:
            self.db.set_queue(sid, key, Status.PENDING, f"{drive} is not available")
            if time.monotonic() - first < 1:
                self.db.event(f"Music drive {drive} is not available, waiting", "error", sid)
            self.notify("state", {"state": "waiting", "message": f"Waiting for music drive {drive}"})
            self._stop.wait(min(self.reconnect_s, self.drive_wait_s))
            if os.path.exists(drive + "\\"):
                self.notify("state", {"state": "running"})
            return True
        self._offline[drive] = 0.0
        result["retry"] = False
        result["error"] = f"Music drive {drive} is not available"
        return False

    def apply(self, sid: int, key: str, a: TrackAnalysis, mode: str) -> tuple[str, str]:
        """Recommend, back up, write, verify, log.  Returns the final (status, message)."""
        t = self.db.track(key)
        store = self.service.require_store()
        row = store.read_track(t["path"])
        length = row.length_ms if row and row.length_ms else a.length_ms
        if abs(length - a.length_ms) > 50:
            return Status.ANALYSIS_FAILED, f"The track length in {self.service.info.name} changed; analyse the track again"
        recs = rec.recommend(a, t["genre"], self.s.max_overlap_s, self.s.trim_long_outros)
        self.db.save_recommendation(key, length, rec.to_json(recs))
        needed = [r.confidence for r in recs.values() if r.needed]
        enabled = self.service.enabled_markers()
        wanted = {k: encode(k, r.position, length) for k, r in recs.items() if k in enabled}
        wanted = store.preview(row, wanted, length)
        changes, notes = Planner(self.s, mode, self.service.info).plan(recs, row, self.db.applied(key), length, wanted)
        review = [k for k, (st, _) in notes.items() if st == "review"]
        self.db.set_track(key, confidence=min(needed) if needed else None,
                          review=", ".join(MARKERS[k].label for k in review))
        raw = row.markers_raw if row else {k: -1 for k in MARKERS}
        self._adopt_interrupted(sid, key, row, recs, notes, length, wanted)
        for k, (st, why) in notes.items():
            self.db.log_marker(session_id=sid, key=key, marker=k, length_ms=length, previous=raw[k],
                               intended=wanted[k], verified=raw[k], status=st,
                               attempts=0, confidence=recs[k].confidence, reason=recs[k].reason,
                               error=why if st == "review" else "", source="automatic")
        if not changes:
            return Status.COMPLETED, "Needs review: " + ", ".join(review) if review else ""
        return self.write(sid, key, t["path"], row, length, changes, recs, "automatic")

    def _adopt_interrupted(self, sid, key, row, recs, notes, length, wanted) -> None:
        """A crash between writing and logging leaves correct markers in the tool without a
        record here.  The session's backup shows what they were before, so log them now."""
        b = self.db.one("SELECT data FROM backups WHERE session_id = ? AND key = ?", (sid, key))
        if b is None or row is None:
            return
        before = next(iter(json.loads(b["data"]).values()), {})
        mine = {}
        for k in [k for k, (st, _) in notes.items() if st == "unchanged"]:
            old, have = before.get(k, -1), row.markers_raw[k]
            if old != have and have == wanted[k]:
                mine[k] = have
                del notes[k]
                self.db.log_marker(session_id=sid, key=key, marker=k, length_ms=length, previous=old,
                                   intended=have, verified=have, status="verified", attempts=1,
                                   confidence=recs[k].confidence, reason=recs[k].reason, error="",
                                   source="automatic")
        self.db.record_applied(key, mine)

    def write(self, sid: Optional[int], key: str, path: str, row: Optional[TrackRow], length: int,
              changes: dict[str, int], recs: Optional[dict] = None, source: str = "manual") -> tuple[str, str]:
        check_disk(data_dir(), 50)
        self.db.backup(sid, key, path, length, row.raw if row else {}, source)

        def stage(name: str) -> None:
            st = Status.WRITING if name == "writing" else Status.VERIFYING
            if sid and source == "automatic":
                self.db.set_queue(sid, key, st)
            self._stage(key, st)
        t = self.db.track(key)
        ref = TrackRef(length, t["title"] or "", t["artist"] or "") if t else TrackRef(length)
        out = self.service.write_verified(path, changes, row, stage, ref=ref)
        for k, r in out.results.items():
            m = recs.get(k) if recs else None
            self.db.log_marker(session_id=sid, key=key, marker=k, length_ms=length, previous=r.previous,
                               intended=r.intended, verified=r.actual,
                               status="verified" if r.verified else "failed", attempts=r.attempts,
                               confidence=m.confidence if m else None, reason=m.reason if m else "",
                               error=r.error, source=source)
        for msg in out.errors:
            self.db.event(f"{path}: {msg}", "warning", sid, key)
        if source == "automatic":
            self.db.record_applied(key, {k: out.results[k].actual for k in out.verified})
        else:
            self.db.forget_applied(key, out.verified)       # from now on this is the user's own marker
        if not out.failed:
            return Status.COMPLETED, ""
        names = "; ".join(f"{MARKERS[k].label}: {out.results[k].error}" for k in out.failed)
        return (Status.PARTIAL if out.verified else Status.VERIFY_FAILED,
                f"{len(out.verified)} verified, {len(out.failed)} failed - {names}")

    # -- afterwards -----------------------------------------------------------------
    def _audit(self, sid: int) -> None:
        """Read everything written in this session once more, now that the tool had time to react."""
        self.notify("state", {"state": "auditing"})
        rows = self.db.all("SELECT id, key, marker, intended FROM marker_log WHERE session_id = ? "
                           "AND status = 'verified' AND source = 'automatic' ORDER BY id", (sid,))
        want: dict[str, dict[str, tuple[int, int]]] = {}
        for r in rows:
            want.setdefault(r["key"], {})[r["marker"]] = (r["intended"], r["id"])
        if not want:
            return
        current = self.service.require_store().read_all()
        drift = 0
        for key, markers in want.items():
            have = current.get(key)
            bad = {m: (have.markers_raw[m] if have else None) for m, (v, _) in markers.items()
                   if have is None or any(abs(x[m] - v) > self.s.tolerance_ms or (x[m] < 0) != (v < 0)
                                          for x in have.raw.values())}
            if not bad:
                continue
            drift += 1
            for m, actual in bad.items():
                self.db.run("UPDATE marker_log SET status = 'failed', verified = ?, error = ? WHERE id = ?",
                            (actual, "Changed after it had been verified (seen in the final check)", markers[m][1]))
            self.db.set_queue(sid, key, Status.PARTIAL if len(bad) < len(markers) else Status.VERIFY_FAILED,
                              "Final check: " + ", ".join(MARKERS[m].label for m in bad) + " no longer matches")
        self.db.event(f"Final check of {len(want)} written tracks: "
                      + (f"{drift} no longer match" if drift else "all markers confirmed"),
                      "warning" if drift else "info", sid)

    def progress(self) -> dict:
        if not self.session:
            return {}
        c = self.db.session_counts(self.session)
        c["current"] = list(self.current.values())
        c["rate"] = c["eta_s"] = None
        if len(self._recent) >= 3:
            span = self._recent[-1] - self._recent[0]
            if span > 0:
                c["rate"] = (len(self._recent) - 1) / span * 60
                c["eta_s"] = c["pending"] / c["rate"] * 60
        return c


def restore(service: PlayoutService, db: Database, backup_ids: list[int],
            progress: Callable[[int, int], None] = lambda i, n: None) -> tuple[int, list[str]]:
    """Put back saved marker values, verified like any other write.  Returns (restored, problems)."""
    ok, problems = 0, []
    for i, bid in enumerate(backup_ids):
        progress(i, len(backup_ids))
        b = db.one("SELECT * FROM backups WHERE id = ?", (bid,))
        if b is None:
            continue
        saved = json.loads(b["data"])
        try:
            row = service.require_store().read_track(b["path"])
            if row is None:
                problems.append(f"{b['path']}: {service.info.name} no longer knows this file")
                continue
            target = next(iter(saved.values()), {k: -1 for k in MARKERS})
            db.backup(None, b["key"], b["path"], b["length_ms"], row.raw, "before restore")
            have = row.markers_raw
            changes = {k: normalise_raw(target.get(k)) for k in service.info.markers
                       if any(v[k] != normalise_raw(target.get(k)) for v in row.raw.values())}
            out = service.write_verified(b["path"], changes, row)
            for k, r in out.results.items():
                db.log_marker(session_id=b["session_id"], key=b["key"], marker=k, length_ms=b["length_ms"],
                              previous=have[k], intended=r.intended, verified=r.actual,
                              status="restored" if r.verified else "failed", attempts=r.attempts,
                              error=r.error, source="restore")
            db.forget_applied(b["key"], out.verified)
            if out.failed:
                problems.append(f"{b['path']}: " + "; ".join(out.results[k].error for k in out.failed))
                db.set_track(b["key"], status=Status.VERIFY_FAILED, error="Restore was not verified")
            else:
                ok += 1
                db.set_track(b["key"], status="", error="")
        except StoreError as e:
            problems.append(f"{b['path']}: {e}")
    db.event(f"Restored {ok} track(s), {len(problems)} problem(s)", "warning" if problems else "info")
    return ok, problems
