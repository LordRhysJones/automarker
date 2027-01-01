"""Command line access to the same engine the desktop program uses."""
from __future__ import annotations

import argparse
import sys
import time

from .config import Settings, db_path
from .db import Database
from .library import refresh
from .markers import MARKERS, fmt
from .playout import TOOLS, ExportService, StoreError, create
from .processor import MODES, BulkProcessor, restore
from .reports import summary


def main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="automarker")
    p.add_argument("--tool", choices=list(TOOLS), help="use this playout tool instead of the one chosen in the program")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status", help="show the connection to the playout tool")
    q = sub.add_parser("process", help="run a bulk session")
    q.add_argument("--mode", choices=list(MODES), default="missing")
    q.add_argument("--contains", nargs="*", help="only tracks whose path contains one of these texts")
    q.add_argument("--limit", type=int, default=0)
    sub.add_parser("resume", help="continue the last unfinished session")
    r = sub.add_parser("restore", help="restore the markers saved by a session")
    r.add_argument("session", type=int)
    m = sub.add_parser("show", help="show the markers the playout tool holds for a file")
    m.add_argument("path")
    e = sub.add_parser("export", help="write the prepared markers to a file, for tools that import one")
    e.add_argument("path")
    a = p.parse_args(argv)

    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    settings = Settings.load()
    if a.tool:
        settings.playout = a.tool       # for this command only, it is not saved
    elif not settings.playout:
        print("No playout tool is chosen yet, using RadioBOSS. Choose another one with --tool")
        settings.playout = "radioboss"
    service = create(settings)
    name = service.info.name
    service.connect()
    print(f"{name}: {service.state.value}: {service.message}")
    if a.cmd == "status":
        for d in service.diagnostics:
            print(f"  [{'ok' if d.ok else 'info' if d.ok is None else 'FAIL'}] {d.name}: {d.detail}")
        return 0 if service.writable else 1
    if service.store is None:
        return 1
    if a.cmd == "show":
        row = service.store.read_track(a.path)
        if row is None:
            print(f"{name} does not know this file")
            return 1
        for k, v in row.positions().items():
            if k in service.info.markers:
                print(f"  {MARKERS[k].label:10} {fmt(v):>9}   stored {[x[k] for x in row.raw.values()]}")
        return 0
    if a.cmd == "export":
        if not isinstance(service, ExportService):
            print(f"{name} needs no export, markers are written directly")
            return 1
        try:
            print(f"{service.export(a.path)} track(s) written to {a.path}. {service.info.after}")
        except StoreError as problem:
            print(problem)
            return 1
        return 0

    db = Database(db_path(settings.playout))
    if a.cmd == "restore":
        ids = [b["id"] for b in db.all("SELECT id FROM backups WHERE session_id = ?", (a.session,))]
        ok, problems = restore(service, db, ids)
        print(f"Restored and verified {ok} of {len(ids)} tracks")
        print(*problems, sep="\n")
        return 1 if problems else 0

    def notify(kind: str, info: dict) -> None:
        if kind == "track":
            print(f"  {info['status']:24} {info['key'][-80:]}  {info['error']}", flush=True)
        elif kind == "error":
            print("ERROR:", info["message"], flush=True)
    proc = BulkProcessor(service, db, settings, notify)
    if a.cmd == "resume":
        s = db.unfinished_session()
        if s is None:
            print("Nothing to resume")
            return 0
        proc.resume_session(s["id"])
    else:
        keys = None
        if a.contains or a.limit:
            refresh(service, db, settings)
            keys = [r["key"] for r in db.all("SELECT key FROM tracks WHERE present = 1 ORDER BY key")
                    if not a.contains or any(w.lower() in r["key"] for w in a.contains)]
            keys = keys[:a.limit] if a.limit else keys
        proc.start(a.mode, keys)
    try:
        while proc.running:
            time.sleep(0.3)
    except KeyboardInterrupt:
        print("Stopping safely ...")
        proc.stop(60)
    if proc.session:
        for k, v in summary(db, proc.session):
            print(f"  {k}: {v}")
    db.close()
    return 0
