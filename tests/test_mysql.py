"""RadioDJ and SAM Broadcaster against a real MariaDB server.

The server is the portable one in tools/mariadb; without it the database tests are skipped.  The tables are put
together from public sources (docs/PLAYOUT_TOOLS.md), not copied from the real programs.
"""
import re
import shutil
import socket
import subprocess
import time
from pathlib import Path

import pymysql
import pytest

from automarker.config import Settings
from automarker.markers import encode
from automarker.playout import ConflictError, ConnectionState, StoreError
from automarker.playout.cues import CueText, RadioDJCues, SamCues
from automarker.playout.mysql import RadioDJService, SamService

from .helpers import LENGTH, Bench

SERVER = next(iter(Path(__file__).parents[1].glob("tools/mariadb/*/bin/mariadbd.exe")), None)
SEEN = [    # literal values posted by RadioDJ users
    "&sta=0.0999319727891156&xta=344.551541950113&end=405.268684807256&fin=0&fou=0",
    "&int=18.1286196145125&pin=11.9914654195011&pou=15.7954053287982&hin=33.4794671201814&hou=38.3040192743764"
    "&out=146.344744897959&xta=177.690385487528&end=178.808571428571&fin=0&fou=1.11818594104309",
    "&sta=0.246&int=62.883&out=223.242&xta=237.970&end=239.193&fin=0&fou=1.223"]


# -- the text formats, no server needed ------------------------------------------------------------
def test_radiodj_text_is_understood():
    p = RadioDJCues.decode(SEEN[1], 180_000)
    assert p == {"start": None, "intro": 18_129, "outro": 146_345, "mix": 177_690, "end": 178_809, "hookin": 33_479,
                 "hookout": 38_304, "fadein": None, "fadeout": 178_809 - 1118}


def test_radiodj_keeps_everything_it_was_not_asked_to_change():
    new = RadioDJCues.encode(SEEN[1], {"intro": 12_340}, 180_000)
    assert new == "&sta=0".join([SEEN[1].replace("18.1286196145125", "12.34"), ""])     # sta is always written
    assert RadioDJCues.encode(SEEN[2] + "&zzz=a b", {"mix": 230_000}, 240_000) == \
        SEEN[2].replace("237.970", "230") + "&zzz=a b"


def test_radiodj_fades_are_lengths_and_follow_start_and_end():
    text = RadioDJCues.encode("", {"start": 500, "fadein": 2500, "fadeout": 190_000, "end": 198_000, "mix": 194_000}, LENGTH)
    c = CueText(text)
    assert [c.get(k) for k in ("sta", "fin", "fou", "end", "xta")] == [0.5, 2.0, 8.0, 198.0, 194.0]
    moved = RadioDJCues.encode(text, {"start": 1000, "end": 196_000}, LENGTH)
    c = CueText(moved)
    assert (c.get("fin"), c.get("fou")) == (1.5, 6.0)
    assert RadioDJCues.decode(moved, LENGTH)["fadeout"] == 190_000


def test_radiodj_unset_uses_neutral_values():
    text = RadioDJCues.encode(SEEN[2], {k: None for k in ("start", "intro", "outro", "mix", "end", "fadeout")}, 240_000)
    assert text == "&xta=240&end=240&fin=0&fou=0".replace("&xta", "&sta=0&xta")
    assert not any(RadioDJCues.decode(text, 240_000).values())


def test_first_occurrence_wins_and_rubbish_is_survived():
    assert RadioDJCues.decode("&int=5&int=9&end=nan&xta=&sta=1e99", 100_000)["intro"] == 5000
    assert not any(RadioDJCues.decode("total nonsense", 100_000).values())
    assert RadioDJCues.decode("&int=5,5", 100_000)["intro"] == 5500


def test_sam_text():
    assert SamCues.decode("&c=1232&e=241788&i=25425&o=235141", 245_000) == \
        {"start": 1232, "end": 241_788, "intro": 25_425, "outro": 235_141, "mix": None}
    old = "&x=-3000&fie=1&fit=1042&fil=80&foe=1&fot=1146&fol=90"
    assert SamCues.decode(old, 200_000)["mix"] == 197_000
    new = SamCues.encode(old, {"mix": 190_000, "intro": 9000}, 200_000)
    assert new == "&x=190000&fie=1&fit=1042&fil=80&foe=1&fot=1146&fol=90&xf=1&i=9000"
    assert SamCues.decode("&xf=2&x=5000", 200_000)["mix"] is None       # SAM finds the point by itself
    assert SamCues.encode("", {"start": 0, "intro": None}, 200_000) == ""


# -- a real server -----------------------------------------------------------------------------------
@pytest.fixture(scope="session")
def server(tmp_path_factory):
    if SERVER is None:
        pytest.skip("tools/mariadb is not there")
    data = tmp_path_factory.mktemp("maria") / "data"
    subprocess.run([str(SERVER.with_name("mariadb-install-db.exe")), f"--datadir={data}", "--password=root"], check=True,
                   capture_output=True, timeout=120)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    p = subprocess.Popen([str(SERVER), f"--datadir={data}", f"--port={port}", "--bind-address=127.0.0.1",
                          "--innodb-buffer-pool-size=32M", "--console"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    login = dict(host="127.0.0.1", port=port, user="root", password="root", autocommit=True)
    for _ in range(150):
        try:
            pymysql.connect(**login).close()
            break
        except pymysql.MySQLError:
            time.sleep(0.2)
    yield login
    pymysql.connect(**login).cursor().execute("SHUTDOWN")
    p.wait(30)
    shutil.rmtree(data, ignore_errors=True)


RADIODJ = """CREATE TABLE songs (ID int NOT NULL AUTO_INCREMENT PRIMARY KEY, path varchar(255) NOT NULL UNIQUE,
  enabled int NOT NULL DEFAULT 1, date_played datetime DEFAULT '2002-01-01 00:00:01', count_played mediumint DEFAULT 0,
  song_type tinyint NOT NULL DEFAULT 0, id_subcat int DEFAULT 1, id_genre int DEFAULT 1, weight double DEFAULT 50,
  duration double NOT NULL, original_duration double NOT NULL DEFAULT 0, cue_times varchar(255) NOT NULL,
  artist varchar(255), title varchar(255), album varchar(255), bpm varchar(10) DEFAULT '', comments text)
  ENGINE={engine} DEFAULT CHARSET={charset}"""
SAM = """CREATE TABLE songlist (ID mediumint NOT NULL AUTO_INCREMENT PRIMARY KEY, filename varchar(255) NOT NULL,
  artist varchar(255), title varchar(255), album varchar(255), genre varchar(20), duration mediumint NOT NULL,
  songtype char(1) DEFAULT 'S', xfade varchar(50) NOT NULL DEFAULT '') ENGINE=MyISAM DEFAULT CHARSET=latin1"""


class SqlBench(Bench):
    """The processing bench with a MySQL tool instead of RadioBOSS."""
    def __init__(self, tmp, login, service, create, rows, **settings):
        self.login, self.make = dict(login), service
        self.login["database"] = f"t{time.time_ns()}"
        con = pymysql.connect(**login)
        con.cursor().execute(f"CREATE DATABASE {self.login['database']}")
        con.close()
        self.sql(create)
        self.rows = rows
        super().__init__(tmp, 3, **settings)
        self.settings.playout = service.info.id
        o = {k: str(self.login[k]) for k in ("host", "port", "user", "database")}
        self.settings.tools = {service.info.id: o}
        self.settings.set_tool_secret(service.info.id, "password", "root")
        for i, f in enumerate(self.files):
            rows(self, i, f)
        self.open()

    def open(self):
        super().open()
        if self.settings.tools:
            self.service = self.proc.service = self.make(self.settings)
            self.service.connect()

    def sql(self, text, *args):
        con = pymysql.connect(**self.login, cursorclass=pymysql.cursors.DictCursor)
        try:
            with con.cursor() as c:
                c.execute(text, args)
                return c.fetchall()
        finally:
            con.close()

    def raw(self, i):
        return self.service.store.read_track(self.files[i]).markers_raw


def radiodj_row(b, i, f):
    b.sql("INSERT INTO songs (path, duration, original_duration, cue_times, artist, title, count_played) "
          "VALUES (%s, 199, 200, '&sta=0&xta=199&end=200&fin=0&fou=1', 'Björk', %s, 7)",
          f if i else f.upper().replace("\\", "/"), f"Title {i}")


@pytest.fixture(params=[("InnoDB", "utf8mb4"), ("MyISAM", "latin1")], ids=["innodb", "myisam"])
def dj(tmp_path, server, request):
    b = SqlBench(tmp_path, server, RadioDJService, RADIODJ.format(engine=request.param[0], charset=request.param[1]),
                 radiodj_row)
    yield b
    b.db.close()


def test_connects_and_finds_the_database(dj):
    assert dj.service.state == ConnectionState.CONNECTED, dj.service.message
    dj.settings.tools["radiodj"]["database"] = ""
    other = dj.service.connect()
    names = dj.service.message
    assert other == ConnectionState.CONNECTED or "Several" in names and dj.login["database"] in names


def test_wrong_password_is_explained_and_never_shown(dj):
    dj.settings.set_tool_secret("radiodj", "password", "hunter2")
    assert dj.service.connect() == ConnectionState.ERROR
    assert "denied" in dj.service.message.lower()
    assert "hunter2" not in dj.service.message + str(dj.service.diagnostics) + str(dj.settings.without_secrets())
    assert "password_enc" not in str(dj.settings.without_secrets())


def test_existing_cues_are_kept_unless_the_user_decides_otherwise(dj):
    before = dj.sql("SELECT * FROM songs")
    c = dj.run("missing")
    assert c["completed"] == 3
    after = dj.sql("SELECT * FROM songs")
    for old, new in zip(before, after):
        assert CueText(new["cue_times"]).get("xta") == 199          # RadioDJ's own value
        assert CueText(new["cue_times"]).get("int") == 10           # was missing


def test_whole_library_written_and_read_back(dj):
    dj.settings.preserve_manual = False
    before = dj.sql("SELECT * FROM songs ORDER BY ID")
    c = dj.run("missing")
    assert c["completed"] == 3 and c["markers_failed"] == 0 and c["markers_verified"] >= 12
    after = dj.sql("SELECT * FROM songs ORDER BY ID")
    for i, (old, new) in enumerate(zip(before, after)):
        cue = CueText(new["cue_times"])
        row = dj.service.store.read_track(dj.files[i])
        pos = row.positions()
        assert cue.get("xta") * 1000 == pos["mix"] and cue.get("int") == 10.0
        # the playing time counted up to the next start before (199), so it still does
        assert new["duration"] == pytest.approx(cue.get("end") - cue.get("sta")) or \
            new["duration"] == pytest.approx(cue.get("xta") - cue.get("sta"))
        same = {k: v for k, v in old.items() if k not in ("cue_times", "duration")}
        assert same == {k: new[k] for k in same}
    n = dj.db.one("SELECT count(*) n FROM marker_log")["n"]
    dj.run("missing")       # nothing left to do
    assert dj.counts()["eligible"] == 0 and dj.db.one("SELECT count(*) n FROM marker_log")["n"] == n


def test_restore_brings_back_every_value(dj):
    from automarker.processor import restore
    dj.settings.preserve_manual = False
    before = [dj.raw(i) for i in range(3)]
    dj.run("full")
    assert [dj.raw(i) for i in range(3)] != before
    ok, problems = restore(dj.service, dj.db, [r["id"] for r in dj.db.all("SELECT id FROM backups")])
    assert (ok, problems) == (3, [])
    assert [dj.raw(i) for i in range(3)] == before
    assert {r["duration"] for r in dj.sql("SELECT duration FROM songs")} == {199.0}


def test_snapshot_is_a_working_sql_file(dj):
    dj.settings.preserve_manual = False
    before = dj.sql("SELECT ID, cue_times, duration FROM songs ORDER BY ID")
    dj.run("full")
    file = Path(dj.db.one("SELECT snapshot FROM sessions")["snapshot"])
    assert file.suffix == ".sql"
    for line in file.read_text("utf-8").splitlines():
        if line and not line.startswith("--"):
            dj.sql(line)
    assert dj.sql("SELECT ID, cue_times, duration FROM songs ORDER BY ID") == before


def test_edit_in_radiodj_is_not_overwritten(dj):
    row = dj.service.store.read_track(dj.files[1])
    dj.sql("UPDATE songs SET cue_times = '&sta=0&xta=150&end=200&fin=0&fou=0' WHERE ID = 2")
    out = dj.service.write_verified(dj.files[1], {"mix": encode("mix", 190_000, LENGTH)}, row)
    assert out.failed == ["mix"] and "edited in RadioDJ" in out.results["mix"].error
    assert dj.raw(1)["mix"] == encode("mix", 150_000, LENGTH)


def test_change_in_the_last_moment_is_noticed(dj, monkeypatch):
    store = dj.service.store
    real = store.cues.encode

    def meanwhile(*a):
        dj.sql("UPDATE songs SET cue_times = CONCAT(cue_times, '&zz=1') WHERE ID = 2")
        return real(*a)
    monkeypatch.setattr(store, "cues", type("C", (), {"encode": staticmethod(meanwhile), "decode": store.cues.decode}))
    with pytest.raises(ConflictError):
        store.write_markers(dj.files[1], {"intro": 5000}, None)
    assert CueText(dj.sql("SELECT cue_times c FROM songs WHERE ID = 2")[0]["c"]).get("int") is None


def test_value_altered_by_the_database_is_never_called_verified(dj):
    dj.sql("CREATE TRIGGER t BEFORE UPDATE ON songs FOR EACH ROW SET NEW.cue_times = "
           "REPLACE(NEW.cue_times, '&int=10', '&int=11')")
    dj.settings.preserve_manual = False
    c = dj.run("full")
    assert c["partial"] == 3 and c["completed"] == 0 and c["markers_failed"] == 3


def test_text_that_does_not_fit_is_refused(dj):
    dj.sql("UPDATE songs SET cue_times = CONCAT(cue_times, '&q=', REPEAT('x', 210)) WHERE ID = 2")
    dj.service.connect()
    before = dj.sql("SELECT cue_times c FROM songs WHERE ID = 2")
    with pytest.raises(StoreError, match="room for 255"):
        dj.service.store.write_markers(dj.files[1], {"intro": 5000, "outro": 20_000})
    assert dj.sql("SELECT cue_times c FROM songs WHERE ID = 2") == before


def test_account_that_may_only_read(dj):
    dj.sql(f"CREATE OR REPLACE USER 'look'@'%%' IDENTIFIED BY 'x'")
    dj.sql(f"GRANT SELECT ON {dj.login['database']}.* TO 'look'@'%%'")
    dj.settings.tools["radiodj"]["user"] = "look"
    dj.settings.set_tool_secret("radiodj", "password", "x")
    assert dj.service.connect() == ConnectionState.READ_ONLY
    assert not dj.service.writable


def test_unknown_layout_and_other_types_of_items(dj):
    dj.sql("UPDATE songs SET song_type = 4 WHERE ID = 3")
    dj.settings.preserve_manual = False
    assert dj.run("full")["eligible"] == 2
    dj.sql("ALTER TABLE songs DROP COLUMN duration")
    assert dj.service.connect() == ConnectionState.ERROR and "duration" in dj.service.message


def test_file_radiodj_does_not_have(dj):
    out = dj.service.write_verified("c:\\elsewhere\\x.mp3", {"intro": 1000}, None)
    assert out.failed == ["intro"] and "does not have this file" in out.results["intro"].error
    assert len(dj.sql("SELECT ID FROM songs")) == 3


def test_sam(tmp_path, server):
    def row(b, i, f):
        b.sql("INSERT INTO songlist (filename, duration, title, artist, songtype, xfade) VALUES (%s, %s, 'T', 'A', %s, %s)",
              f, LENGTH, "J" if i == 2 else "S", "&fie=1&fit=1042" if i else "")
    b = SqlBench(tmp_path, server, SamService, SAM, row, preserve={"sam": False})
    assert b.service.state == ConnectionState.CONNECTED, b.service.message
    c = b.run("missing")
    # the real table's column is unknown; with 50 characters not everything fits, which must be reported, not cut off
    got = [r["xfade"] for r in b.sql("SELECT xfade FROM songlist ORDER BY ID")]
    assert c["eligible"] == 2 and not re.search(r"[a-z]=$", "".join(got))
    b.sql("ALTER TABLE songlist MODIFY xfade varchar(255) NOT NULL DEFAULT ''")
    b.service.connect()
    c = b.run("full")
    assert c["completed"] == 2 and c["markers_failed"] == 0
    text = b.sql("SELECT xfade FROM songlist WHERE ID = 2")[0]["xfade"]
    assert text.startswith("&fie=1&fit=1042&") and "&xf=1" in text and "&i=10000" in text
    b.db.close()
