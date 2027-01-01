"""mAirList, PlayIt Live and the tools that import a file."""
import json
import os
import shutil
import subprocess
import threading
import xml.etree.ElementTree as ET
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from automarker.markers import decode, encode
from automarker.playout import (TOOLS, ConnectionState, CsvService, MyriadService, StationPlaylistService, StoreError,
                                TrackRef, create)
from automarker.playout.export import PlayItCsvService, parse_time, read_list
from automarker.playout.mairlist import MairListService
from automarker.playout.playitlive import PlayItService
from automarker.processor import restore

from .helpers import LENGTH, Bench


class ToolBench(Bench):
    def __init__(self, tmp, service, options=None, folders=True, **settings):
        self.make = None
        super().__init__(tmp, 3, **settings)
        self.make = service
        self.settings.playout = service.info.id
        self.settings.tools = {service.info.id: options or {}}
        if folders:
            self.settings.folders = [str(self.music)]
        self.open()

    def open(self):
        super().open()
        if self.make:
            self.service = self.proc.service = self.make(self.settings)
            self.service.connect()

    def pos(self, i):
        return self.service.store.read_track(self.files[i]).positions()


def test_every_tool_can_be_created():
    from automarker.config import Settings
    assert len(TOOLS) == 9
    for name, cls in TOOLS.items():
        s = create(Settings(playout=name))
        assert type(s) is cls and s.info.id == name and s.info.markers and s.info.how
        assert not s.writable
    assert [n for n, c in TOOLS.items() if c.info.tested] == ["radioboss"]


# -- mAirList ------------------------------------------------------------------------------------------
SAMPLE = '''<?xml version="1.0" encoding="UTF-8"?>\r
<PlaylistItem Class="File">\r
  <Title>Gefährlich &amp; schön</Title>\r
  <Artist>X</Artist>\r
  <Duration>200.000</Duration>\r
  <Amplification>5,97169828414917</Amplification>\r
  <!-- mine -->\r
  <Attributes>\r
    <Item>\r
      <Name>Jahr</Name>\r
      <Value>2004</Value>\r
    </Item>\r
  </Attributes>\r
  <Markers>\r
    <Marker Type="CueIn" Position="0.000"/>\r
    <Marker Type="Ramp1" Position="1.790"/>\r
    <Marker Type="Anchor" Position="3.000"/>\r
    <Marker Type="StartNext" Position="190.300"/>\r
    <Marker Type="CueOut" Position="199.539"/>\r
  </Markers>\r
  <Unknown a="1"><b/></Unknown>\r
</PlaylistItem>\r
'''.encode()


@pytest.fixture
def air(tmp_path):
    b = ToolBench(tmp_path, MairListService)
    (b.music / "song 01.mp3.mmd").write_bytes(SAMPLE)
    b.service.connect()
    yield b
    b.db.close()


def test_mmd_is_understood(air):
    assert air.service.state == ConnectionState.CONNECTED
    p = air.pos(1)
    assert (p["intro"], p["mix"], p["end"], p["start"]) == (1790, 190_300, 199_539, 0)


def test_library_run_creates_and_updates_mmd(air):
    air.settings.preserve_manual = False
    sound = [(f.read_bytes(), f.stat().st_mtime_ns) for f in sorted(air.music.glob("*.mp3"))]
    c = air.run("missing")
    assert c["completed"] == 3 and c["markers_failed"] == 0
    assert sound == [(f.read_bytes(), f.stat().st_mtime_ns) for f in sorted(air.music.glob("*.mp3"))]
    for f in air.music.glob("*.mmd"):
        root = ET.fromstring(f.read_bytes())
        marks = {m.get("Type"): m.get("Position") for m in root.findall("Markers/Marker")}
        assert marks["Ramp1"] == "10.000" and float(marks["StartNext"]) > 180
        assert root.tag == "PlaylistItem" and root.get("Class") == "File" and root.findtext("Duration") == "200.000"
    text = (air.music / "song 01.mp3.mmd").read_bytes()
    for kept in ("Gefährlich &amp; schön", "5,97169828414917", "<!-- mine -->", "<Name>Jahr</Name>",
                 'Type="Anchor" Position="3.000"', '<Unknown a="1"><b /></Unknown>'):
        assert kept.encode() in text, kept
    assert text.count(b"\r\n") == text.count(b"\n")
    assert not list(air.music.glob("*.tmp"))


def test_mmd_snapshot_and_restore(air):
    air.settings.preserve_manual = False
    before = air.pos(1)
    air.run("full")
    assert air.pos(1) != before
    with zipfile.ZipFile(air.db.one("SELECT snapshot FROM sessions")["snapshot"]) as z:
        assert [z.read(n) for n in z.namelist() if n.endswith(".mmd")] == [SAMPLE]
    ids = [r["id"] for r in air.db.all("SELECT id FROM backups WHERE key = ?", (air.files[1],))]
    assert restore(air.service, air.db, ids) == (1, [])
    assert air.pos(1) == before


def test_changed_or_strange_mmd_is_left_alone(air):
    store, f = air.service.store, air.music / "song 01.mp3.mmd"
    row = store.read_track(air.files[1])
    f.write_bytes(SAMPLE.replace(b"1.790", b"2.500"))
    out = air.service.write_verified(air.files[1], {"intro": 5000}, row)
    assert out.failed and "changed while" in out.results["intro"].error
    for strange in (b"<Playlist/>", b"not xml", b"<PlaylistItem><CueData/></PlaylistItem>"):
        f.write_bytes(strange)
        with pytest.raises(StoreError):
            store.write_markers(air.files[1], {"intro": 5000}, None, TrackRef(LENGTH))
        assert f.read_bytes() == strange
    assert air.service.connect() == ConnectionState.CONNECTED
    assert any(d.ok is False and "song 01" in d.detail for d in air.service.diagnostics)


def test_mmd_that_appeared_meanwhile_is_not_overwritten(air):
    (air.music / "song 00.mp3.mmd").write_bytes(SAMPLE)
    out = air.service.write_verified(air.files[0], {"intro": 5000}, None, ref=TrackRef(LENGTH))
    assert out.failed and (air.music / "song 00.mp3.mmd").read_bytes() == SAMPLE


# -- PlayIt Live ------------------------------------------------------------------------------------------
class Control(BaseHTTPRequestHandler):
    """Answers in the way the published API reference shows."""
    def log_message(self, *a):
        pass

    def reply(self, body, code=200):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def handle_any(self):
        s = self.server
        size = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(size)) if size else None
        path = self.path.partition("?")[0].removeprefix("/api/control/tracks/")
        if self.headers.get("Authorization") != "Bearer good":
            return self.reply({}, 401)
        if path == "listItems":
            return self.reply({"columns": [{"id": "path", "name": "Path"}], "tracks": [
                {"guid": g, "values": [{"value": t["path"], "formatted": t["path"]}]} for g, t in s.tracks.items()]})
        if path.startswith("updateTrack/"):
            g = path.split("/")[1]
            s.tracks[g] = s.alter({**body["track"], "activeDuration": body["track"]["cuePoints"]["cueOut"]})
            return self.reply(s.tracks[g])
        return self.reply(s.tracks.get(path, {}), 200 if path in s.tracks else 404)
    do_GET = do_POST = handle_any


@pytest.fixture
def live(tmp_path):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Control)
    srv.tracks, srv.alter = {}, lambda t: t
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    b = ToolBench(tmp_path, PlayItService, {"url": f"http://127.0.0.1:{srv.server_port}"})
    b.settings.set_tool_secret("playitlive", "key", "good")
    for i, f in enumerate(b.files):
        srv.tracks[f"{i:032x}"] = {
            "type": "Song" if i < 2 else "Promo", "artist": "The Killers", "title": "Human", "album": "Day & Age",
            "path": f.upper(), "genre": "Rock", "activeDuration": 199.5, "duration": 200.0, "noFade": True,
            "gainDb": -5.17, "cuePoints": {"cueIn": 0.02, "intro": None, "cueOut": 199.5, "hookStart": None, "hookEnd": None},
            "guid": f"{i:032x}"}
    b.srv = srv
    b.service.connect()
    yield b
    srv.shutdown()
    srv.server_close()
    b.db.close()


def test_playit_live_run(live):
    assert live.service.state == ConnectionState.CONNECTED, live.service.message
    live.settings.preserve_manual = False
    before = json.loads(json.dumps(live.srv.tracks))
    c = live.run("missing")
    assert c["completed"] == 2 and c["eligible"] == 2 and c["markers_failed"] == 0
    for g in list(before)[:2]:
        t = live.srv.tracks[g]
        assert t["cuePoints"]["intro"] == 10.0 and 180 < t["cuePoints"]["cueOut"] < 200
        assert {k: v for k, v in t.items() if k not in ("cuePoints", "activeDuration")} == \
            {k: v for k, v in before[g].items() if k not in ("cuePoints", "activeDuration")}
    assert live.srv.tracks[list(before)[2]] == before[list(before)[2]]


def test_playit_live_problems(live):
    live.srv.alter = lambda t: {**t, "gainDb": 0}
    out = live.service.write_verified(live.files[0], {"intro": 5000}, live.service.store.read_track(live.files[0]))
    assert any("gainDb" in e for e in out.errors)
    live.settings.set_tool_secret("playitlive", "key", "bad")
    assert live.service.connect() == ConnectionState.ERROR and "API key" in live.service.message
    live.settings.tools["playitlive"]["url"] = "http://127.0.0.1:9"
    assert live.service.connect() == ConnectionState.ERROR


# -- lists -------------------------------------------------------------------------------------------------
def test_times():
    assert [parse_time(t) for t in ("1.5", ":23", ":59.5", "01:23:45.987", "3:45.12", "", "abc", "1,25", "-3")] == \
        [1500, 23_000, 59_500, 5_025_987, 225_120, None, None, 1250, None]
    assert parse_time("232000", True) == 232_000


def myriad_list(b, name="list.csv", head="Media ID,Item Title,Artist,File Name,Total Length,Overall Start,Overall End,Extro",
                line='{i},"Title, {i}",A,{f},00:03:20,0:00:00.5,00:03:19.000,0:03:10', encoding="utf-8-sig"):
    p = b.tmp / name
    p.write_text("\n".join([head, *(line.format(i=1000 + i, f=f) for i, f in enumerate(b.files))]), encoding)
    return p


def test_myriad_round_trip(tmp_path):
    b = ToolBench(tmp_path, MyriadService, preserve={"myriad": False})
    assert b.service.state == ConnectionState.DISCONNECTED
    b.settings.tools = {"myriad": {"source": str(myriad_list(b))}}
    assert b.service.connect() == ConnectionState.CONNECTED, b.service.message
    assert (b.pos(0)["start"], b.pos(0)["mix"], b.pos(0)["end"]) == (500, 190_000, 199_000)
    with pytest.raises(StoreError, match="nothing to export"):
        b.service.export(str(tmp_path / "out.tsv"))
    assert b.run("missing")["completed"] == 3
    assert b.service.export(str(tmp_path / "out.tsv")) == 3
    names, rows = read_list(str(tmp_path / "out.tsv"))
    assert names[0] == "MediaId" and set(names) <= {"MediaId", "AudioStartms", "AudioEndms", "IntroEndms", "Extroms"}
    for i, r in enumerate(rows):
        p = b.pos(i)
        assert r["MediaId"] == str(1000 + i) and int(r["IntroEndms"]) == p["intro"] == 10_000
        assert int(r["Extroms"]) == p["mix"] and int(r["AudioEndms"]) == (p["end"] or LENGTH)
    b.db.close()


def test_newer_list_wins_over_prepared_markers(tmp_path):
    b = ToolBench(tmp_path, MyriadService, preserve={"myriad": False})
    b.settings.tools = {"myriad": {"source": str(myriad_list(b))}}
    b.service.connect()
    b.run("full")
    assert b.pos(0)["mix"] != 190_000
    line = '{i},"Title, {i}",A,{f},00:03:20,0:00:00.5,00:03:19.000,0:03:05'      # edited by hand in Myriad
    b.settings.tools = {"myriad": {"source": str(myriad_list(b, "new.csv", line=line))}}
    b.service.connect()
    assert b.pos(0)["mix"] == 185_000 and b.service.store.waiting() == []
    b.db.close()


def test_lists_in_other_forms(tmp_path):
    b = ToolBench(tmp_path, MyriadService)
    for enc, sep in (("utf-16", "\t"), ("cp1252", ";")):
        p = myriad_list(b, f"{enc}.txt", sep.join(["CartNumber", "Title", "Filename", "Extroms", "Length"]),
                        sep.join(["{i}", "Ä{i}", "{f}", "190500", "1"]), enc)
        b.settings.tools = {"myriad": {"source": str(p)}}
        assert b.service.connect() == ConnectionState.CONNECTED, b.service.message
        assert b.service.store.read_track(b.files[1]).title == "Ä1001"
    for bad in ("Title,Filename\nA,B", "MediaId,Title\n1,2", "nothing"):
        p.write_text(bad)
        assert b.service.connect() == ConnectionState.ERROR
    b.db.close()


def test_file_names_without_folder_are_looked_up(tmp_path):
    b = ToolBench(tmp_path, MyriadService)
    p = b.tmp / "l.csv"
    p.write_text("MediaId,Filename,TotalLength\n1,song 01.mp3,200\n2,missing.mp3,200\n")
    b.settings.tools = {"myriad": {"source": str(p)}}
    assert b.service.connect() == ConnectionState.CONNECTED
    assert list(b.service.store.read_all()) == [b.files[1]]
    (b.music / "b").mkdir()
    shutil.copy(b.files[1], b.music / "b")      # now it is ambiguous
    assert b.service.connect() == ConnectionState.ERROR
    b.db.close()


def test_playit_live_csv(tmp_path):
    b = ToolBench(tmp_path, PlayItCsvService, preserve={"playitlive_csv": False})
    p = b.tmp / "tracks.csv"
    p.write_text("Path,Artist,Title,Duration,Intro,Cue In,Cue Out,Genre,Year,Type,Tags\n" + "".join(
        f'{f},"Katrina, Waves",T{i},200,8.5,0.5,195,Pop,1985,Song,"a ""b"""\n' for i, f in enumerate(b.files)), "utf-8")
    b.settings.tools = {"playitlive_csv": {"source": str(p)}}
    assert b.service.connect() == ConnectionState.CONNECTED, b.service.message
    assert b.pos(0)["intro"] == 9000        # a length that starts at Cue In
    assert b.run("full")["completed"] == 3
    b.service.export(str(tmp_path / "o.csv"))
    (names, new), (names0, old) = read_list(str(tmp_path / "o.csv")), read_list(str(p))
    assert names[:len(names0)] == names0
    for i, (a, z) in enumerate(zip(old, new)):
        pos = b.pos(i)
        assert {k: a[k] for k in a if k not in ("Intro", "Cue In", "Cue Out")}.items() <= z.items()
        assert float(z["Cue Out"]) * 1000 == pytest.approx(pos["mix"])
        assert float(z["Intro"]) * 1000 == pytest.approx(pos["intro"] - (pos["start"] or 0))
    b.db.close()


CSC = Path(os.environ["SystemRoot"], r"Microsoft.NET\Framework64\v4.0.30319\csc.exe")


@pytest.mark.skipif(not CSC.is_file(), reason="needs the C# compiler of Windows")
def test_station_playlist_commands_really_run(tmp_path):
    b = ToolBench(tmp_path, StationPlaylistService)
    odd = b.music / "100% Ü & (live) ^x!.mp3"
    odd.write_bytes(b"audio")
    b.service.connect()
    assert b.run("full")["completed"] == 4
    tool = tmp_path / "Track (x86) Tool" / "TrackTool.exe"      # a small program that notes how it is called
    tool.parent.mkdir()
    source = tmp_path / "t.cs"
    source.write_text("""class P { static void Main(string[] a) { System.IO.File.AppendAllText(
        System.AppDomain.CurrentDomain.BaseDirectory + "calls.txt", string.Join("|", a) + "\\n"); } }""")
    subprocess.run([str(CSC), "/nologo", "/target:winexe", f"/out:{tool}", str(source)], check=True, timeout=60)
    b.settings.tools = {"stationplaylist": {"tracktool": str(tool)}}
    out = tmp_path / "run me.cmd"
    assert b.service.export(str(out)) == 4
    subprocess.run(["cmd", "/c", str(out)], stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
    calls = [c.split("|") for c in (tool.parent / "calls.txt").read_text("utf-8").splitlines()]
    assert len(calls) == 4 and [str(odd)] == [c[1] for c in calls if "live" in c[1]]
    for c in calls:
        p = b.service.store.read_track(c[1]).positions()
        tags = dict(t.split("=") for t in c[3::2])
        assert c[0] == "/f" and set(c[2::2]) == {"/settag"}
        assert int(tags["Segue"]) == p["mix"] and int(tags["Intro"]) == p["intro"] - (p["start"] or 0)
    b.db.close()


def test_plain_csv_and_restore(tmp_path):
    b = ToolBench(tmp_path, CsvService)
    assert b.run("missing")["completed"] == 3
    assert b.service.export(str(tmp_path / "o.csv")) == 3
    _, rows = read_list(str(tmp_path / "o.csv"))
    assert {os.path.normcase(r["Path"]) for r in rows} == {os.path.normcase(f) for f in b.files}
    assert rows[0]["Intro"] == "10.000" and float(rows[0]["Mix"]) * 1000 == b.pos(0)["mix"]
    ok, problems = restore(b.service, b.db, [r["id"] for r in b.db.all("SELECT id FROM backups")])
    assert (ok, problems) == (3, []) and b.service.store.waiting() == []
    b.db.close()


def test_export_that_cannot_be_trusted_is_not_kept(tmp_path, monkeypatch):
    b = ToolBench(tmp_path, CsvService)
    b.run("missing")
    real = CsvService.format.render
    monkeypatch.setattr(CsvService.format, "render", lambda *a: real(*a).replace(b"10.000", b"11.000"))
    with pytest.raises(StoreError, match="not kept"):
        b.service.export(str(tmp_path / "o.csv"))
    assert not list(tmp_path.glob("o.csv*"))
    b.db.close()


def test_tools_never_share_history(tmp_path, monkeypatch):
    from automarker.config import Settings, db_path
    monkeypatch.setenv("AUTOMARKER_DATA", str(tmp_path))
    assert len({db_path(t) for t in TOOLS}) == len(TOOLS) and db_path("radioboss").name == "automarker.db"
    (tmp_path / "settings.json").write_text('{"preserve_manual": false, "workers": 2}')     # version 1.0
    s = Settings.load()
    assert s.playout == "radioboss" and not s.preserve_manual and s.workers == 2
    s.playout = "radiodj"
    assert s.preserve_manual        # the decision for RadioBOSS does not count for another tool
    s.save()
    assert Settings.load().playout == "radiodj"
    assert decode("mix", encode("mix", 5, 10), 10) == 5
    assert Path(db_path("radiodj")).name == "automarker-radiodj.db"
