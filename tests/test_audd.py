"""AudD lookup against a local stand-in that answers in the documented form.  Nothing is sent to AudD itself."""
import http.client
import json
import re
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from automarker.config import Settings, find_tool
from automarker.shows import audd, episodes as ep, match as mt
from automarker.shows.audd import Audd, AuddError, Budget, Heard, cost, parse
from automarker.shows.episodes import Show
from automarker.shows.keeper import Keeper

from .test_shows import Db, aged, library, save, setup, show_audio, songs      # noqa: F401


def client(tmp_path, limit=900, key="the-key"):
    return Audd(key, tmp_path / "answers", Budget(tmp_path / "usage.json", limit))


def clock(s):
    return f"{int(s) // 60:02d}:{int(s) % 60:02d}"


class StandIn:
    def __init__(self, played):
        self.played, self.got, self.answer = played, [], None
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                data = self.rfile.read(int(self.headers["Content-Length"]))
                edge = re.search("boundary=(.*)", self.headers["Content-Type"])[1].encode()
                form = {}
                for part in data.split(b"--" + edge)[1:-1]:
                    head, _, value = part.partition(b"\r\n\r\n")
                    form[re.search(rb'name="(\w+)"', head)[1].decode()] = value[:-2]
                outer.got.append(form)
                code, text = outer.answer or (200, outer.recognise(form))
                self.send_response(code)
                self.end_headers()
                self.wfile.write(text.encode())

            def log_message(self, *_):
                pass
        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def recognise(self, form):
        """`played`: where each song begins and ends in the audio that was sent."""
        p = subprocess.run([find_tool("ffmpeg"), "-v", "error", "-i", "-", "-ac", "1", "-ar", "8000", "-f", "s16le", "-"],
                           input=form["file"], capture_output=True)
        length, out = len(p.stdout) / 16000, []
        for at in range(0, int(length), 12 * (1 + int(form["skip"]))):
            found = []
            for a, b, artist, title in self.played:
                lo, hi = max(a, at), min(b, at + 12)
                if hi - lo > 1:
                    found.append({"score": 90, "artist": artist, "title": title, "timecode": clock(lo - a),
                                  "start_offset": int((lo - at) * 1000), "end_offset": int((hi - at) * 1000)})
            out.append({"songs": found, "offset": clock(at)})
        return json.dumps({"status": "success", "result": out, "execution_time": "1s"})


@pytest.fixture
def service(monkeypatch):
    made = []

    def start(*played):
        s = StandIn(played)
        made.append(s)
        monkeypatch.setattr(Audd, "_connect", lambda _self: http.client.HTTPConnection("127.0.0.1", s.server.server_port))
        return s
    yield start
    for s in made:
        s.server.shutdown()
        s.server.server_close()


LIST = "Artist 0 - Title 0\nArtist 1 - Title 1\nNobody, Somebody - Knows [Label]\nArtist 2 - Title 2"


def test_only_the_unknown_stretch_is_sent_and_paid_once(songs, show_audio, tmp_path, service):       # noqa: F811
    p = save(tmp_path / "My secret show.wav", show_audio)
    (tmp_path / "t.txt").write_text(LIST, "utf-8")
    s = service((10, 90, "Nobody & Somebody", "Knows"))         # from 130 s in the show; the piece begins 10 s earlier
    a = client(tmp_path)
    for _ in range(2):
        parts = ep.analyse([p], {0: tmp_path / "t.txt"}, library(songs), audd=a)
        t = parts[0]["tracks"][2]
        assert (t["status"], t["note"]) == (mt.AUDD, "") and t["start"] == pytest.approx(130, abs=2)
    assert len(s.got) == 1 and a.budget.used() == cost(100) == 3
    form = s.got[0]
    assert {k: v for k, v in form.items() if k != "file"} == {
        "api_token": b"the-key", "accurate_offsets": b"true", "skip": b"3", "every": b"1", "limit": b"3"}
    assert b"secret" not in form["file"]
    client(tmp_path).listen(str(p), 140, 180)        # part of what is known already
    assert len(s.got) == 1
    client(tmp_path).listen(str(p), 100, 215)        # only the 20 seconds before and nothing else
    assert len(s.got) == 2 and s.got[1]["limit"] == b"1" and a.budget.used() == 4


def test_the_limit_is_never_passed(songs, show_audio, tmp_path, service, monkeypatch):       # noqa: F811
    p, s = str(save(tmp_path / "s.wav", show_audio)), service()
    a = client(tmp_path, limit=4)
    a.listen(p, 0, 100)                 # 3 requests
    with pytest.raises(AuddError, match="Nothing was sent.*3 requests are needed, but only 1 of your limit of 4"):
        a.listen(p, 100, 200)
    client(tmp_path, limit=4).listen(p, 100, 140)       # one still fits, also after a restart
    with pytest.raises(AuddError, match="only 0 of"):
        a.listen(p, 150, 190)
    assert len(s.got) == 2 and a.budget.used() == 4
    now = audd.time.time()
    monkeypatch.setattr(audd.time, "time", lambda: now + 30 * 86400)
    assert a.budget.used() == 4
    monkeypatch.setattr(audd.time, "time", lambda: now + 32 * 86400)
    assert a.budget.used() == 0


def test_a_damaged_record_is_not_taken_for_nothing_used(show_audio, tmp_path, service):       # noqa: F811
    p, s = str(save(tmp_path / "s.wav", show_audio)), service()
    (tmp_path / "usage.json").write_text("[{", "utf-8")
    with pytest.raises(AuddError, match="cannot be read, so nothing is sent"):
        client(tmp_path).listen(p, 0, 100)
    assert not s.got


def test_a_refused_request_counts(show_audio, tmp_path, service):       # noqa: F811
    p, s = str(save(tmp_path / "s.wav", show_audio)), service()
    s.answer = (500, "x")
    a = client(tmp_path)
    with pytest.raises(AuddError):
        a.listen(p, 0, 100)
    assert a.budget.used() == 3


def test_two_at_once_cannot_pass_the_limit(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    def one(_):
        try:
            Budget(tmp_path / "u.json", 50).reserve(3)
            return 1
        except AuddError:
            return 0
    with ThreadPoolExecutor(8) as pool:
        assert sum(pool.map(one, range(40))) == 16
    assert Budget(tmp_path / "u.json", 50).used() == 48


def test_nothing_is_sent_if_everything_was_found(songs, show_audio, tmp_path, service):       # noqa: F811
    s = service()
    p = save(tmp_path / "s.wav", show_audio)
    (tmp_path / "t.txt").write_text("00:10 Artist 0 - Title 0\n02:10 Nobody - Knows\n03:30 Artist 2 - Title 2", "utf-8")
    ep.analyse([p], {0: tmp_path / "t.txt"}, library(songs), audd=client(tmp_path))
    assert not s.got


@pytest.mark.parametrize("answer, text", [
    ((200, '{"status":"error","error":{"error_code":900,"error_message":"wrong the-key"}}'), "does not accept the key"),
    ((200, '{"status":"error","error":{"error_code":300,"error_message":"Fingerprinting error"}}'), "Fingerprinting error"),
    ((502, "<html>bad gateway</html>"), "HTTP error 502"), ((200, "hello"), "not understood"),
    ((200, '{"status":"success","result":[{"songs":[]}]}'), "not understood")])
def test_a_refusal_leaves_a_usable_episode(setup, songs, show_audio, tmp_path, service, monkeypatch, answer, text):   # noqa: F811
    s = service()
    s.answer = answer
    save(tmp_path / "in" / "Club.wav", show_audio)
    (tmp_path / "in" / "Club.txt").write_text(LIST, "utf-8")
    aged(tmp_path / "in" / "Club.txt", 100)
    setup.shows_audd = True
    setup.set_tool_secret("audd", "key", "the-key")
    said = []
    k = Keeper(setup, lambda t, level: said.append((level, t)))
    k.book.shows.append(Show("Club"))
    assert k.fetch_new(Db(songs))
    show = k.book.shows[0]
    assert text in show.warning and "the-key" not in show.warning
    assert [t["status"] for t in show.parts[0]["tracks"]] == [mt.FOUND, mt.FOUND, mt.ESTIMATED, mt.FOUND]
    assert any(level == "warning" for level, _ in said) and "the-key" not in str(said)
    assert k.fetch_new(Db(songs)) == [] and len(s.got) == 1         # it does not ask again and again


def test_no_connection(monkeypatch, tmp_path, show_audio):      # noqa: F811
    monkeypatch.setattr(Audd, "_connect", lambda _s: http.client.HTTPConnection("127.0.0.1", 9, timeout=3))
    with pytest.raises(AuddError, match="cannot be reached"):
        client(tmp_path).listen(str(save(tmp_path / "s.wav", show_audio)), 0, 60)
    assert not list((tmp_path / "answers").iterdir()) and client(tmp_path).budget.used() == 0


def test_it_is_off_without_key_or_switch(setup):        # noqa: F811
    assert ep.audd_for(Settings()) is None
    setup.shows_audd = True
    assert ep.audd_for(setup) is None
    setup.set_tool_secret("audd", "key", "the-key")
    assert ep.audd_for(setup).key == "the-key" and "the-key" not in str(setup.tools)
    assert "key_enc" not in str(setup.without_secrets())
    setup.shows_audd = False
    assert ep.audd_for(setup) is None


def at(start, artist="A", title="T", begin=None):
    return Heard(start, start + 12, start if begin is None else begin, artist, title)


def placed(*heard):
    m = mt.Match(mt.Entry("A", "T (Extended Mix)"), mt.LEFT_OUT, note="Not in your library")
    mt.place([m], list(heard))
    return m


def test_start_between_the_pieces_that_were_sent():
    # heard from 48, its clock says it began at 40, and until 36 another song was heard
    assert placed(at(24, "X", "Y"), at(48, begin=40), at(72, begin=40)).start_s == 40
    # its clock points into the other song: the DJ began in the middle of it
    assert placed(at(24, "X", "Y"), at(48, begin=-30), at(72, begin=-30)).start_s == 42
    # played again much later: the longer one counts
    assert placed(at(48), at(600), at(624, begin=600), at(648, begin=600)).start_s == 600
    # a clock that says something else each time, as AudD really did with a house track, is not believed
    assert placed(at(24, "X", "Y"), at(48, begin=40), at(96, begin=69), at(144, begin=98)).start_s == 42


def test_a_single_hit_is_doubted_and_strangers_ignored():
    m = placed(at(48))
    assert m.status == mt.UNSURE and "only once" in m.note
    m = placed(at(48, begin=40), at(48, title="T (Extended)", begin=40), at(59.9, begin=40))      # releases of one song
    assert m.status == mt.UNSURE and m.start_s == 18
    m = placed(at(48, "Somebody Else", "T"), at(72, "A", "Other"))
    assert m.status == mt.LEFT_OUT and m.start_s is None and "not recognised by AudD" in m.note


def test_documented_answer():
    heard = parse(json.dumps({"status": "success", "result": [
        {"songs": [{"score": 100, "artist": "A", "title": "T", "timecode": "06:11", "start_offset": 1200,
                    "end_offset": 11320, "isrc": "x"}], "offset": "00:48"}, {"songs": None, "offset": "1:01:36"}]}), 100)
    assert len(heard) == 1 and heard[0].start_s == pytest.approx(149.2) and heard[0].end_s == pytest.approx(159.32)
    assert heard[0].begin_s == pytest.approx(149.2 - 371)
    assert parse('{"status":"success","result":null}', 0) == [] and cost(3600) == 75
    assert audd.HOST == "enterprise.audd.io"
