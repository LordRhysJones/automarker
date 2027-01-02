"""Track lists, song matching, cue files and weekly episodes, with real audio files made for the test."""
import os
import time
import zipfile
from datetime import datetime

import numpy as np
import pytest
import soundfile

from automarker.config import Settings
from automarker.playout.radioboss.schedule import GROUP, Event
from automarker.shows import cuefile, episodes as ep, fingerprint as fp, match as mt
from automarker.shows.cuefile import Cue
from automarker.shows.episodes import EpisodeError, Show
from automarker.shows.keeper import Keeper, last_end
from automarker.shows.tracklist import parse, read_text

SR = 22050


def song(seed, seconds):
    """Random notes, different for every seed."""
    rng = np.random.default_rng(seed)
    out = np.zeros(int(seconds * SR), np.float32)
    at = 0
    while at < len(out):
        n = int(rng.uniform(.15, .45) * SR)
        t = np.arange(min(n, len(out) - at)) / SR
        for f in rng.uniform(150, 3500, 4):
            out[at:at + len(t)] += (np.sin(2 * np.pi * f * t) * np.exp(-t * 4) * .2).astype(np.float32)
        at += n
    return out


def save(path, audio, age=100):
    path.parent.mkdir(parents=True, exist_ok=True)
    soundfile.write(path, audio, SR)
    aged(path, age)
    return path


def aged(path, seconds):
    t = time.time() - seconds
    os.utime(path, (t, t))


# -- track lists --------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("text, want", [
    ("1. Daft Punk - One More Time\n2. Avicii – Levels (Extended Mix)", [("Daft Punk", "One More Time", None),
                                                                       ("Avicii", "Levels (Extended Mix)", None)]),
    ("[00:00] A - B [Label]\n[04:31] C - D", [("A", "B", 0), ("C", "D", 271)]),
    ("01. 00:00 A - B\n02. 1:04:31 C - D", [("A", "B", 0), ("C", "D", 3871)]),
    ("00:00 01 - A - B\n05:10 02 - C - D", [("A", "B", 0), ("C", "D", 310)]),
    ("A - B 3:20\nC - D 4:10", [("A", "B", None), ("C", "D", None)]),           # lengths, not positions
    ("3:20 A - B\n2:10 C - D\n4:00 E - F", [("A", "B", None), ("C", "D", None), ("E", "F", None)]),
    ("A\tB\nC\tD", [("A", "B", None), ("C", "D", None)]),
    ("\"Levels\" by Avicii", [("Avicii", "Levels", None)]),
    ("Jay-Z - 99 Problems\nU2 - One", [("Jay-Z", "99 Problems", None), ("U2", "One", None)]),
    ("My Show - Episode 12\n1. A - B\n2. C - D\n3. E - F", [("A", "B", None), ("C", "D", None), ("E", "F", None)]),
    ("www.site.com - visit\nhello@site.com - mail\nJust a line of text\n1. A - B", [("A", "B", None)]),
])
def test_track_list_forms(text, want):
    assert [(e.artist, e.title, e.time_s) for e in parse(text)] == want


def test_numbers_that_belong_to_the_artist_are_kept():
    got = [e.text for e in parse("50 Cent - In Da Club\n2 Unlimited - No Limit\n3OH!3 - Starstrukk\n99 Souls - The Girl")]
    assert got == ["50 Cent - In Da Club", "2 Unlimited - No Limit", "3OH!3 - Starstrukk", "99 Souls - The Girl"]


def test_parts_and_encodings(tmp_path):
    p = tmp_path / "t.txt"
    for enc in ("utf-8", "utf-8-sig", "utf-16", "cp1252"):
        p.write_bytes("Hour 1\r\n1. Beyoncé - Halo\r\nHOUR TWO:\r\n1. A - B\r\n".encode(enc))
        assert [(e.part, e.text) for e in parse(read_text(str(p)))] == [(1, "Beyoncé - Halo"), (2, "A - B")]


def test_library_names():
    lib = mt.Library([mt.Song("1", "Levels", "Avicii"), mt.Song("2", "Levels (Extended Mix)", "AVICII"),
                      mt.Song("3", "Levels", "Somebody Else"), mt.Song("4", "Peru", "Fireboy DML,Ed Sheeran")])

    def paths(text):
        return [s.path for s in lib.candidates(parse(text)[0])]
    assert paths("Avicii - Levels (Extended Mix)") == ["2", "1"]
    assert paths("Fireboy DML & Ed Sheeran - Peru") == ["4"]
    assert paths("Ed Sheeran - Perfect") == []


# -- cue files ----------------------------------------------------------------------------------------------------
def test_cue_file_is_complete_and_audio_untouched(tmp_path):
    audio = tmp_path / "Shöw.mp3"
    audio.write_bytes(b"audio")
    cues = cuefile.prepare([Cue('Say "Hi" - Ünï', 3900.4), Cue("A - B", 30)], "My Show", 7000)
    path = cuefile.write(str(audio), cues)
    assert path.name == "Shöw.cue" and audio.read_bytes() == b"audio"
    text = path.read_text("utf-8-sig")
    assert 'FILE "Shöw.mp3" MP3' in text and "INDEX 01 65:00:30" in text
    assert [(c.title, round(c.start_s)) for c in cuefile.parse(text)] == [
        ("My Show", 0), ("A - B", 30), ("Say 'Hi' - Ünï", 3900)]


def test_cue_entries_outside_the_file_are_dropped():
    got = cuefile.prepare([Cue("a", 1), Cue("b", 50), Cue("c", 50.2), Cue("late", 700)], "S", 600)
    assert [(c.title, c.start_s) for c in got] == [("a", 0), ("c", 50.2)]


# -- matching -----------------------------------------------------------------------------------------------------
@pytest.fixture(scope="module")
def songs(tmp_path_factory):
    d = tmp_path_factory.mktemp("library")
    return [save(d / f"s{i}.wav", song(i, 70)) for i in range(6)]


def audio(p):
    return soundfile.read(p, dtype="float32")[0]


@pytest.fixture(scope="module")
def show_audio(songs):
    """jingle 10 s, song 0 (60 s), song 1, unknown song 80 s, song 2."""
    return np.concatenate([song(90, 10), audio(songs[0])[:60 * SR], audio(songs[1])[:60 * SR], song(91, 80),
                           audio(songs[2])[:60 * SR]])


def library(songs):
    return mt.Library([mt.Song(str(p), f"Title {i}", f"Artist {i}") for i, p in enumerate(songs)])


def test_positions_say_where_they_come_from(songs, show_audio, tmp_path):
    show = fp.index(str(save(tmp_path / "show.wav", show_audio)))
    assert show.seconds == pytest.approx(270, abs=.2)
    ms = mt.match(parse("Artist 0 - Title 0\nArtist 1 - Title 1\nNobody - Knows\nArtist 5 - Title 5\nArtist 2 - Title 2"),
                  show, library(songs), [0.0])
    assert [m.status for m in ms] == [mt.FOUND, mt.FOUND, mt.LEFT_OUT, mt.LEFT_OUT, mt.FOUND]   # no room for two songs
    assert [m.start_s for m in ms if m.status == mt.FOUND] == pytest.approx([10, 70, 210], abs=.5)
    ms = mt.match(parse("Artist 0 - Title 0\nArtist 1 - Title 1\nNobody - Knows\nArtist 2 - Title 2"), show,
                  library(songs), [0.0])
    assert ms[2].status == mt.ESTIMATED and ms[2].start_s == pytest.approx(130, abs=5)
    assert ms[2].note.startswith("Not in your library")


def test_written_times_are_used_only_if_not_found(songs, show_audio, tmp_path):
    show = fp.index(str(save(tmp_path / "show.wav", show_audio)))
    ms = mt.match(parse("00:00 Artist 0 - Title 0\n02:13 Nobody - Knows"), show, library(songs), [0.0])
    assert ms[0].start_s == pytest.approx(10, abs=.5)
    assert (ms[1].status, ms[1].start_s) == (mt.WRITTEN, 133)


def test_a_weak_match_is_not_called_found(songs, show_audio, tmp_path, monkeypatch):
    show = fp.index(str(save(tmp_path / "show.wav", show_audio)))
    monkeypatch.setattr(mt, "WEAK", 10 ** 9)
    ms = mt.match(parse("Artist 0 - Title 0\n02:10 Artist 1 - Title 1"), show, library(songs), [0.0])
    assert ms[0].status == mt.UNSURE and "please listen" in ms[0].note


def test_a_show_without_any_known_song_is_called_a_guess(songs, show_audio, tmp_path):
    p = save(tmp_path / "show.wav", show_audio)
    (tmp_path / "t.txt").write_text("No - One\nTwo - Two\nThree - Three", "utf-8")
    parts = ep.analyse([p], {0: tmp_path / "t.txt"}, mt.Library([]))
    assert all(mt.ROUGH in t["note"] for t in parts[0]["tracks"])
    assert ep.summary(Show("S", prepared="x", parts=parts)) == "3 rough guesses"


def test_names_as_syndicast_gives_them(setup, tmp_path):
    d, name = tmp_path / "in", "some_dj_syndicast_house_hour_week_53_2026"
    touch(d, name + "_192.mp3")
    touch(d, name + ".txt")
    e = find(setup, Show("Some DJ House Hour"))[0]
    assert e.ready and [p.name for p in e.texts.values()] == [name + ".txt"]


# -- episodes -----------------------------------------------------------------------------------------------------
@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOMARKER_DATA", str(tmp_path / "data"))
    s = Settings()
    s.shows_source, s.shows_folder = str(tmp_path / "in"), str(tmp_path / "out")
    (tmp_path / "in").mkdir()
    return s


def touch(folder, name, age=100, text=None):
    p = folder / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(text.encode() if text else b"x")
    aged(p, age)
    return p


def find(s, show):
    return ep.find_episodes(show, s.shows_source, ep.target_folder(s))


def test_newest_episode_with_parts_and_list(setup, tmp_path):
    d = tmp_path / "in"
    week = 7 * 86400
    for n, age in ((244, week), (245, 200)):
        for part in (2, 1):
            touch(d, f"Club Night {n} - Part {part}.mp3", age)
        touch(d, f"Club Night {n} Tracklist.txt", age)
    touch(d, "Other Show 12 Part 1.mp3", 50)
    touch(d, "Nightclub special.mp3", 50)
    found = find(setup, Show("Club Night"))
    assert [f.name for f in found[0].files] == ["Club Night 245 - Part 1.mp3", "Club Night 245 - Part 2.mp3"]
    assert [p.name for p in found[0].texts.values()] == ["Club Night 245 Tracklist.txt"] and len(found) == 2


def test_same_names_every_week(setup, tmp_path):
    d = tmp_path / "in"
    for part in (1, 2):
        touch(d, f"Club_Night_Part_{part}.mp3", 7 * 86400)
        touch(d, f"Club_Night_Part_{part} (1).mp3", 100)
    assert [f.name for f in find(setup, Show("Club Night"))[0].files] == ["Club_Night_Part_1 (1).mp3",
                                                                        "Club_Night_Part_2 (1).mp3"]
    touch(d, "Club_Night_Part_2 (2).mp3", 100 - 2 * 86400)
    newest = find(setup, Show("Club Night"))[0]
    assert newest.missing == "Part 1 has not arrived" and not newest.ready


def test_a_list_for_each_part(setup, tmp_path):
    for part in (1, 2):
        touch(tmp_path / "in", f"Club Night 7 Hour {part}.mp3")
        touch(tmp_path / "in", f"Club Night 7 Hour {part}.txt")
    assert sorted(find(setup, Show("Club Night"))[0].texts) == [1, 2]


def test_a_file_that_is_still_arriving_waits(setup, tmp_path):
    p = touch(tmp_path / "in", "Club Night.mp3", 2)
    assert not ep.finished(p)
    aged(p, 100)
    assert ep.finished(p)
    with open(p, "ab"):
        assert not ep.finished(p)


class Db:
    """Only what the keeper asks of the program's database."""
    def __init__(self, paths):
        self.rows = [{"path": str(p), "title": f"Title {i}", "artist": f"Artist {i}", "length_ms": 70000}
                     for i, p in enumerate(paths)]

    def all(self, _sql):
        return self.rows


def weekly_zip(tmp_path, show_audio, n, age=100):
    half = 130 * SR
    parts = [save(tmp_path / "make" / f"Club Night {n} Part {i + 1}.wav", a)
             for i, a in enumerate((show_audio[:half], show_audio[half:]))]
    z = tmp_path / "in" / f"Club.Night.{n}.zip"
    with zipfile.ZipFile(z, "w") as f:
        for p in parts:
            f.write(p, f"Club Night {n}/../{p.name}")       # paths in the archive are ignored
        f.writestr("tracks.txt", "Artist 0 - Title 0\r\nArtist 1 - Title 1\r\nNobody - Knows\r\nArtist 2 - Title 2")
        f.writestr("run me.exe", "x")
    aged(z, age)
    return z


def test_weekly_episodes_replace_each_other(setup, tmp_path, songs, show_audio):
    events = []
    k = Keeper(setup, lambda text, level: events.append((level, text)))
    k.book.shows.append(Show("Club Night", minutes=120))
    sizes = {}
    for week in (1, 2, 3):
        z = weekly_zip(tmp_path, show_audio, week, 1000 - week * 200)
        sizes[z] = z.read_bytes()
        done = k.fetch_new(Db(songs))
        assert [s.name for s in done] == ["Club Night"], events
        assert k.fetch_new(Db(songs)) == []         # nothing new
        time.sleep(1.1)
    show = k.book.shows[0]
    assert [[t["status"] for t in p["tracks"]] for p in show.parts] == [[mt.FOUND, mt.FOUND], [mt.ESTIMATED, mt.FOUND]]
    assert [t["start"] for t in show.parts[1]["tracks"]][1] == pytest.approx(80, abs=.5)        # within part 2
    playlist = (tmp_path / "out" / "Club Night" / "Club Night.m3u8").read_text("utf-8-sig").splitlines()
    files = [ln for ln in playlist if not ln.startswith("#")]
    assert files == [p["file"] for p in show.parts] and all(os.path.isfile(f) for f in files)
    assert [os.path.basename(f) for f in files] == ["Club Night - Part 1.wav", "Club Night - Part 2.wav"]
    assert all(cuefile.parse(read_text(f[:-4] + ".cue")) for f in files)
    folders = [p for p in (tmp_path / "out" / "Club Night").iterdir() if p.is_dir()]
    assert len(folders) == 2 == len(show.folders)       # this week and last week
    assert all(z.read_bytes() == data for z, data in sizes.items())       # what arrived is unchanged
    assert not list((tmp_path / "data").glob("shows-work/*"))
    assert Keeper(setup).book.shows == k.book.shows     # saved


def test_damaged_episode_keeps_the_last_one(setup, tmp_path, songs, show_audio):
    events = []
    k = Keeper(setup, lambda text, level: events.append((level, text)))
    k.book.shows.append(Show("Club Night"))
    weekly_zip(tmp_path, show_audio, 1, 500)
    assert k.fetch_new(Db(songs))
    before = list(k.book.shows[0].parts)
    touch(tmp_path / "in", "Club Night 2.zip", 100, "this is not a zip")
    assert k.fetch_new(Db(songs)) == [] and k.fetch_new(Db(songs)) == []
    assert [e for e in events if e[0] == "error"] and len([e for e in events if e[0] == "error"]) == 1
    assert k.book.shows[0].parts == before
    assert "ZIP" in k.problems[k.book.shows[0].id]


def test_incomplete_audio_is_refused(setup, tmp_path, show_audio):
    p = save(tmp_path / "in" / "Club Night.wav", show_audio)
    data = p.read_bytes()
    p.write_bytes(data[:len(data) // 2])
    with pytest.raises(EpisodeError, match="incomplete"):
        ep.analyse([p], {}, mt.Library([]))


def test_missing_source_folder(setup):
    setup.shows_source += "-gone"
    with pytest.raises(EpisodeError, match="cannot be reached"):
        find(setup, Show("x"))


# -- safety net ---------------------------------------------------------------------------------------------------
class FakeSchedule:
    def __init__(self, *on):
        self.list = [Event({"Id": str(i), "GroupName": GROUP, "EnabledEvent": str(o)}) for i, o in enumerate(on)]

    def events(self):
        return self.list

    def update(self, e, **v):
        e.attrs.update(v)


def test_rotation_returns_if_the_resume_event_was_missed(setup):
    k = Keeper(setup)
    k.book.shows.append(Show("S", days="0000010", time="20:00:00", minutes=60, scheduled=True, playlist="p"))
    sat = datetime(2027, 1, 2)
    assert sat.weekday() == 5
    off = FakeSchedule(False, False)
    assert k.resume(off, sat.replace(hour=20, minute=30)) == 0          # the show is on
    assert k.resume(off, sat.replace(hour=20, minute=59, second=50)) == 0
    assert k.resume(FakeSchedule(True, False), sat.replace(hour=21, minute=5)) == 0     # one was switched off by hand
    k.resumed = 0
    assert k.resume(off, sat.replace(hour=21, minute=5)) == 2
    assert all(e.enabled for e in off.list)
    for e in off.list:
        e.attrs["EnabledEvent"] = "False"           # switched off on purpose afterwards
    k.resumed = time.monotonic()
    assert k.resume(off, sat.replace(hour=22)) == 0


def test_time_since_the_last_show():
    from automarker.playout.radioboss.schedule import Slot
    s = [Slot("S", "p", "0000001", 23 * 3600, 120, False)]      # Sunday 23:00 to Monday 1:00
    assert last_end(s, datetime(2027, 1, 4, 0, 30)) == 0
    assert last_end(s, datetime(2027, 1, 4, 1, 10)) == pytest.approx(600, abs=45)
    assert last_end([], datetime(2027, 1, 4)) is None
