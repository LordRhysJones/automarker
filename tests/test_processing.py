"""Bulk sessions: planning, failures, interruptions, resuming, restoring, reports."""
import csv
import os
import sqlite3
import subprocess
import sys
import textwrap
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import openpyxl
import pytest

from automarker import reports
from automarker.db import Status
from automarker.library import exclusion
from automarker.processor import BulkProcessor, restore
from tests.helpers import LENGTH, Bench, add_track, analysis, wait_for

MARKS = ("start", "mixstart", "intro", "outro", "mix", "end")


@pytest.fixture
def b(tmp_path):
    return Bench(tmp_path)


# -- normal runs ------------------------------------------------------------------------
def test_full_run_writes_and_verifies(b):
    c = b.run()
    assert (c["completed"], c["updated"], c["failed"], c["pending"]) == (3, 3, 0, 0)
    for i in range(3):
        raw = b.raw(i)
        assert all(raw[k] >= 0 for k in MARKS)
        assert raw["intro"] == 10_000 and raw["end"] == 198_000 and raw["outro"] == LENGTH - 180_000
    assert b.db.one("SELECT state FROM sessions")["state"] == "finished"
    assert Path(b.db.one("SELECT snapshot FROM sessions")["snapshot"]).exists()


def test_second_run_has_nothing_to_do_and_reuses_analysis(b):
    b.run()
    assert b.run()["skipped"] == 3      # unneeded markers do not count as missing
    b.analysed.clear()
    c = b.run("full")
    assert c["completed"] == 3 and c["markers_verified"] == 0 and b.analysed == []
    b.run("reanalyse")
    assert len(b.analysed) == 3


def test_changed_file_is_analysed_again(b):
    b.run()
    b.analysed.clear()
    os.utime(b.files[1], (1, 1))
    b.run("full")
    assert len(b.analysed) == 1


def test_manual_markers_are_preserved(b):
    b.sql("UPDATE tracks2 SET intro = 4321, valid = 1 WHERE fn = ?", b.files[0])
    b.run()
    raw = b.raw(0)
    assert raw["intro"] == 4321 and raw["mix"] > 0
    log = b.db.one("SELECT * FROM marker_log WHERE marker = 'intro' AND key = ?", (b.files[0],))
    assert log["status"] == "preserved"


def test_manual_marker_in_alias_row_is_preserved(b):
    con = sqlite3.connect(b.rb)
    add_track(con, b.files[0][:2] + "\\\\" + b.files[0][3:], intro=4321)
    con.commit()
    con.close()
    b.run()
    assert {v["intro"] for v in b.service.store.read_track(b.files[0]).raw.values()} == {-1, 4321}


def test_automatic_markers_are_replaced_but_later_edits_are_not(b):
    b.run()
    b.sql("UPDATE tracks2 SET outro = 30000 WHERE fn = ?", b.files[0])      # edited by hand afterwards
    a = analysis()
    a.vocals[0][0] = a.strong_vocals[0][0] = 12_000
    b.result = lambda p: b.ok(a)
    b.run("reanalyse")
    assert b.raw(0)["intro"] == 12_000 and b.raw(0)["outro"] == 30_000
    assert b.raw(1)["outro"] == LENGTH - 180_000


def test_preserving_can_be_switched_off(b):
    b.settings.preserve_manual = False
    b.sql("UPDATE tracks2 SET intro = 4321, valid = 1 WHERE fn = ?", b.files[0])
    b.run("full")
    assert b.raw(0)["intro"] == 10_000


def test_only_selected_marker_types_are_written(b):
    b.settings.update_markers = {k: k == "mix" for k in b.settings.update_markers}
    b.run()
    raw = b.raw(0)
    assert raw["mix"] > 0 and all(raw[k] == -1 for k in raw if k != "mix")


def test_low_confidence_waits_for_review(b):
    b.settings.high_confidence, b.settings.medium_confidence = 0.99, 0.99
    c = b.run()
    assert c["markers_review"] >= 6 and c["markers_verified"] == 0 and b.raw(0)["mix"] == -1
    assert "Mix" in b.status(0)["review"]


def test_conflict_with_existing_marker_is_held_back(b):
    """A kept manual Intro behind the calculated Outro must not produce a nonsensical set."""
    b.sql("UPDATE tracks2 SET intro = 185000, valid = 1 WHERE fn = ?", b.files[0])
    b.run()
    assert b.raw(0)["intro"] == 185_000 and b.raw(0)["outro"] == -1 and b.raw(0)["mix"] > 0


# -- failures -----------------------------------------------------------------------------
def test_one_bad_file_does_not_stop_the_rest(b):
    b.result = lambda p: {"ok": False, "error": "Unsupported or corrupted audio file", "retry": False} \
        if "song 01" in p else b.ok()
    c = b.run()
    assert (c["completed"], c["analysis_failed"]) == (2, 1)
    assert b.status(1)["status"] == Status.ANALYSIS_FAILED and "corrupted" in b.status(1)["error"]
    b.result = lambda p: b.ok()
    c = b.run("failed")
    assert (c["total"], c["completed"]) == (1, 1)


def test_analysis_is_retried(b):
    tries = []

    def flaky(p):
        tries.append(p)
        return {"ok": False, "error": "hiccup", "retry": True} if tries.count(p) == 1 else b.ok()
    b.result = flaky
    assert b.run()["completed"] == 3 and len(tries) == 6


def test_partial_completion_is_reported_per_marker(b):
    b.sql("CREATE TRIGGER t AFTER UPDATE OF outro ON tracks2 WHEN NEW.outro <> 999 AND NEW.fn LIKE '%01.mp3' "
          "BEGIN UPDATE tracks2 SET outro = 999 WHERE track_id = NEW.track_id; END")
    c = b.run()
    assert (c["completed"], c["partial"], c["markers_failed"]) == (2, 1, 1)
    assert b.status(1)["status"] == Status.PARTIAL
    log = b.db.one("SELECT * FROM marker_log WHERE status = 'failed'")
    assert (log["marker"], log["intended"], log["verified"], log["attempts"]) == ("outro", 20_000, 999, 4)


def test_final_check_finds_later_changes(b):
    """Something rewrites a marker after it had been verified."""
    b.delay = 0.05

    def notify(kind, info):
        if kind == "state" and info["state"] == "auditing":
            b.sql("UPDATE tracks2 SET mixpoint = 1 WHERE fn = ?", b.files[2])
    b.proc.notify = notify
    c = b.run()
    assert (c["completed"], c["partial"]) == (2, 1) and "Mix" in b.status(2)["error"]


def test_database_outage_waits_and_continues(b):
    b.delay = 0.1
    away = b.rb.with_suffix(".away")
    moved = []

    def result(p):
        if "song 01" in p and not moved:
            for s in ("-wal", "-shm"):
                Path(str(b.rb) + s).unlink(missing_ok=True)
            b.rb.rename(away)
            moved.append(1)
        return b.ok()
    b.result = result
    b.proc.start("missing")
    assert wait_for(lambda: any(i.get("state") == "waiting" for k, i in b.events if k == "state"))
    time.sleep(0.2)
    assert b.counts()["failed"] == 0
    away.rename(b.rb)
    b.proc.thread.join(20)
    assert b.counts()["completed"] == 3


def test_missing_drive_does_not_block_the_library(b):
    b.proc.drive_wait_s = 0.3
    b.sql("INSERT INTO tracks2 (fn) VALUES ('q:\\gone\\a.mp3'), ('q:\\gone\\b.mp3')")
    if os.path.exists("q:\\"):
        pytest.skip("drive Q exists here")
    b.result = lambda p: {"ok": False, "error": "The audio file is missing", "retry": False} \
        if p.startswith("q:") else b.ok()
    c = b.run()
    assert (c["completed"], c["analysis_failed"]) == (3, 2)
    assert "drive q:" in b.db.track("q:\\gone\\a.mp3")["error"].lower()


def test_second_copy_is_refused(b):
    b.delay = 0.3
    other = BulkProcessor(b.service, b.db, b.settings, lambda k, i: seen.append((k, i)))
    seen = []
    b.proc.start("missing")
    assert wait_for(lambda: b.proc.session)
    other.start("missing")
    other.thread.join(5)
    assert any(k == "error" and "Another copy" in i["message"] for k, i in seen)
    b.proc.thread.join(20)


# -- interruption and resuming ----------------------------------------------------------------
def test_pause_stop_resume(tmp_path):
    b = Bench(tmp_path, 8)
    b.delay = 0.05
    b.proc.start("missing")
    assert wait_for(lambda: b.proc.session and b.counts()["completed"] >= 2)
    b.proc.pause()
    time.sleep(0.3)
    n = b.counts()["completed"]
    time.sleep(0.3)
    assert b.counts()["completed"] == n < 8
    b.proc.stop(10)
    sid = b.proc.session
    assert b.db.unfinished_session()["id"] == sid and not b.db.all(
        "SELECT 1 FROM queue WHERE status NOT IN (?, ?)", (Status.PENDING, Status.COMPLETED))
    done = set(b.analysed)
    b.db.close()
    b.open()        # the program is started again
    b.proc.resume_session(b.db.unfinished_session()["id"])
    b.proc.thread.join(20)
    c = b.counts()
    assert c["completed"] == 8 and c["pending"] == 0
    finished_before = {r["key"] for r in b.db.all("SELECT key FROM queue") if r["key"] in done}
    assert len(set(b.analysed) & finished_before) <= 2      # at most the ones in flight


KILL = """
    import os, sys
    sys.path.insert(0, {root!r})
    from pathlib import Path
    from tests.helpers import Bench
    b = Bench(Path({tmp!r}), 4)
    real = b.service.write_verified
    n = []
    def write(*a, **k):
        out = real(*a, **k)
        n.append(1)
        if len(n) == 2:
            os._exit(9)         # power cut: written to RadioBOSS, not yet logged here
        return out
    b.service.write_verified = write
    b.proc.start("missing"); b.proc.thread.join()
"""


def test_crash_between_writing_and_logging(tmp_path):
    root = str(Path(__file__).parent.parent)
    p = subprocess.run([sys.executable, "-c", textwrap.dedent(KILL).format(root=root, tmp=str(tmp_path))],
                       timeout=60, capture_output=True, text=True)
    assert p.returncode == 9, p.stderr
    b = Bench(tmp_path, 4)
    s = b.db.unfinished_session()
    assert s["state"] == "running"
    b.proc.resume_session(s["id"])
    b.proc.thread.join(20)
    c = b.counts()
    assert c["completed"] == 4 and c["markers_verified"] == 4 * len(MARKS)      # none lost, none doubled
    b.run("reanalyse")
    assert b.counts()["markers_preserved"] == 0     # the interrupted track is not mistaken for hand-made


def die_on_02(path, _length):
    if "song 02" in path:
        os._exit(5)
    time.sleep(0.05)
    return Bench.ok(None)


def hang_on_01(path, _length):
    if "song 01" in path:
        time.sleep(60)
    return Bench.ok(None)


@pytest.mark.parametrize("fn,limit,text", [(die_on_02, 420, "crashed"), (hang_on_01, 6, "longer than")])
def test_poisonous_file(b, monkeypatch, fn, limit, text):
    """Real worker processes: one file kills or blocks its process, the others still finish."""
    from automarker import processor
    monkeypatch.setattr(processor.worker, "analyse", fn)
    b.settings.analysis_timeout_s = limit

    def pool():
        if b.proc._pool is None:
            b.proc._pool = ProcessPoolExecutor(2)
        return b.proc._pool
    b.proc._get_pool = pool
    c = b.run(timeout=60)
    assert (c["completed"], c["analysis_failed"]) == (2, 1)
    assert text in b.db.one("SELECT error FROM queue WHERE status = ?", (Status.ANALYSIS_FAILED,))["error"]


# -- backups and reports -----------------------------------------------------------------------
def test_restore_brings_back_every_value(b):
    b.sql("UPDATE tracks2 SET intro = 4321, mixpoint = 2500, valid = 1 WHERE fn = ?", b.files[0])
    b.settings.preserve_manual = False
    before = {k: v.raw for k, v in b.service.store.read_all().items()}
    b.run("full")
    assert b.raw(0)["intro"] == 10_000
    ids = [r["id"] for r in b.db.all("SELECT id FROM backups WHERE session_id = ?", (b.proc.session,))]
    assert restore(b.service, b.db, ids) == (3, [])
    assert {k: v.raw for k, v in b.service.store.read_all().items()} == before


def test_restore_reports_failures(b):
    b.run()
    b.sql("CREATE TRIGGER t BEFORE UPDATE ON tracks2 BEGIN SELECT RAISE(IGNORE); END")
    ids = [r["id"] for r in b.db.all("SELECT id FROM backups")]
    ok, problems = restore(b.service, b.db, ids)
    assert ok == 0 and len(problems) == 3


def test_reports(b, tmp_path):
    con = sqlite3.connect(b.rb)
    con.execute("UPDATE taginfo SET title = '=1+1' WHERE track_id = 1")
    con.commit()
    con.close()
    b.run()
    sid = b.proc.session
    s = dict(reports.summary(b.db, sid))
    assert s["Tracks fully verified"] == 3 and s["Markers written and verified"] == 3 * len(MARKS)
    files = reports.export_csv(b.db, sid, tmp_path / "r.csv")
    rows = list(csv.reader(open(files[1], encoding="utf-8-sig")))
    assert len(rows) == 4 and rows[1][1] == "'=1+1"
    wb = openpyxl.load_workbook(reports.export_xlsx(b.db, sid, tmp_path / "r.xlsx"))
    assert wb.sheetnames == ["Summary", "Tracks", "Markers"] and wb["Markers"].max_row == 1 + 3 * len(MARKS)
    assert wb["Tracks"]["B2"].value == "=1+1" and wb["Tracks"]["B2"].data_type == "s"


def test_exclusions(b):
    s = b.settings
    assert exclusion("z:\\jingles\\a.mp3", 200_000, "", s)
    assert not exclusion("z:\\christmas\\jingle bell rock.mp3", 130_000, "", s)
    assert exclusion("z:\\m\\a.mp3", 20_000, "", s) and exclusion("z:\\m\\a.mp3", 9_000_000, "", s)


def test_twenty_thousand_tracks(tmp_path):
    """Scanning, planning and counting a large library stays quick."""
    b = Bench(tmp_path, 1)
    con = sqlite3.connect(b.rb)
    with con:
        con.executemany("INSERT INTO tracks2 (fn) VALUES (?)", [(f"z:\\big\\{i}.mp3",) for i in range(20_000)])
        con.execute("INSERT INTO taginfo (track_id, title, artist, length) SELECT track_id, fn, 'x', 200000 "
                    "FROM tracks2 WHERE track_id > 1")
    con.close()
    from automarker.library import refresh
    t = time.monotonic()
    refresh(b.service, b.db, b.settings)
    scan = time.monotonic() - t
    sid = b.db.create_session("full", {}, [r["key"] for r in b.db.all("SELECT key FROM tracks")], [], 20_001)
    with b.db.tx() as c:
        c.execute("INSERT INTO marker_log (session_id, key, marker, status) SELECT ?, tracks.key, m.value, 'verified' "
                  "FROM tracks, json_each('[\"start\",\"mix\",\"end\",\"intro\",\"outro\",\"mixstart\"]') m", (sid,))
    t = time.monotonic()
    for _ in range(5):
        b.db.session_counts(sid)
        b.db.next_pending(sid, set(), 2)
    each = (time.monotonic() - t) / 5
    assert scan < 10 and each < 0.25, (scan, each)
