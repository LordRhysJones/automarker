"""Completion reports: on screen, CSV and Excel."""
from __future__ import annotations

import csv
import json
import os
from pathlib import Path

from .db import Database, Status
from .markers import MARKERS, decode, fmt
from .processor import MODES

TRACK_HEAD = ["Artist", "Title", "File", "Result", "Analysed", "Confidence", "Markers verified",
              "Markers failed", "Needs review", "Message", "Finished"]
MARKER_HEAD = ["Time", "Artist", "Title", "File", "Marker", "Previous", "Intended", "Read back",
               "Status", "Attempts", "Confidence", "Reason", "Error", "Source",
               "Previous (raw)", "Intended (raw)", "Verified (raw)"]


def hms(seconds: float) -> str:
    s = int(round(seconds))
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"


def summary(db: Database, sid: int) -> list[tuple[str, object]]:
    s = db.one("SELECT * FROM sessions WHERE id = ?", (sid,))
    c = db.session_counts(sid)
    done = c["completed"] + c["partial"] + c["failed"]
    return [
        ("Mode", MODES.get(s["mode"], s["mode"])), ("Started", s["started"]),
        ("Finished", s["finished"] or f"not finished ({s['state']})"),
        ("Tracks discovered", s["discovered"]), ("Tracks eligible", c["eligible"]),
        ("Tracks analysed", c["analysed"]), ("Tracks updated", c["updated"]),
        ("Tracks fully verified", c["completed"]), ("Tracks partially completed", c["partial"]),
        ("Tracks that failed analysis", c["analysis_failed"]),
        ("Tracks that failed verification", c["verify_failed"]), ("Tracks skipped", c["skipped"]),
        ("Tracks waiting", c["pending"]),
        ("Tracks requiring attention", c["partial"] + c["failed"] + c["review"]),
        ("Markers written and verified", c["markers_verified"]), ("Markers that failed", c["markers_failed"]),
        ("Markers already correct", c["markers_unchanged"]), ("Manual markers preserved", c["markers_preserved"]),
        ("Markers held for review", c["markers_review"]),
        ("Processing time", hms(s["active_s"] or 0)),
        ("Average per track", f"{(s['active_s'] or 0) / done:.1f} s" if done else "–"),
    ]


def track_rows(db: Database, sid: int) -> list[list]:
    counts: dict[str, dict[str, int]] = {}
    for r in db.all("SELECT key, status, count(*) n FROM marker_log WHERE session_id = ? AND source <> 'restore' "
                    "GROUP BY key, status", (sid,)):
        counts.setdefault(r["key"], {})[r["status"]] = r["n"]
    out = []
    for r in db.all("SELECT q.*, t.artist, t.title, t.path, t.confidence, t.review FROM queue q "
                    "LEFT JOIN tracks t ON t.key = q.key WHERE q.session_id = ? ORDER BY q.position", (sid,)):
        c = counts.get(r["key"], {})
        skipped = r["status"] == Status.SKIPPED
        out.append([r["artist"] or "", r["title"] or "", r["path"] or r["key"], r["status"],
                    "yes" if r["analysed"] else "no", None if skipped else r["confidence"],
                    c.get("verified", 0), c.get("failed", 0), "" if skipped else r["review"] or "",
                    r["error"] or "", r["finished"] or ""])
    return out


def marker_rows(db: Database, sid: int | None = None, key: str | None = None, limit: int = 1_000_000) -> list[list]:
    where, args = [], []
    if sid is not None:
        where.append("m.session_id = ?")
        args.append(sid)
    if key is not None:
        where.append("m.key = ?")
        args.append(key)
    sql = ("SELECT m.*, t.artist, t.title, t.path FROM marker_log m LEFT JOIN tracks t ON t.key = m.key "
           + ("WHERE " + " AND ".join(where) if where else "") + " ORDER BY m.id DESC LIMIT ?")
    out = []
    for r in db.all(sql, (*args, limit)):
        m, n = r["marker"], r["length_ms"] or 0
        label = MARKERS[m].label
        pos = [fmt(decode(m, r[c], n)) if r[c] is not None else "not found"
               for c in ("previous", "intended", "verified")]
        out.append([r["at"], r["artist"] or "", r["title"] or "", r["path"] or r["key"], label, *pos, r["status"],
                    r["attempts"], r["confidence"], r["reason"] or "", r["error"] or "", r["source"],
                    r["previous"], r["intended"], r["verified"]])
    return out


def _safe(v):
    """Song titles such as '=1+1' must not turn into spreadsheet formulas."""
    return "'" + v if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r") else v


def export_csv(db: Database, sid: int, path: Path) -> list[Path]:
    """Three files: summary, tracks and markers."""
    path = Path(path)
    parts = [("summary", ["Item", "Value"], summary(db, sid)), ("tracks", TRACK_HEAD, track_rows(db, sid)),
             ("markers", MARKER_HEAD, marker_rows(db, sid))]
    written = []
    for name, head, rows in parts:
        p = path.with_name(f"{path.stem}-{name}.csv")
        with open(p, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(head)
            w.writerows([_safe(v) for v in row] for row in rows)
        written.append(p)
    return written


def export_xlsx(db: Database, sid: int, path: Path) -> Path:
    from openpyxl import Workbook
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter
    wb = Workbook()
    head_font, fill = Font(bold=True, color="FFFFFF"), PatternFill("solid", fgColor="1F2A37")
    colors = {Status.COMPLETED: "C6EFCE", "verified": "C6EFCE", Status.PARTIAL: "FFEB9C", "review": "FFEB9C",
              Status.VERIFY_FAILED: "FFC7CE", Status.ANALYSIS_FAILED: "FFC7CE", "failed": "FFC7CE"}
    sheets = [("Summary", ["Item", "Value"], summary(db, sid), None),
              ("Tracks", TRACK_HEAD, track_rows(db, sid), 3), ("Markers", MARKER_HEAD, marker_rows(db, sid), 8)]
    for i, (name, head, rows, status_col) in enumerate(sheets):
        ws = wb.active if i == 0 else wb.create_sheet()
        ws.title = name
        ws.append(head)
        for cell in ws[1]:
            cell.font, cell.fill = head_font, fill
        for row in rows:
            ws.append([ILLEGAL_CHARACTERS_RE.sub("", v) if isinstance(v, str) else v for v in row])
            for cell in ws[ws.max_row]:
                if cell.data_type == "f":       # a title starting with "=" is text, not a formula
                    cell.data_type = "s"
            if status_col is not None and row[status_col] in colors:
                ws.cell(ws.max_row, status_col + 1).fill = PatternFill("solid", fgColor=colors[row[status_col]])
        for j, h in enumerate(head, 1):
            if h == "Confidence":
                for cell in ws[get_column_letter(j)][1:]:
                    cell.number_format = "0%"
            longest = max([len(str(h))] + [len(str(r[j - 1])) for r in rows[:300] if r[j - 1] is not None])
            ws.column_dimensions[get_column_letter(j)].width = min(60, longest + 2)
        ws.freeze_panes = "A2"
        if i and rows:
            ws.auto_filter.ref = ws.dimensions
    path = Path(path)
    wb.save(path)
    return path


def session_settings(db: Database, sid: int) -> dict:
    return json.loads(db.one("SELECT settings FROM sessions WHERE id = ?", (sid,))["settings"] or "{}")


def default_name(sid: int) -> str:
    return os.path.join(os.path.expanduser("~"), "Documents", f"AutoMarker report {sid}")
