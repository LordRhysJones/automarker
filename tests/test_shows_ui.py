"""The pages Syndicated Shows and RadioBOSS Scheduler in the real window, with a stand-in for RadioBOSS's API."""
import os

import pytest
import soundfile

from automarker.playout.radioboss.api import RadioBossApi
from automarker.playout.radioboss.schedule import GROUP, OWN_GROUP
from automarker.shows import cuefile
from automarker.shows.match import ESTIMATED, FOUND
from automarker.shows.tracklist import read_text
from automarker.ui import core as core_module, shows as shows_ui

from .helpers import DbService, make_radioboss
from .test_schedule import StandIn, item
from .test_shows import SR, aged, audio, save, show_audio, song, songs          # noqa: F401
from .test_ui import app, pump, start           # noqa: F401

SHOTS = os.environ.get("AUTOMARKER_SHOTS")
from PySide6.QtWidgets import QCheckBox, QDialog, QLabel, QLineEdit, QSpinBox      # noqa: E402


@pytest.fixture
def rb():
    s = StandIn()
    s.items = [item("ROT", TaskName="Rotation", FileName="generate 247 rotation", TimeType="1", Hours="1" * 24,
                    Minutes="59", Seconds="50"),
               item("ADS", TaskName="Ads", FileName="generate ads", TimeType="1", Hours="1" * 24, Minutes="27", Seconds="50"),
               item("LIB", TaskName="LibraryUpdate-main", FileName="makelibrary main", Time="2026-12-01 03:00:00")]
    yield s
    s.server.shutdown()
    s.server.server_close()


@pytest.fixture
def window(app, start, rb, songs, tmp_path, monkeypatch):      # noqa: F811
    """RadioBOSS with a copy of its database layout; never the RadioBOSS installed on this computer."""
    db = tmp_path / "tracks.db"
    make_radioboss(db, [str(p) for p in songs], 70000)
    import sqlite3
    con = sqlite3.connect(db)
    for i, p in enumerate(songs):
        con.execute("UPDATE taginfo SET title = ?, artist = ? WHERE track_id = (SELECT track_id FROM tracks2 WHERE fn = ?)",
                    (f"Title {i}", f"Artist {i}", str(p)))
    con.commit()
    con.close()

    def create(settings):
        service = DbService(db, settings)
        service.api = RadioBossApi(rb.server.server_port, "test")
        connect = service._connect

        def again(diag):
            service.api = RadioBossApi(rb.server.server_port, "test")
            return connect(diag)
        service._connect = again
        return service
    monkeypatch.setattr(core_module, "create", create)
    (tmp_path / "in").mkdir()
    w = start("radioboss", shows_source=str(tmp_path / "in"), shows_folder=str(tmp_path / "out"),
              exclude_words=[]).win
    assert pump(app, lambda: w.core.service.writable and w.core.view.library_counts()["total"] >= 6)
    w.said = []
    w.core.message.connect(lambda text, bad: w.said.append((bad, text)))
    return w


def fill(monkeypatch, **values):
    """Use the real dialogs, filled in like a person would."""
    def run(form):
        edits = form.findChildren(QLineEdit)
        edits = [e for e in edits if not e.objectName().startswith("qt_")]
        for e, text in zip(edits, values.get("texts", [])):
            e.setText(text)
        for b in form.findChildren(QCheckBox):
            if b.text() in values.get("ticks", []):
                b.setChecked(True)
        for s in form.findChildren(QSpinBox):
            if "minutes" in values:
                s.setValue(values["minutes"])
        form._ok()
        assert form.problem.text() == values.get("problem", "")
        return form.result()
    monkeypatch.setattr(shows_ui.Form, "exec", run)


def shot(w, name):
    if SHOTS:
        w.grab().save(os.path.join(SHOTS, f"{name}.png"))


def test_a_show_from_download_to_schedule(app, window, rb, tmp_path, show_audio, monkeypatch):     # noqa: F811
    w, page = window, window.pages["shows"]
    w.go("shows")
    save(tmp_path / "in" / "Club Night 12.wav", show_audio)
    (tmp_path / "in" / "Club Night 12.txt").write_text("Artist 0 - Title 0\nArtist 1 - Title 1\nNobody - Knows\n"
                                                       "Artist 2 - Title 2", "utf-8")
    aged(tmp_path / "in" / "Club Night 12.txt", 100)
    fill(monkeypatch, texts=["Club Night"], minutes=120, ticks=["Fri", "Put the show into RadioBOSS's schedule"])
    page.add()
    assert pump(app, lambda: page.current and page.current.prepared and len(rb.items) == 6, 40), w.said
    assert pump(app, lambda: not page.busy and page.songs.isEnabled())
    assert not [t for bad, t in w.said if bad]
    own = {i["TaskName"]: i for i in rb.items if i["GroupName"] == OWN_GROUP}
    assert own["Club Night: show"]["FileName"] == page.current.playlist and os.path.isfile(page.current.playlist)
    assert own["Club Night: pause rotation"]["FileName"] == f"disablegroup {GROUP}"
    assert all(i["Days"] == "0000010" for i in own.values())
    assert [t["status"] for t in page.current.parts[0]["tracks"]] == [FOUND, FOUND, ESTIMATED, FOUND]
    shot(w, "shows")

    # correct the estimate by hand
    page.songs.view.selectRow(2)
    fill(monkeypatch, texts=["Nobody - Knows This", "2:12"])
    page.songs.edit()
    cue = os.path.splitext(page.current.parts[0]["file"])[0] + ".cue"
    assert [(c.title, round(c.start_s)) for c in cuefile.parse(read_text(cue))] == [
        ("Club Night", 0), ("Artist 0 - Title 0", 10), ("Artist 1 - Title 1", 70), ("Nobody - Knows This", 132),
        ("Artist 2 - Title 2", 210)]
    assert w.core.keeper.book.__class__().shows[0].parts[0]["tracks"][2]["status"] == "by hand"

    # deleting the show removes its events and nothing else
    monkeypatch.setattr(shows_ui, "confirm", lambda *a: True)
    page.delete()
    assert pump(app, lambda: len(rb.items) == 3) and [i["Id"] for i in rb.items] == ["ROT", "ADS", "LIB"]
    assert os.path.isfile(cue)


def test_show_dialog_refuses_double_names(app, window, monkeypatch):        # noqa: F811
    page = window.pages["shows"]
    fill(monkeypatch, texts=["Club Night"])
    page.add()
    fill(monkeypatch, texts=["club night"], problem="There is already a show with this name")
    page.add()
    fill(monkeypatch, texts=["Other"], ticks=["Put the show into RadioBOSS's schedule"], problem="Choose at least one day")
    page.add()
    assert [s.name for s in window.core.keeper.book.shows] == ["Club Night"]


def test_cue_file_for_any_recording(app, window, tmp_path, show_audio, monkeypatch):       # noqa: F811
    page = window.pages["shows"]
    rec = save(tmp_path / "Recording.wav", show_audio)
    txt = tmp_path / "list.txt"
    txt.write_text("Artist 0 - Title 0\nArtist 2 - Title 2", "utf-8")
    monkeypatch.setattr(shows_ui.QFileDialog, "getOpenFileNames", lambda *a: ([str(rec)], ""))
    monkeypatch.setattr(shows_ui.QFileDialog, "getOpenFileName", lambda *a: (str(txt), ""))
    monkeypatch.setattr(shows_ui.CueDialog, "exec", lambda d: d._save())
    page.cue()
    assert pump(app, lambda: rec.with_suffix(".cue").exists(), 40)
    assert pump(app, lambda: page.cue_b.isEnabled()) and page.cue_b.text() == "Cue file for a recording..."
    assert [round(c.start_s) for c in cuefile.parse(read_text(str(rec.with_suffix(".cue"))))] == [0, 10, 210]
    txt.write_text("nothing useful", "utf-8")
    page.cue()
    assert pump(app, lambda: any(bad and "No songs were recognised" in t for bad, t in window.said), 40)


def test_scheduler_page(app, window, rb, monkeypatch):      # noqa: F811
    w, page = window, window.pages["scheduler"]
    w.go("scheduler")
    assert pump(app, lambda: len(page.model.rows) == 3)
    assert not page.off.isVisible() and "No event is in this group yet" in page.pause_info.text()

    def act(row, fn, cond):
        page.view.selectRow(row)
        fn()
        assert pump(app, lambda: cond() and page.on.isEnabled() and not page.loading), w.said
    act(0, page.group, lambda: rb.items[0]["GroupName"] == GROUP)
    act(1, page.group, lambda: rb.items[1]["GroupName"] == GROUP)
    assert pump(app, lambda: page.pause_info.text() == "Paused: Rotation, Ads")
    act(2, page.toggle, lambda: rb.items[2]["EnabledEvent"] == "False")
    fill(monkeypatch, texts=["Nightly library", "makelibrary main"])
    act(2, page.edit, lambda: rb.items[2]["TaskName"] == "Nightly library")
    assert rb.items[2]["Time"] == "2026-12-01 03:00:00" and rb.items[2]["Days"] == "1111111"
    fill(monkeypatch, texts=["News", r"C:\news.mp3"])
    act(0, page.add, lambda: len(rb.items) == 4 and rb.items[3]["FileName"] == r"C:\news.mp3")
    shot(w, "scheduler")
    monkeypatch.setattr(shows_ui, "confirm", lambda *a: True)
    act(0, page.run, lambda: rb.ran == ["ROT"])
    act(3, page.delete, lambda: len(rb.items) == 3)
    assert not [t for bad, t in w.said if bad]
    rb.fault = "refuse"
    act(0, page.toggle, lambda: any(bad and "Access denied" in t for bad, t in w.said))
    assert rb.items[0]["EnabledEvent"] == "True"


def test_audd_needs_a_key_and_keeps_it_secret(app, window, monkeypatch):      # noqa: F811
    w, page, s = window, window.pages["shows"], window.core.settings
    w.go("shows")
    monkeypatch.setattr(shows_ui.Form, "exec", lambda f: QDialog.DialogCode.Rejected)
    page.audd.click()
    assert not page.audd.isChecked() and not s.shows_audd
    fill(monkeypatch, texts=["my-audd-key"])
    page.audd.click()
    assert page.audd.isChecked() and s.shows_audd and s.tool_secret("audd", "key") == "my-audd-key"
    assert "my-audd-key" not in (w.core.db.path.parent / "settings.json").read_text("utf-8")
    assert pump(app, lambda: page.source.width() >= page.source.sizeHint().width())     # the whole path is visible
    assert page.audd_used.text() == "0 of 900 requests used in 31 days"
    monkeypatch.setattr(shows_ui.Form, "exec", lambda f: (f.findChild(shows_ui.QSpinBox).setValue(400), f._ok(), f.result())[2])
    assert page.audd_key() and s.shows_audd_limit == 400 and s.tool_secret("audd", "key") == "my-audd-key"
    assert "of 400 requests" in page.audd_used.text()
    shot(w, "shows-audd")
    page.audd.click()
    assert not s.shows_audd


def test_without_the_api(app, window):      # noqa: F811
    w, page = window, window.pages["scheduler"]
    w.core.service.api = None
    w.go("scheduler")
    assert page.off.isVisible() and not page.on.isVisible()
    shot(w, "scheduler-off")
    with pytest.raises(RuntimeError, match="not connected"):
        w.core.sync_shows()


def test_other_tools_do_not_have_the_pages(app, start):     # noqa: F811
    w = start("csv").win
    assert "shows" not in w.pages and "scheduler" not in w.pages
    assert not [x for x in w.findChildren(QLabel) if "Syndicated" in x.text()]
