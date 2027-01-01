"""Marker translation, database access and the write / read back / retry cycle."""
import sqlite3
import threading
import time

import pytest

from automarker.config import Settings
from automarker.markers import MARKERS, decode, encode, validate
from automarker.playout import ConflictError, UnsupportedStorage, path_key
from automarker.playout.radioboss import RadioBossStore
from automarker.playout.radioboss.api import ApiError
from tests.helpers import LENGTH, Bench, add_track


@pytest.fixture
def b(tmp_path):
    return Bench(tmp_path)


# -- translation ------------------------------------------------------------------
@pytest.mark.parametrize("key", list(MARKERS))
def test_round_trip(key):
    for pos in (0, 1, 12_345, LENGTH):
        assert decode(key, encode(key, pos, LENGTH), LENGTH) == pos
    assert encode(key, None, LENGTH) == -1 and decode(key, None, LENGTH) is None


def test_end_based_markers_count_from_the_end():
    """Values seen in Track Tool for the 60 s probe file."""
    assert decode("outro", 20_000, 60_000) == 40_000
    assert decode("mix", 8_000, 60_000) == 52_000
    assert decode("fadeout", 14_000, 60_000) == 46_000
    assert decode("intro", 10_000, 60_000) == 10_000 and decode("end", 58_000, 60_000) == 58_000


def test_out_of_range_is_refused():
    for bad in (-1, LENGTH + 1):
        with pytest.raises(ValueError):
            encode("intro", bad, LENGTH)


def test_validation():
    good = dict(start=100, mixstart=100, intro=5000, outro=180_000, mix=190_000, end=195_000)
    assert validate(good, LENGTH) == []
    assert validate({**good, "intro": 181_000}, LENGTH)
    assert validate({**good, "mix": 196_000}, LENGTH)
    assert validate({"mixstart": 500}, LENGTH)


def test_path_key():
    assert path_key("Z:\\\\ÄRTIST\\Song.MP3") == "z:\\ärtist\\song.mp3"
    assert path_key("//Server/Share/A.mp3") == "\\\\server\\share\\a.mp3"


# -- store --------------------------------------------------------------------------
def test_write_changes_only_marker_columns(b):
    before = b.sql("SELECT * FROM tracks2 WHERE fn = ?", b.files[1])
    other = b.sql("SELECT * FROM taginfo")
    b.service.store.write_markers(b.files[0], {"intro": 5000})
    assert b.raw(0)["intro"] == 5000
    assert b.sql("SELECT playcount, rating FROM tracks2 WHERE fn = ?", b.files[0]) == [(7, 4)]
    assert b.sql("SELECT * FROM tracks2 WHERE fn = ?", b.files[1]) == before
    assert b.sql("SELECT * FROM taginfo") == other


def test_hooks_are_stored_as_text(b):
    b.service.store.write_markers(b.files[0], {"hookin": 5000, "intro": 3000})
    assert b.sql("SELECT typeof(hookin), typeof(intro) FROM tracks2 WHERE fn = ?", b.files[0]) == [("text", "integer")]


def test_alias_rows_are_kept_in_step(b):
    alias = b.files[0][:2] + "\\\\" + b.files[0][3:]
    con = sqlite3.connect(b.rb)
    add_track(con, alias)
    con.commit()
    con.close()
    row = b.service.store.read_track(b.files[0])
    assert len(row.rows) == 2
    out = b.service.write_verified(b.files[0], {"mix": 4000}, row)
    assert out.verified == ["mix"]
    assert [r[0] for r in b.sql("SELECT mixpoint FROM tracks2 WHERE fn IN (?, ?)", b.files[0], alias)] == [4000, 4000]


def test_unknown_file_gets_a_new_row(b):
    out = b.service.write_verified("Z:\\New\\Song.mp3", {"intro": 1000}, None)
    assert out.verified == ["intro"]
    assert b.sql("SELECT intro, outro, valid FROM tracks2 WHERE fn = ?", "z:\\new\\song.mp3") == [(1000, -1, 1)]


def test_unknown_layout_is_refused(b):
    b.sql("UPDATE version SET ver = 13")
    with pytest.raises(UnsupportedStorage):
        RadioBossStore(b.rb).check_schema()


def test_conflicting_edit_is_not_overwritten(b):
    row = b.service.store.read_track(b.files[0])
    b.sql("UPDATE tracks2 SET intro = 7777, valid = 1 WHERE fn = ?", b.files[0])    # the user, in Track Tool
    with pytest.raises(ConflictError):
        b.service.store.write_markers(b.files[0], {"intro": 5000}, row.raw)
    out = b.service.write_verified(b.files[0], {"intro": 5000}, row)
    assert out.failed == ["intro"] and out.results["intro"].actual == 7777 and b.raw(0)["intro"] == 7777


def test_snapshot_while_open(b, tmp_path):
    con = sqlite3.connect(b.rb)
    con.execute("UPDATE tracks2 SET playcount = 8")
    con.commit()
    copy = b.service.store.snapshot(tmp_path / "s" / "copy.db")
    assert sqlite3.connect(copy).execute("SELECT max(playcount) FROM tracks2").fetchone() == (8,)
    con.close()


# -- verification ---------------------------------------------------------------------
CHANGES = {"start": 500, "intro": 10_000, "outro": 20_000, "mix": 5000, "end": 198_000}


def test_silently_altered_marker_is_caught(b):
    """The database accepts the write but stores something else: 4 verified + 1 failed."""
    b.sql("CREATE TRIGGER t AFTER UPDATE OF outro ON tracks2 WHEN NEW.outro <> 999 "
          "BEGIN UPDATE tracks2 SET outro = 999 WHERE track_id = NEW.track_id; END")
    out = b.service.write_verified(b.files[0], CHANGES, b.service.store.read_track(b.files[0]))
    assert sorted(out.verified) == ["end", "intro", "mix", "start"] and out.failed == ["outro"]
    r = out.results["outro"]
    assert (r.intended, r.actual, r.attempts) == (20_000, 999, 4) and "999" in r.error


def test_write_that_does_nothing_is_caught(b):
    b.sql("CREATE TRIGGER t BEFORE UPDATE ON tracks2 BEGIN SELECT RAISE(IGNORE); END")
    out = b.service.write_verified(b.files[0], CHANGES, b.service.store.read_track(b.files[0]))
    assert not out.verified and len(out.failed) == 5


def test_retry_succeeds_when_the_lock_goes_away(b):
    row = b.service.store.read_track(b.files[0])
    lock = sqlite3.connect(b.rb, isolation_level=None, check_same_thread=False)
    lock.execute("BEGIN IMMEDIATE")
    threading.Timer(0.35, lambda: lock.execute("ROLLBACK")).start()
    out = b.service.write_verified(b.files[0], CHANGES, row)
    assert not out.failed and out.attempts > 1 and out.errors
    assert b.raw(0)["mix"] == 5000


def test_permanent_lock_is_reported(b):
    row = b.service.store.read_track(b.files[0])
    lock = sqlite3.connect(b.rb, isolation_level=None)
    lock.execute("BEGIN IMMEDIATE")
    t = time.monotonic()
    out = b.service.write_verified(b.files[0], CHANGES, row)
    assert len(out.failed) == 5 and out.attempts == 4 and "locked" in out.results["mix"].error
    assert time.monotonic() - t < 5
    lock.close()
    assert b.raw(0)["mix"] == -1


def test_tolerance_never_accepts_unset(b):
    b.settings.tolerance_ms = 50
    b.sql("CREATE TRIGGER t AFTER UPDATE OF cuein ON tracks2 WHEN NEW.cuein <> -1 "
          "BEGIN UPDATE tracks2 SET cuein = -1 WHERE track_id = NEW.track_id; END")
    out = b.service.write_verified(b.files[0], {"start": 0}, b.service.store.read_track(b.files[0]))
    assert out.failed == ["start"]


def test_markers_survive_a_new_connection_and_checkpoint(b):
    b.service.write_verified(b.files[0], CHANGES, b.service.store.read_track(b.files[0]))
    b.sql("PRAGMA wal_checkpoint(TRUNCATE)")
    row = RadioBossStore(b.rb).read_track(b.files[0])
    assert {k: row.markers_raw[k] for k in CHANGES} == CHANGES


class Api:
    def __init__(self, answer):
        self.answer = answer

    def read_markers(self, _path):
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


@pytest.mark.parametrize("trusted,failed", [(True, ["mix"]), (False, [])])
def test_running_program_disagrees(b, trusted, failed):
    b.service.api, b.service.api_trusted = Api({"mix": 1, "intro": 10_000}), trusted
    out = b.service.write_verified(b.files[0], CHANGES, b.service.store.read_track(b.files[0]))
    assert out.failed == failed and out.api_checked and (out.errors or trusted)


def test_api_failure_does_not_undo_verification(b):
    b.service.api, b.service.api_trusted = Api(ApiError("gone")), True
    out = b.service.write_verified(b.files[0], CHANGES, b.service.store.read_track(b.files[0]))
    assert not out.failed and "API check skipped" in out.errors[0]


# -- settings ---------------------------------------------------------------------------
def test_settings_round_trip_and_damage(tmp_path):
    p = tmp_path / "settings.json"
    s = Settings(workers=5, folders=["Z:\\Ä"])
    s.api_password = "sécret"
    s.save(p)
    assert "sécret" not in p.read_text("utf-8")
    t = Settings.load(p)
    assert (t.workers, t.folders, t.api_password) == (5, ["Z:\\Ä"], "sécret")
    p.write_text("{broken", "utf-8")
    assert Settings.load(p).workers == Settings().workers and p.with_suffix(".unreadable.json").exists()
