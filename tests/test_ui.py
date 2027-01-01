"""The real window, off screen, for every playout tool."""
import json
import os
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QPA_FONTDIR", r"C:\Windows\Fonts")

from PySide6.QtWidgets import QApplication, QLabel, QMessageBox       # noqa: E402

from automarker.db import Status                            # noqa: E402
from automarker.playout import TOOLS, ConnectionState       # noqa: E402
from automarker.ui import pages                             # noqa: E402
from automarker.ui.app import Windows                       # noqa: E402

from .helpers import analysis, tone                         # noqa: E402

SHOTS = os.environ.get("AUTOMARKER_SHOTS")


@pytest.fixture(scope="session")
def app():
    from automarker.ui.widgets import apply_theme
    a = QApplication.instance() or QApplication([])
    apply_theme(a)
    return a


def pump(app, cond, timeout=15.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        app.processEvents()
        if cond():
            return True
        time.sleep(0.01)        # lets the background threads run
    return False


@pytest.fixture
def start(app, tmp_path, monkeypatch):
    opened = []
    monkeypatch.setenv("AUTOMARKER_DATA", str(tmp_path / "data"))
    music = tmp_path / "music"
    music.mkdir()
    import soundfile
    for i in range(6):
        soundfile.write(music / f"song {i}.wav", tone(4), 44100)

    def go(tool, **settings):
        (tmp_path / "data").mkdir(exist_ok=True)
        (tmp_path / "data" / "settings.json").write_text(json.dumps(
            {"playout": tool, "folders": [str(music)], "min_duration_s": 1, **settings}), "utf-8")
        w = Windows()
        opened.append(w)
        return w
    yield go
    for w in opened:
        w.win.replaced = True
        w.win.core.processor.stop(5)
        w.win.release()
        w.win.close()


@pytest.mark.parametrize("tool", [t for t in TOOLS if t != "radioboss"])
def test_every_page_works_for_every_tool(app, start, tool):
    w = start(tool).win
    info = TOOLS[tool].info
    assert pump(app, lambda: w.core.service.diagnostics or w.core.service.message != "Not connected yet")
    for name in w.pages:
        w.go(name)
        app.processEvents()
        if SHOTS:
            w.grab().save(os.path.join(SHOTS, f"{tool}-{name}.png"))
        for text in (x.text() for x in w.pages[name].findChildren(QLabel)):
            assert "RadioBOSS" not in text, (name, text)
    assert set(w.pages["editor"].ui) == set(info.markers)
    assert set(w.pages["bulk"].checks) <= set(info.markers)
    if info.uses_folders:
        assert pump(app, lambda: w.core.service.state == ConnectionState.CONNECTED)
        assert pump(app, lambda: len(w.pages["library"].model.rows) == 6 or w.go("library"))
    else:
        assert not w.core.service.writable


def test_trial_run_editing_and_export(app, start, tmp_path, monkeypatch):
    windows = start("csv", use_gpu=False)
    w = windows.win
    assert pump(app, lambda: w.core.service.writable and w.core.view.library_counts()["total"] == 6)
    monkeypatch.setattr("automarker.worker.analyse", fake_analysis)
    monkeypatch.setattr(w.core.processor, "_get_pool", lambda: Pool())
    asked = []
    monkeypatch.setattr(pages, "ask", lambda parent, title, text, *answers: asked.append(title) or 0)
    w.pages["bulk"]._start()
    assert pump(app, lambda: w.core.processor.session and not w.core.processor.running)
    assert asked == ["Try a few songs first"] and w.core.view.library_counts()["verified"] == 5
    w.pages["bulk"]._start()        # the trial is over, now everything without another question
    assert pump(app, lambda: not w.core.processor.running and w.core.view.library_counts()["verified"] == 6)
    assert len(asked) == 1

    key = w.core.view.one("SELECT key FROM tracks ORDER BY key")["key"]
    editor = w.pages["editor"]
    editor.load(key)
    assert pump(app, lambda: editor.t is not None and editor.t.audio is not None)
    editor._set("intro", 1500)
    editor._save()
    assert pump(app, lambda: not editor.dirty)
    assert w.core.service.store.read_track(key).positions()["intro"] == 1500
    assert w.core.view.track(key)["status"] in (Status.COMPLETED, "")

    out = tmp_path / "list.csv"
    monkeypatch.setattr(pages.QFileDialog, "getSaveFileName", lambda *a: (str(out), ""))
    told = []
    monkeypatch.setattr(QMessageBox, "information", lambda *a: told.append(a[2]))
    w.pages["connection"]._export()
    assert pump(app, lambda: told) and "6 track(s)" in told[0] and "1.500" in out.read_text("utf-8-sig")


def test_switching_keeps_both_histories(app, start):
    windows = start("csv")
    first = windows.win
    assert pump(app, lambda: first.core.service.writable)
    first.core.tool_change.emit("mairlist")
    assert pump(app, lambda: windows.win is not first and windows.win.core.service.writable)
    assert windows.win.core.settings.playout == "mairlist" and first.replaced
    assert windows.win.core.db.path.name == "automarker-mairlist.db"
    assert windows.win.stack.currentWidget() is windows.win.pages["connection"]


def test_connection_settings_and_report(app, start, monkeypatch):
    w = start("radiodj").win
    page = w.pages["connection"]
    w.go("connection")
    page.inputs["host"].setText("127.0.0.1")
    page.inputs["port"].setText("9")
    page.inputs["password"].setText("geheim")
    page._save()
    assert pump(app, lambda: w.core.service.state == ConnectionState.ERROR)
    saved = (w.core.db.path.parent / "settings.json").read_text("utf-8")
    assert "geheim" not in saved and w.core.settings.tool_secret("radiodj", "password") == "geheim"
    page._copy()
    assert pump(app, lambda: "RadioDJ" in QApplication.clipboard().text())
    text = QApplication.clipboard().text()
    assert "127.0.0.1:9" in text or "cannot be reached" in text
    assert "geheim" not in text


def fake_analysis(path, length):
    a = analysis(4000)
    a.beats = a.downbeats = a.phrases = a.sections = a.vocals = a.strong_vocals = a.drums = []
    a.content_end, a.decay_start, a.decay_12, a.quiet_from = 3900, 3500, 3600, 3800
    st = os.stat(path)
    return {"ok": True, "data": a.to_json(), "peaks": b"\0" * 20, "size": st.st_size, "mtime": st.st_mtime,
            "engine": a.engine, "length_ms": a.length_ms}


class Pool:
    """Analysis without worker processes; everything after it is the real code."""
    def submit(self, fn, *args):
        from concurrent.futures import Future
        f = Future()
        f.set_result(fake_analysis(*args))
        return f
