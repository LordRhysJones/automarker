"""Dashboard, library, bulk processing, queue, logs, reports, connection and settings pages."""
from __future__ import annotations

import json
import os
from functools import lru_cache
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices, QGuiApplication
from PySide6.QtWidgets import (QAbstractItemView, QButtonGroup, QCheckBox, QComboBox, QDialog, QDoubleSpinBox, QFileDialog,
                               QFormLayout, QGridLayout, QLineEdit, QListWidget, QMenu, QMessageBox,
                               QPlainTextEdit, QProgressBar, QRadioButton, QScrollArea, QSpinBox, QSplitter,
                               QTabWidget, QVBoxLayout, QWidget)

from .. import recommend as rec
from .. import reports
from ..config import data_dir
from ..db import Status, now
from ..markers import AUTO_KEYS, MARKERS, decode, fmt
from ..processor import MODES, restore
from ..playout import TOOLS, ConnectionState, ExportService
from ..playout.radioboss import detect_installations
from ..support import report
from .widgets import (ACCENT, BAD, MUTED, OK, STATUS_COLORS, TEXT, WARN, Page, Table, Tile, button, duration,
                      label, panel, row, selected_rows, table_view)

BULK_LABEL = "ANALYSE & AUTO-MARK ENTIRE LIBRARY"
SHORT = {"start": "Start", "mixstart": "MixSt", "fadein": "FadeIn", "intro": "Intro", "outro": "Outro",
         "fadeout": "FadeOut", "mix": "Mix", "end": "End", "hookin": "HookIn", "hookout": "HookOut"}
STATE_COLORS = {ConnectionState.CONNECTED: OK, ConnectionState.READ_ONLY: WARN,
                ConnectionState.DISCONNECTED: MUTED, ConnectionState.ERROR: BAD}


def confirm(parent, title: str, text: str, action: str) -> bool:
    box = QMessageBox(QMessageBox.Icon.Question, title, text, parent=parent)
    box.setTextFormat(Qt.TextFormat.PlainText)
    yes = box.addButton(action, QMessageBox.ButtonRole.AcceptRole)
    box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
    box.exec()
    return box.clickedButton() is yes


def tool_list(current: str) -> QComboBox:
    box = QComboBox()
    for tool, service in TOOLS.items():
        box.addItem(service.info.name + ("" if service.info.tested else "  (new, please report problems)"), tool)
    box.setCurrentIndex(max(0, box.findData(current)))
    return box


def choose_tool(settings) -> bool:
    """Asked once, when the program starts for the first time."""
    d = QDialog()
    d.setWindowTitle("AutoMarker")
    box = tool_list("radioboss" if detect_installations() else "radiodj")
    how = label("", "muted", True)
    how.setMinimumHeight(70)

    def show() -> None:
        how.setText(TOOLS[box.currentData()].info.how)
    box.currentIndexChanged.connect(lambda _i: show())
    show()
    lay = QVBoxLayout(d)
    lay.setContentsMargins(24, 20, 24, 20)
    lay.setSpacing(12)
    for w in (label("Which playout software do you use?", "h1"), box, how,
              label("You can change this later on the page Playout Software.", "muted")):
        lay.addWidget(w)
    lay.addLayout(row(None, button("Continue", d.accept, "primary")))
    d.setFixedWidth(560)
    if d.exec() != QDialog.DialogCode.Accepted:
        return False
    settings.playout = box.currentData()
    return True


def ask(parent, title: str, text: str, *answers: str) -> int:
    """Index of the chosen answer, -1 = cancelled."""
    box = QMessageBox(QMessageBox.Icon.Question, title, text, parent=parent)
    box.setTextFormat(Qt.TextFormat.PlainText)
    buttons = [box.addButton(a, QMessageBox.ButtonRole.ActionRole) for a in answers]
    box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
    box.exec()
    return buttons.index(box.clickedButton()) if box.clickedButton() in buttons else -1


def begin(parent, core, mode: str, keys=None) -> bool:
    """Start a run, after the two questions that matter for tools other than RadioBOSS."""
    info, s = core.service.info, core.settings
    if info.sets_own and info.id not in s.preserve:
        n = ask(parent, "Existing cue points",
                f"{info.name} can set cue points by itself, and AutoMarker cannot tell those from cue points you set by "
                "hand.\n\nReplace them with AutoMarker's, or only fill in what is missing? Everything that is "
                "replaced is backed up first and can be restored.", "Replace", "Only fill in missing ones")
        if n < 0:
            return False
        s.preserve_manual = n == 1
        core.save_settings()
    if keys is None and not info.tested and not core.view.one("SELECT 1 FROM marker_log WHERE status = 'verified'"):
        n = ask(parent, "Try a few songs first",
                f"AutoMarker follows what is publicly known about how {info.name} stores markers, but has not been tested with the program "
                "itself yet.\n\nMark five songs first, check them there, and then continue with the whole library.",
                "Mark five songs", "Mark everything")
        if n < 0:
            return False
        if n == 0:
            keys = [r["key"] for r in core.view.all("SELECT key FROM tracks WHERE present = 1 AND excluded = '' "
                                                    "ORDER BY artist COLLATE NOCASE, title COLLATE NOCASE LIMIT 5")]
            mode = "selected"
    return core.process(mode, keys)


def unfinished(core):
    return None if core.processor.running else core.view.unfinished_session()


# ------------------------------------------------------------------------------------------
class Dashboard(Page):
    def __init__(self, core, go):
        super().__init__(core, "Dashboard")
        self.go = go
        info = core.service.info
        self.bulk = button(BULK_LABEL, self._start, "big",
                           "Finds tracks without markers, analyses each one, saves the markers and reads every one of "
                           "them back")
        self.hint = label("", "muted", True)
        self.body.addWidget(self.bulk)
        self.body.addWidget(self.hint)
        self.tiles = {k: Tile(t) for k, t in (
            ("state", info.name), ("total", "Tracks in library"), ("waiting", "Waiting to be marked"),
            ("analysed", "Analysed"), ("verified", info.saved), ("attention", "Need attention"))}
        grid = QGridLayout()
        grid.setSpacing(10)
        for i, t in enumerate(self.tiles.values()):
            grid.addWidget(t, i // 3, i % 3)
        self.body.addLayout(grid)
        self.run_text = label("", "", True)
        self.bar = QProgressBar()
        self.now = panel(self.run_text, self.bar, title="Current run")
        self.body.addWidget(self.now)
        self.events = Table(["Time", "Track", "Message"],
                            color=lambda r, c: STATUS_COLORS.get(r[3]) if c == 2 else MUTED if c == 0 else None)
        self.body.addWidget(label("Recent activity", "h2"))
        self.body.addWidget(table_view(self.events, [150, 300, 600], False), 1)
        core.library_changed.connect(self._if_visible)
        core.connection_changed.connect(self._if_visible)
        core.engine_event.connect(self._engine)

    def _if_visible(self) -> None:
        if self.isVisible():
            self.shown()

    def shown(self) -> None:
        c = self.core.view.library_counts()
        st = self.core.service.state
        self.tiles["state"].set(st.value, STATE_COLORS[st])
        self.tiles["total"].set(c["total"] - c["excluded"])
        self.tiles["waiting"].set(c["waiting"], ACCENT if c["waiting"] else TEXT)
        self.tiles["analysed"].set(c["analysed"])
        self.tiles["verified"].set(c["verified"], OK if c["verified"] else TEXT)
        self.tiles["attention"].set(c["attention"], WARN if c["attention"] else TEXT)
        running = self.core.processor.running
        self.now.setVisible(running)
        open_session = unfinished(self.core)
        self.bulk.setEnabled(self.core.service.writable and not running)
        self.hint.setText(
            "Processing is running. Open Bulk Auto-Marker for details." if running else
            self.core.service.message if not self.core.service.writable else
            f"An earlier run is unfinished ({open_session['started']}). The button continues where it stopped."
            if open_session else
            f"{c['excluded']} jingles, voice tracks and very long files are left out. Markers you set yourself are kept."
            if self.core.settings.preserve_manual else "Existing markers will be replaced (see Settings).")
        self.events.set([(r["at"], (r["key"] or "").rsplit("\\", 1)[-1], r["message"], r["level"]) for r in
                         self.core.view.all("SELECT * FROM events ORDER BY id DESC LIMIT 100")])

    def _start(self) -> None:
        s = unfinished(self.core)
        if s:
            self.core.processor.resume_session(s["id"])
        elif not begin(self, self.core, "missing"):
            return
        self.go("bulk")

    def _engine(self, kind: str, info: dict) -> None:
        if not self.isVisible():
            return
        if kind == "progress" and info:
            self.now.show()
            done = info["eligible"] - info["pending"]
            self.bar.setMaximum(max(1, info["eligible"]))
            self.bar.setValue(done)
            self.run_text.setText(f"{done:,} of {info['eligible']:,} tracks done, {info['completed']:,} verified, "
                                  f"{info['partial'] + info['failed']:,} with problems. "
                                  f"Time left: {duration(info['eta_s'])}")
        elif kind in ("state", "finished"):
            self.shown()


# ------------------------------------------------------------------------------------------
FILTERS = {
    "All tracks": "1", "Waiting to be marked": "t.excluded = '' AND t.status IN ('', 'Pending')",
    "Missing markers": None, "With existing markers": None,
    "Not analysed": "t.excluded = '' AND a.key IS NULL", "Analysed": "a.key IS NOT NULL",
    "Verified": f"t.status = '{Status.COMPLETED}'", "Partially completed": f"t.status = '{Status.PARTIAL}'",
    "Failed": f"t.status IN ('{Status.VERIFY_FAILED}', '{Status.ANALYSIS_FAILED}')",
    "Low confidence or needs review": "(t.confidence < :low OR t.review <> '')",
    "Left out (jingles, shows ...)": "t.excluded <> ''",
}
L_KEY, L_PATH = 11, 12


class Library(Page):
    HEAD = ["Title", "Artist", "Album", "Length", "Genre", "BPM", "Stored", "Recommended", "Analysis",
            "Verification", "Confidence"]

    def __init__(self, core):
        super().__init__(core, "Music Library")
        info = core.service.info
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search title, artist, album or folder")
        self.search.setClearButtonEnabled(True)
        self.filter = QComboBox()
        self.filter.addItems(FILTERS)
        self.count = label("", "muted")
        self.b_process = button("Analyse & mark selected", self._process, "primary",
                                "Analyses the selected tracks, writes their markers and verifies them")
        self.b_edit = button("Open in editor", lambda: self._open(self.core.open_editor))
        self.b_folder = button("Add folder...", self._add_folder,
                               tip="Also process music in this folder" if not info.known_only else
                               f"For finding audio files. Only tracks {info.name} has can be marked")
        self.b_refresh = button("Refresh", lambda: self.core.refresh(True))
        self.body.addLayout(row(self.search, self.filter, self.count, spacing=10))
        self.model = Table(self.HEAD, self._text, self._color, self._tip)
        self.view = table_view(self.model, [200, 140, 110, 60, 80, 50, 120, 120, 80, 150, 90])
        self.view.doubleClicked.connect(lambda _i: self._open(self.core.open_editor))
        self.view.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.view.customContextMenuRequested.connect(self._menu)
        self.body.addWidget(self.view, 1)
        self.empty = label("", "muted", True)
        self.body.addWidget(self.empty)
        self.body.addLayout(row(self.b_process, self.b_edit, None, self.b_folder, self.b_refresh))
        self.delay = QTimer(self)
        self.delay.setSingleShot(True)
        self.delay.timeout.connect(self.reload)
        self.search.textChanged.connect(lambda _t: self.delay.start(250))
        self.filter.currentIndexChanged.connect(lambda _i: self.reload())
        self.view.selectionModel().selectionChanged.connect(lambda *_: self._buttons())
        self.model.modelReset.connect(self._buttons)
        core.library_changed.connect(self._changed)
        core.track_changed.connect(lambda _k: self.delay.start(1500) if self.isVisible() else None)
        core.engine_event.connect(self._engine)
        core.connection_changed.connect(self._buttons)
        self._lookup = lru_cache(4000)(self._load_details)

    def shown(self) -> None:
        self.reload()

    def _changed(self) -> None:
        if self.isVisible():
            self.reload()

    def _engine(self, kind: str, info: dict) -> None:
        if kind == "scan" and self.isVisible():
            self.count.setText(f"Reading: {info['count']:,} tracks")
        elif kind in ("state", "finished"):
            self._buttons()

    def reload(self) -> None:
        name = self.filter.currentText()
        cond = FILTERS[name] or "1"
        args = {"low": self.core.settings.high_confidence}
        text = self.search.text().strip()
        if text:
            cond += (" AND (t.title LIKE :q ESCAPE '^' OR t.artist LIKE :q ESCAPE '^' OR "
                     "t.album LIKE :q ESCAPE '^' OR t.path LIKE :q ESCAPE '^')")
            args["q"] = "%" + text.replace("^", "^^").replace("%", "^%").replace("_", "^_") + "%"
        sql = ("SELECT t.*, a.key IS NOT NULL AS analysed FROM tracks t LEFT JOIN analysis a ON a.key = t.key "
               f"WHERE t.present = 1 AND {cond} ORDER BY t.excluded <> '', t.artist COLLATE NOCASE, t.title COLLATE NOCASE")
        with self.core.view._lock:
            found = self.core.view.con.execute(sql, args).fetchall()
        enabled = self.core.service.enabled_markers()
        rows = []
        for r in found:
            have = self.core.rows.get(r["key"])
            marks = [k for k, v in have.markers_raw.items() if v >= 0] if have else []
            if name == "With existing markers" and not marks:
                continue
            if name == "Missing markers" and (r["excluded"] or r["status"] == Status.COMPLETED
                                              or all(k in marks for k in enabled)):
                continue
            analysis = ("Left out" if r["excluded"] else "Failed" if r["status"] == Status.ANALYSIS_FAILED else
                        "Analysed" if r["analysed"] else "–")
            check = r["status"] if r["status"] != Status.ANALYSIS_FAILED else ""
            if r["review"] and r["status"] == Status.COMPLETED:
                check = "Needs review"
            rows.append([r["title"] or os.path.basename(r["path"]), r["artist"], r["album"], r["length_ms"], r["genre"],
                         r["bpm"], ", ".join(SHORT[k] for k in marks), "", analysis, check, r["confidence"],
                         r["key"], r["path"], r["error"] or r["excluded"] or r["review"]])
        keep = {r[L_KEY] for r in selected_rows(self.view)}
        scroll = self.view.verticalScrollBar().value()
        self._lookup.cache_clear()
        self.model.set(rows)
        h = self.view.horizontalHeader()
        if h.sortIndicatorSection() >= 0:
            self.model.sort(h.sortIndicatorSection(), h.sortIndicatorOrder())
        if keep:
            sm = self.view.selectionModel()
            for i, r in enumerate(self.model.rows):
                if r[L_KEY] in keep:
                    sm.select(self.model.index(i, 0), sm.SelectionFlag.Select | sm.SelectionFlag.Rows)
        self.view.verticalScrollBar().setValue(scroll)
        self.count.setText(f"{len(rows):,} tracks")
        self.empty.setVisible(not rows)
        self.empty.setText("" if rows else f"{self.core.service.info.name} is not connected, so the library cannot be read. "
                           "Open Playout Software to see why." if self.core.service.store is None else
                           "No tracks match. Clear the search, choose another filter, or add a music folder.")

    def _load_details(self, key: str):
        """Recommended markers and measured tempo, read only for rows that are on screen."""
        r = self.core.view.one("SELECT data FROM recommendations WHERE key = ?", (key,))
        a = self.core.view.one("SELECT json_extract(data, '$.bpm') b FROM analysis WHERE key = ?", (key,))
        recs = rec.from_json(r["data"]) if r else {}
        return recs, (f"{a['b']:.0f}" if a and a["b"] else "")

    def _text(self, r, c):
        if c == 3:
            return fmt(r[3])[:-3] if r[3] else "–"
        if c == 5:
            return r[5] or self._lookup(r[L_KEY])[1]
        if c == 7:
            return ", ".join(SHORT[k] for k, v in self._lookup(r[L_KEY])[0].items()
                             if v.needed and k in self.core.service.info.markers)
        if c == 10:
            return f"{r[10]:.0%}" if r[10] is not None else ""
        return r[c]

    def _color(self, r, c):
        if c == 9:
            return WARN if r[9] == "Needs review" else STATUS_COLORS.get(r[9])
        if c == 8:
            return {"Failed": BAD, "Analysed": OK}.get(r[8], MUTED)
        if c == 10 and r[10] is not None:
            s = self.core.settings
            return OK if r[10] >= s.high_confidence else WARN if r[10] >= s.medium_confidence else BAD
        return None

    def _tip(self, r, c):
        if c == 6 and (t := self.core.rows.get(r[L_KEY])):
            return "\n".join(f"{MARKERS[k].label}: {fmt(v)}" for k, v in t.positions().items() if v is not None)
        if c == 7:
            return "\n".join(f"{MARKERS[k].label}: {fmt(v.position)} ({v.confidence:.0%}) {v.reason}"
                             for k, v in self._lookup(r[L_KEY])[0].items() if k in self.core.service.info.markers)
        return r[13] if c in (8, 9) and r[13] else r[L_PATH]

    def _buttons(self) -> None:
        n = len(self.view.selectionModel().selectedRows())
        self.b_process.setEnabled(n > 0 and self.core.service.writable and not self.core.processor.running)
        self.b_process.setText(f"Analyse && mark {n:,} selected" if n else "Analyse && mark selected")
        self.b_edit.setEnabled(n == 1)

    def _process(self, keys=None) -> None:
        keys = keys or [r[L_KEY] for r in selected_rows(self.view)]
        if keys and begin(self, self.core, "selected", keys):
            self.core.message.emit(f"Processing {len(keys)} track(s). See Bulk Auto-Marker for progress.", False)

    def _open(self, signal) -> None:
        sel = selected_rows(self.view)
        if sel:
            signal.emit(sel[0][L_KEY])

    def _menu(self, pos) -> None:
        sel = selected_rows(self.view)
        if not sel:
            return
        ready = self.core.service.writable and not self.core.processor.running
        menu = QMenu(self)
        menu.addAction("Open in editor", lambda: self._open(self.core.open_editor))
        menu.addAction("Use in transition preview", lambda: self._open(self.core.open_transition))
        menu.addSeparator()
        folder = os.path.dirname(sel[0][L_KEY])
        menu.addAction("Analyse and mark selected", self._process).setEnabled(ready)
        act = menu.addAction("Analyse and mark everything in this folder", lambda: self._process(
            [r["key"] for r in self.core.view.all("SELECT key FROM tracks WHERE present = 1 AND excluded = ''")
             if r["key"].startswith(folder + "\\")]))
        act.setEnabled(ready)
        menu.addSeparator()
        menu.addAction("Show file in Explorer", lambda: QDesktopServices.openUrl(
            QUrl.fromLocalFile(os.path.dirname(sel[0][L_PATH]))))
        menu.exec(self.view.viewport().mapToGlobal(pos))

    def _add_folder(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "Choose a music folder")
        if d:
            d = os.path.normpath(d)
            if d not in self.core.settings.folders:
                self.core.settings.folders.append(d)
                self.core.save_settings()
            self.core.refresh(True)


# ------------------------------------------------------------------------------------------
def keep_text(core) -> str:
    info = core.service.info
    return f"Keep cue points that {info.name} already has" if info.sets_own else "Keep markers that were set by hand"


class Bulk(Page):
    MODE_TEXT = {
        "missing": "Only tracks that still lack one of the markers ticked on the right. Recommended.",
        "full": "Every music track. Tracks that have not changed use their stored analysis.",
        "reanalyse": "Every music track, with a completely new analysis. Takes longest.",
        "failed": "Only tracks that failed or were partially completed before.",
    }

    def __init__(self, core):
        super().__init__(core, "Bulk Auto-Marker")
        self.start_b = button(BULK_LABEL, self._start, "big")
        self.body.addWidget(self.start_b)
        self.resume_text = label("", "", True)
        self.resume_b = button("Continue", self._resume, "primary")
        self.discard_b = button("Discard", self._discard, tip="Markers that were already saved stay as they are")
        self.resume_box = panel(row(self.resume_text, None, self.discard_b, self.resume_b))
        self.body.addWidget(self.resume_box)

        self.modes = QButtonGroup(self)
        left = QVBoxLayout()
        for i, m in enumerate(self.MODE_TEXT):
            b = QRadioButton(MODES[m])
            b.setProperty("mode", m)
            b.setChecked(i == 0)
            self.modes.addButton(b, i)
            left.addWidget(b)
            t = label(self.MODE_TEXT[m], "muted", True)
            t.setIndent(22)
            left.addWidget(t)
        self.checks = {}
        grid = QGridLayout()
        for i, k in enumerate(k for k in AUTO_KEYS if k in core.service.info.markers):
            c = QCheckBox(MARKERS[k].label)
            c.setToolTip(MARKERS[k].description)
            c.toggled.connect(self._save)
            self.checks[k] = c
            grid.addWidget(c, i // 2, i % 2)
        self.keep = QCheckBox(keep_text(core))
        self.keep.toggled.connect(self._save)
        self.setup = QWidget()
        lay = row(panel(left, title="Which tracks"), panel(grid, self.keep, None, title="Which markers"))
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setStretch(0, 3)
        lay.setStretch(1, 2)
        self.setup.setLayout(lay)
        self.body.addWidget(self.setup)

        self.state = label("", "h2")
        self.current = label("", "", True)
        self.current.setMinimumHeight(38)
        self.bar = QProgressBar()
        self.pause_b = button("Pause", self._pause)
        self.stop_b = button("Stop", self._stop, tip="Finishes the track being written, then stops. You can continue later.")
        self.counts = {k: Tile(t) for k, t in (
            ("eligible", "To process"), ("analysed", "Analysed"), ("updated", "Updated"), ("completed", "Verified"),
            ("partial", "Partial"), ("failed", "Failed"), ("pending", "Remaining"))}
        tiles = QGridLayout()
        tiles.setSpacing(8)
        for i, t in enumerate(self.counts.values()):
            tiles.addWidget(t, 0, i)
        self.speed = label("", "muted")
        self.live = panel(row(self.state, None, self.pause_b, self.stop_b), self.current, self.bar, self.speed)
        self.body.addWidget(self.live)
        self.tiles_w = QWidget()
        tiles.setContentsMargins(0, 0, 0, 0)
        self.tiles_w.setLayout(tiles)
        self.body.addWidget(self.tiles_w)
        self.done = Table(["Time", "Track", "Result", "Details"],
                          color=lambda r, c: STATUS_COLORS.get(r[2]) if c == 2 else None)
        self.done_view = table_view(self.done, [80, 380, 170, 400], False)
        self.done_view.doubleClicked.connect(lambda i: core.open_editor.emit(self.done.rows[i.row()][4]))
        self.body.addWidget(self.done_view, 1)
        self.body.addStretch(0)
        self.stages: dict[str, tuple[str, str]] = {}
        core.engine_event.connect(self._engine)
        core.connection_changed.connect(self._sync)
        core.library_changed.connect(self._sync)
        self._sync()

    def shown(self) -> None:
        for k, c in self.checks.items():
            c.blockSignals(True)
            c.setChecked(self.core.settings.update_markers[k])
            c.blockSignals(False)
        self.keep.blockSignals(True)
        self.keep.setChecked(self.core.settings.preserve_manual)
        self.keep.blockSignals(False)
        self._sync()

    def _save(self, _on: bool) -> None:
        for k, c in self.checks.items():
            self.core.settings.update_markers[k] = c.isChecked()
        if self.keep.isChecked() != self.core.settings.preserve_manual:
            self.core.settings.preserve_manual = self.keep.isChecked()
        self.core.save_settings()
        self._sync()

    def _sync(self) -> None:
        running = self.core.processor.running
        s = unfinished(self.core)
        self.start_b.setVisible(not running)
        self.start_b.setEnabled(self.core.service.writable and any(c.isChecked() for c in self.checks.values()))
        self.start_b.setToolTip("" if self.core.service.writable else self.core.service.message)
        self.setup.setVisible(not running)
        self.live.setVisible(running)
        self.tiles_w.setVisible(running or self.core.processor.session is not None)
        self.done_view.setVisible(running or bool(self.done.rows))
        self.resume_box.setVisible(s is not None)
        if s:
            c = self.core.view.session_counts(s["id"])
            self.resume_text.setText(f"The run from {s['started']} ({MODES[s['mode']]}) is unfinished: {c['pending']:,} "
                                     f"of {c['eligible']:,} tracks are still waiting.")
            self.resume_b.setEnabled(self.core.service.writable)

    def _start(self) -> None:
        mode = self.modes.checkedButton().property("mode")
        old = unfinished(self.core)
        if old:
            if not confirm(self, "Unfinished run", "An earlier run is not finished. Starting a new one discards its "
                           "waiting tracks; markers already written stay as they are.", "Start new run"):
                return
            self.core.processor.cancel(old["id"])
        elif mode in ("full", "reanalyse") and not self.core.settings.preserve_manual:
            if not confirm(self, "Replace existing markers", "Markers that were set by hand will also be replaced. "
                           "They are backed up first and can be restored under Verification & Logs.", "Replace markers"):
                return
        self.done.set([])
        begin(self, self.core, mode)
        self._sync()

    def _resume(self) -> None:
        s = unfinished(self.core)
        if s:
            try:
                self.core.processor.resume_session(s["id"])
            except Exception as e:
                self.core.message.emit(str(e), True)
            self._sync()

    def _discard(self) -> None:
        s = unfinished(self.core)
        if s and confirm(self, "Discard run", "The waiting tracks are removed from the queue. Markers already saved "
                         "stay as they are, and the report is kept.", "Discard run"):
            self.core.processor.cancel(s["id"])
            self._sync()

    def _pause(self) -> None:
        p = self.core.processor
        p.resume() if p.paused else p.pause()

    def _stop(self) -> None:
        self.stop_b.setEnabled(False)
        self.state.setText("Stopping after the current write")
        self.core.processor.stop()

    def _engine(self, kind: str, info: dict) -> None:
        if kind == "state":
            self._sync()
            st = info["state"]
            self.state.setText(info.get("message") or {
                "scanning": "Reading the music library", "running": "Processing", "paused": "Paused",
                "auditing": "Final check of everything written", "waiting": "Waiting"}[st])
            self.pause_b.setText("Resume" if st == "paused" else "Pause")
            self.pause_b.setEnabled(st in ("running", "paused"))
            self.stop_b.setEnabled(True)
            if st == "scanning":
                self.stages.clear()
                self.bar.setRange(0, 0)
                self.current.setText("")
                self.speed.setText("The first track takes up to a minute longer, while the vocal detection loads.")
        elif kind == "stage":
            if info["key"] in self.core.processor.current:
                self.stages[info["key"]] = (info["title"], info["stage"])
            self._show_stages()
        elif kind == "track":
            title = self.stages.pop(info["key"], (os.path.basename(info["key"]), ""))[0]
            rows = [(now()[11:], title, info["status"], info["error"], info["key"]), *self.done.rows[:499]]
            self.done.set(rows)
            self._show_stages()
        elif kind == "progress" and info:
            self._progress(info)
        elif kind == "finished":
            self.stages.clear()
            if self.core.processor.session:
                self._progress(self.core.processor.progress())
            self._sync()

    def _show_stages(self) -> None:
        self.current.setText("\n".join(f"{t}: {st}" for t, st in list(self.stages.values())[:4]))

    def _progress(self, c: dict) -> None:
        if not c:
            return
        for k, tile in self.counts.items():
            bad = k in ("partial", "failed") and c[k]
            tile.set(c[k], (WARN if k == "partial" else BAD) if bad else OK if k == "completed" else TEXT)
        self.bar.setRange(0, max(1, c["eligible"]))
        self.bar.setValue(c["eligible"] - c["pending"])
        rate = f"{c['rate']:.0f} tracks per minute, " if c.get("rate") else ""
        self.speed.setText(f"{rate}time left {duration(c.get('eta_s'))}.  {c['markers_verified']:,} markers verified, "
                           f"{c['markers_failed']:,} failed, {c['markers_review']:,} held for review.")


# ------------------------------------------------------------------------------------------
class Queue(Page):
    def __init__(self, core):
        super().__init__(core, "Processing Queue")
        self.filter = QComboBox()
        self.filter.addItems(["Everything", Status.PENDING, "In progress", Status.COMPLETED, Status.PARTIAL,
                              Status.VERIFY_FAILED, Status.ANALYSIS_FAILED, Status.SKIPPED])
        self.filter.currentIndexChanged.connect(lambda _i: self.shown())
        self.info = label("", "muted")
        self.retry = button("Retry failed tracks", self._retry, "primary")
        self.body.addLayout(row(self.filter, self.info, None, self.retry))
        self.model = Table(["#", "Track", "Status", "Attempts", "Started", "Finished", "Message"],
                           color=lambda r, c: STATUS_COLORS.get(r[2]) if c == 2 else None)
        self.view = table_view(self.model, [50, 340, 170, 80, 145, 145, 320])
        self.view.doubleClicked.connect(lambda i: core.open_editor.emit(self.model.rows[i.row()][7]))
        self.body.addWidget(self.view, 1)
        self.delay = QTimer(self)
        self.delay.setSingleShot(True)
        self.delay.timeout.connect(self.shown)
        core.engine_event.connect(self._engine)

    def _engine(self, kind: str, _info) -> None:
        if self.isVisible() and kind in ("track", "state", "finished") and not self.delay.isActive():
            self.delay.start(700)

    def shown(self) -> None:
        db = self.core.view
        self.retry.setEnabled(self.core.service.writable and not self.core.processor.running
                              and db.library_counts()["attention"] > 0)
        s = db.one("SELECT * FROM sessions ORDER BY id DESC LIMIT 1")
        if s is None:
            self.info.setText("Nothing has been processed yet. Start a run from Bulk Auto-Marker.")
            return
        f = self.filter.currentText()
        wanted = None if f == "Everything" else list(Status.ACTIVE) if f == "In progress" else [f]
        cond = f" AND q.status IN ({','.join('?' * len(wanted))})" if wanted else ""
        rows = db.all("SELECT q.*, t.title, t.artist, t.path FROM queue q LEFT JOIN tracks t ON t.key = q.key "
                      f"WHERE q.session_id = ?{cond} ORDER BY q.position", (s["id"], *(wanted or [])))
        scroll = self.view.verticalScrollBar().value()
        self.model.set([(r["position"] + 1, f"{r['artist'] or ''} – {r['title'] or ''}".strip(" –") or r["key"],
                         r["status"], r["attempts"] + (1 if r["started"] else 0), r["started"], r["finished"],
                         r["error"], r["key"]) for r in rows])
        self.view.verticalScrollBar().setValue(scroll)
        self.info.setText(f"{MODES[s['mode']]}, started {s['started']}, {s['state']}. {len(rows):,} shown")

    def _retry(self) -> None:
        if unfinished(self.core) and not confirm(
                self, "Unfinished run", "An earlier run is unfinished. Retrying failed tracks discards its waiting "
                "tracks.", "Retry failed tracks"):
            return
        if s := unfinished(self.core):
            self.core.processor.cancel(s["id"])
        self.core.process("failed")


# ------------------------------------------------------------------------------------------
class Logs(Page):
    def __init__(self, core):
        super().__init__(core, "Verification & Logs")
        tabs = QTabWidget()
        self.body.addWidget(tabs, 1)

        w = QWidget()
        lay = QVBoxLayout(w)
        self.filter = QComboBox()
        self.filter.addItems(["All", "verified", "failed", "review", "preserved", "unchanged", "restored"])
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search track")
        self.n = label("", "muted")
        lay.addLayout(row(self.filter, self.search, self.n))
        self.log = Table(reports.MARKER_HEAD[:14], self._cell,
                         lambda r, c: STATUS_COLORS.get(r[8]) if c == 8 else None)
        v = table_view(self.log, [145, 130, 160, 110, 80, 80, 80, 160, 85, 80, 95, 260, 200, 80])
        v.doubleClicked.connect(lambda i: core.open_editor.emit(self.log.rows[i.row()][17]))
        lay.addWidget(v)
        tabs.addTab(w, "Marker changes")

        w = QWidget()
        lay = QVBoxLayout(w)
        self.sessions = QComboBox()
        self.sessions.currentIndexChanged.connect(lambda _i: self._load_backups())
        self.restore_sel = button("Restore selected", lambda: self._restore(False))
        self.restore_all = button("Restore all of this session", lambda: self._restore(True))
        lay.addWidget(label("The markers each track had before AutoMarker changed it. Restoring writes them back and "
                            "verifies them.", "muted", True))
        lay.addLayout(row(self.sessions, None, self.restore_sel, self.restore_all))
        self.backups = Table(["Saved", "Track", "Before", core.service.info.now, "Reason"],
                             tip=lambda r, c: r[c])
        self.backup_view = table_view(self.backups, [145, 300, 330, 330, 100])
        self.backup_view.selectionModel().selectionChanged.connect(lambda *_: self._buttons())
        lay.addWidget(self.backup_view)
        tabs.addTab(w, "Backups && restore")

        w = QWidget()
        lay = QVBoxLayout(w)
        self.events = Table(["Time", "Level", "File", "Message"],
                            color=lambda r, c: STATUS_COLORS.get(r[1]) if c == 1 else None)
        lay.addWidget(table_view(self.events, [145, 70, 300, 600]))
        tabs.addTab(w, "Program log")
        self.tabs = tabs
        tabs.currentChanged.connect(lambda _i: self.shown())
        self.delay = QTimer(self)
        self.delay.setSingleShot(True)
        self.delay.timeout.connect(self._load_log)
        self.search.textChanged.connect(lambda _t: self.delay.start(250))
        self.filter.currentIndexChanged.connect(lambda _i: self._load_log())
        core.engine_event.connect(lambda k, _i: self.shown() if k == "finished" and self.isVisible() else None)

    @staticmethod
    def _cell(r, c):
        v = r[c]
        if c == 10:
            return f"{v:.0%}" if v is not None else ""
        return os.path.basename(v) if c == 3 else v

    def shown(self) -> None:
        i = self.tabs.currentIndex()
        if i == 0:
            self._load_log()
        elif i == 1:
            keep = self.sessions.currentText()
            self.sessions.blockSignals(True)
            self.sessions.clear()
            for s in self.core.view.all("SELECT s.id, s.mode, s.started, count(b.id) n FROM sessions s JOIN backups b "
                                        "ON b.session_id = s.id GROUP BY s.id ORDER BY s.id DESC"):
                self.sessions.addItem(f"{s['started']}  {MODES[s['mode']]}  ({s['n']:,} tracks)", s["id"])
            self.sessions.addItem("Manual changes and restores", None)
            pos = self.sessions.findText(keep)       # -1 the first time: newest run
            self.sessions.setCurrentIndex(max(0, pos))
            self.sessions.blockSignals(False)
            self._load_backups()
        else:
            self.events.set([(r["at"], r["level"], r["key"], r["message"]) for r in self.core.view.all(
                "SELECT * FROM events ORDER BY id DESC LIMIT 5000")])

    def _load_log(self) -> None:
        f, text = self.filter.currentText(), self.search.text().strip().lower()
        cond, args = "1", []
        if f != "All":
            cond, args = "m.status = ?", [f]
        if text:
            cond += " AND (instr(lower(t.title), ?) OR instr(lower(t.artist), ?) OR instr(m.key, ?))"
            args += [text] * 3
        out = []
        for r in self.core.view.all("SELECT m.*, t.artist, t.title, t.path FROM marker_log m LEFT JOIN tracks t ON "
                                    f"t.key = m.key WHERE {cond} ORDER BY m.id DESC LIMIT 5000", args):
            n, m = r["length_ms"] or 0, r["marker"]
            pos = [fmt(decode(m, r[c], n)) if r[c] is not None else "not found"
                   for c in ("previous", "intended", "verified")]
            out.append([r["at"], r["artist"], r["title"], r["path"] or r["key"], MARKERS[m].label, *pos, r["status"],
                        r["attempts"], r["confidence"], r["reason"], r["error"], r["source"], 0, 0, 0, r["key"]])
        self.log.set(out)
        self.n.setText(f"{len(out):,} entries" + (" (latest)" if len(out) == 5000 else ""))

    def _load_backups(self) -> None:
        sid = self.sessions.currentData()
        out = []

        def describe(raw: dict, n: int) -> str:
            return ", ".join(f"{SHORT[k]} {fmt(decode(k, v, n))}" for k, v in raw.items()
                             if k in MARKERS and decode(k, v, n) is not None) or "no markers"
        for b in self.core.view.all(
                "SELECT b.*, t.title, t.artist FROM backups b LEFT JOIN tracks t ON t.key = b.key WHERE "
                + ("b.session_id = ?" if sid is not None else "b.session_id IS ?") + " ORDER BY b.id DESC", (sid,)):
            old = next(iter(json.loads(b["data"]).values()), {})
            cur = self.core.rows.get(b["key"])
            out.append([b["at"], f"{b['artist'] or ''} – {b['title'] or ''}".strip(" –") or b["path"],
                        describe(old, b["length_ms"]), describe(cur.markers_raw, cur.length_ms or b["length_ms"])
                        if cur else "not there", b["reason"], b["id"]])
        self.backups.set(out)
        self._buttons()

    def _buttons(self) -> None:
        ok = self.core.service.writable and not self.core.processor.running
        self.restore_sel.setEnabled(ok and self.backup_view.selectionModel().hasSelection())
        self.restore_all.setEnabled(ok and bool(self.backups.rows) and self.sessions.currentData() is not None)

    def _restore(self, everything: bool) -> None:
        if everything and self.sessions.currentData() is None:
            return      # a mix of different moments, only single entries make sense
        rows = self.backups.rows if everything else selected_rows(self.backup_view)
        if not confirm(self, "Restore markers", f"Put back the earlier markers of {len(rows):,} track(s)? "
                       "The present markers are backed up first.", "Restore"):
            return
        ids = [r[5] for r in rows]
        self.restore_all.setEnabled(False)
        self.restore_sel.setEnabled(False)

        def done(result):
            ok, problems = result
            self.core.message.emit(f"{ok} track(s) restored and verified" +
                                   (f", {len(problems)} problem(s): {problems[0]}" if problems else ""), bool(problems))
            self.core.refresh(folders=False)
            QTimer.singleShot(800, self.shown)
        self.core.run(lambda: restore(self.core.service, self.core.db, ids), done)


# ------------------------------------------------------------------------------------------
class Reports(Page):
    def __init__(self, core):
        super().__init__(core, "Reports")
        self.sessions = QComboBox()
        self.sessions.currentIndexChanged.connect(lambda _i: self._load())
        self.excel = button("Export Excel", lambda: self._export("xlsx"), "primary")
        self.csv = button("Export CSV", lambda: self._export("csv"))
        self.body.addLayout(row(self.sessions, None, self.csv, self.excel))
        split = QSplitter()
        self.summary = Table(["Item", "Value"])
        split.addWidget(table_view(self.summary, [215, 130], False))
        self.tracks = Table(reports.TRACK_HEAD, self._cell, lambda r, c: STATUS_COLORS.get(r[3]) if c == 3 else None)
        v = table_view(self.tracks, [130, 170, 110, 160, 80, 95, 125, 115, 110, 300, 145])
        split.addWidget(v)
        split.setSizes([390, 800])
        split.setChildrenCollapsible(False)
        self.body.addWidget(split, 1)
        core.engine_event.connect(lambda k, _i: self.shown() if k == "finished" and self.isVisible() else None)

    @staticmethod
    def _cell(r, c):
        if c == 5:
            return f"{r[5]:.0%}" if r[5] is not None else ""
        return os.path.basename(r[2]) if c == 2 else r[c]

    def shown(self) -> None:
        self.sessions.blockSignals(True)
        self.sessions.clear()
        for s in self.core.view.all("SELECT * FROM sessions ORDER BY id DESC"):
            self.sessions.addItem(f"{s['started']}  {MODES[s['mode']]}  ({s['state']})", s["id"])
        self.sessions.blockSignals(False)
        self._load()

    def _load(self) -> None:
        sid = self.sessions.currentData()
        for b in (self.excel, self.csv):
            b.setEnabled(sid is not None)
        if sid is None:
            self.summary.set([("No runs yet", "Start one from Bulk Auto-Marker")])
            self.tracks.set([])
            return
        self.summary.set(reports.summary(self.core.view, sid))
        self.tracks.set(reports.track_rows(self.core.view, sid))

    def _export(self, kind: str) -> None:
        sid = self.sessions.currentData()
        path, _ = QFileDialog.getSaveFileName(self, "Save report", reports.default_name(sid) + "." + kind,
                                              "Excel workbook (*.xlsx)" if kind == "xlsx" else "CSV files (*.csv)")
        if not path:
            return
        p = Path(path)
        fn = reports.export_xlsx if kind == "xlsx" else reports.export_csv
        self.core.run(lambda: fn(self.core.view, sid, p),
                      lambda r: self.core.message.emit(
                          f"Report saved: {r}" if kind == "xlsx" else
                          f"Saved {len(r)} files next to {r[0]} (summary, tracks, markers)", False),
                      lambda m: self.core.message.emit(f"The report could not be saved: {m}", True))


# ------------------------------------------------------------------------------------------
class Connection(Page):
    def __init__(self, core):
        super().__init__(core, "Playout Software")
        info = core.service.info
        self.pick = tool_list(info.id)
        self.pick.setAccessibleName("Playout software")
        self.pick.activated.connect(self._picked)
        about = label(info.how + (f" {info.after}" if info.after else ""), "", True)
        new = label(f"AutoMarker follows what is publicly known about how {info.name} stores markers, but has not been tested with the program "
                    "itself. Back up first and begin with a few songs. If something is wrong, use “Copy details for a bug "
                    "report”.", "", True)
        new.setStyleSheet(f"color: {WARN}")
        self.body.addWidget(panel(row(label("I use"), self.pick, None), about, *([] if info.tested else [new])))

        self.inputs: dict[str, QLineEdit] = {}
        if info.fields:
            form = QFormLayout()
            form.setHorizontalSpacing(24)
            form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft)
            for f in info.fields:
                e = QLineEdit()
                e.setPlaceholderText(f.hint or (f"{f.default} if empty" if f.default else ""))
                e.setAccessibleName(f.label)
                e.returnPressed.connect(self._save)
                self.inputs[f.key] = e
                if f.kind == "password":
                    e.setEchoMode(QLineEdit.EchoMode.Password)
                if f.kind == "file":
                    form.addRow(label(f.label), row(e, button("Choose...", lambda _=False, e=e: self._file(e))))
                else:
                    e.setMaximumWidth(420)
                    form.addRow(label(f.label), e)
            self.body.addWidget(panel(form, row(button("Save and connect", self._save, "primary"), None)))

        self.state = label("", "value")
        self.detail = label("", "", True)
        self.check = button("Check again", self._check)
        actions = [self.check]
        if info.id == "radioboss":
            actions.append(button("Choose RadioBOSS folder...", self._browse))
        if info.uses_folders or info.id == "myriad":
            actions.append(button("Add music folder...", self._folder))
        self.export_b = button("Export...", self._export, "primary")
        if info.exports:
            actions.append(self.export_b)
        copy = button("Copy details for a bug report", self._copy,
                      tip="Without passwords. Contains a few file names, so read it before you post it")
        self.body.addWidget(panel(self.state, self.detail, row(*actions, None, copy)))
        self.diag = Table(["Check", "Result", "Details"],
                          color=lambda r, c: {"OK": OK, "Problem": BAD}.get(r[1], MUTED) if c == 1 else None)
        self.body.addWidget(table_view(self.diag, [250, 80, 700], False), 1)
        if info.id == "radioboss":
            self.password = QLineEdit()
            self.password.setEchoMode(QLineEdit.EchoMode.Password)
            self.password.setPlaceholderText("Password from RadioBOSS: Settings > API")
            self.body.addWidget(panel(
                label("Every marker is always read back from RadioBOSS's database. With the API, the running RadioBOSS is "
                      "asked as well. The password is encrypted for your Windows account.", "muted", True),
                row(self.password, button("Save and test", self._save_password)),
                title="Optional second check through the RadioBOSS API"))
        core.connection_changed.connect(self.shown)

    def shown(self) -> None:
        s, settings = self.core.service, self.core.settings
        free = not self.core.processor.running
        self.pick.setCurrentIndex(self.pick.findData(s.info.id))
        self.pick.setEnabled(free)
        self.state.setText(s.state.value)
        self.state.setStyleSheet(f"color: {STATE_COLORS[s.state]}")
        self.detail.setText(s.message)
        self.diag.set([(d.name, {True: "OK", False: "Problem", None: "Info"}[d.ok], d.detail) for d in s.diagnostics])
        self.check.setEnabled(free)
        self.export_b.setEnabled(free and s.writable)
        for f in s.info.fields:
            e = self.inputs[f.key]
            if e.hasFocus() or e.isModified():
                continue
            if f.kind == "password":
                if settings.tool_option(s.info.id, f.key + "_enc"):
                    e.setPlaceholderText("Saved. Type a new one to replace it")
            else:
                e.setText(settings.tool_option(s.info.id, f.key))
        if s.info.id == "radioboss" and settings.api_password_enc:
            self.password.setPlaceholderText("A password is saved. Type a new one to replace it")

    def _picked(self, _i: int) -> None:
        tool = self.pick.currentData()
        if tool != self.core.service.info.id:
            self.core.tool_change.emit(tool)

    def _save(self) -> None:
        if self.core.processor.running:
            self.core.message.emit("Stop the run before you change the connection", True)
            return
        info, settings = self.core.service.info, self.core.settings
        for f in info.fields:
            e = self.inputs[f.key]
            if f.kind != "password":
                settings.set_tool_option(info.id, f.key, e.text().strip().strip('"'))
            elif e.text():
                settings.set_tool_secret(info.id, f.key, e.text())
                e.clear()
            e.setModified(False)
        self.core.save_settings()
        self._check()

    def _file(self, e: QLineEdit) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Choose a file", e.text())
        if path:
            e.setText(os.path.normpath(path))
            self._save()

    def _folder(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "Choose a music folder")
        if d and os.path.normpath(d) not in self.core.settings.folders:
            self.core.settings.folders.append(os.path.normpath(d))
            self.core.save_settings()
            self.core.connect_tool(lambda: self.core.refresh(True))

    def _export(self) -> None:
        service = self.core.service
        assert isinstance(service, ExportService)
        path, _ = QFileDialog.getSaveFileName(self, "Export markers", os.path.join(
            os.path.expanduser("~"), "Documents", service.info.export_name), service.info.export_filter)
        if path:
            self.core.run(lambda: service.export(path), lambda n: QMessageBox.information(
                self, "Export finished", f"The markers of {n:,} track(s) were written to\n{path}\nand checked there."
                + (f"\n\n{service.info.after}" if service.info.after else "")))

    def _copy(self) -> None:
        self.core.run(lambda: report(self.core.service, self.core.view), lambda text: (
            QGuiApplication.clipboard().setText(text), self.core.message.emit(
                "Copied. It contains a few file names but no passwords; read it before you post it", False)))

    def _check(self) -> None:
        self.check.setEnabled(False)
        self.core.connect_tool()

    def _browse(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "Folder that contains radioboss.exe")
        if d:
            self.core.settings.radioboss_dir = os.path.normpath(d)
            self.core.save_settings()
            self._check()

    def _save_password(self) -> None:
        self.core.settings.api_password = self.password.text()
        self.password.clear()
        self.core.save_settings()
        self._check()


# ------------------------------------------------------------------------------------------
class SettingsPage(Page):
    """Changes are saved as soon as they are made."""
    def __init__(self, core):
        super().__init__(core, "Settings", "Changes are saved immediately.")
        info = core.service.info
        area = QScrollArea()
        area.setWidgetResizable(True)
        inner = QWidget()
        col = QVBoxLayout(inner)
        col.setContentsMargins(0, 0, 8, 0)
        col.setSpacing(12)
        area.setWidget(inner)
        self.body.addWidget(area, 1)
        self.loaders = []

        def section(title, *rows):
            form = QFormLayout()
            form.setHorizontalSpacing(24)
            form.setVerticalSpacing(8)
            form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft)
            for r in rows:
                if isinstance(r, tuple):
                    form.addRow(label(r[0]), r[1])
                else:
                    form.addRow(r)
            col.addWidget(panel(form, title=title))

        self.folders = QListWidget()
        self.folders.setMaximumHeight(96)
        self.folders.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.loaders.append(lambda: (self.folders.clear(), self.folders.addItems(core.settings.folders)))
        self.words = QPlainTextEdit()
        self.words.setMaximumHeight(110)
        self.loaders.append(lambda: self._quiet(self.words, lambda: self.words.setPlainText(
            "\n".join(core.settings.exclude_words))))
        self.words.textChanged.connect(lambda: self._set("exclude_words", [
            w.strip() for w in self.words.toPlainText().splitlines() if w.strip()]))
        section("Music library",
                *([] if info.uses_folders else [
                    self._check("include_known_tracks", f"Use the tracks {info.name} already knows")]),
                ("Extra music folders", self.folders),
                row(button("Add folder...", self._add), button("Remove selected", self._remove), None),
                ("Leave out folders containing\n(one word per line)", self.words),
                ("Leave out tracks shorter than", self._spin("min_duration_s", 0, 600, " s")),
                ("Leave out tracks longer than", self._spin("max_duration_s", 60, 36000, " s")))
        section("Automatic markers",
                self._check("preserve_manual", keep_text(core)),
                self._check("replace_automatic", "Update markers that AutoMarker set earlier"),
                ("High confidence starts at", self._spin("high_confidence", 0.3, 1.0, "", True)),
                ("Medium confidence starts at", self._spin("medium_confidence", 0.1, 1.0, "", True)),
                self._check("apply_medium", "Also write medium-confidence markers (otherwise they wait for review)"),
                ("Ignore changes smaller than", self._spin("min_change_ms", 0, 5000, " ms")))
        section("Mixing style",
                ("Longest overlap between songs", self._spin("max_overlap_s", 1.0, 20.0, " s", True)),
                self._check("trim_long_outros", "Shorten long instrumental outros of dance tracks"))
        section("Reliability",
                ("Allowed difference when verifying", self._spin("tolerance_ms", 0, 50, " ms")),
                ("Retries after a failed write", self._spin("write_retries", 0, 10, "")),
                ("Wait before retrying", self._spin("retry_delay_s", 0.1, 30.0, " s", True)),
                ("Retries after a failed analysis", self._spin("analysis_retries", 0, 5, "")),
                ("Give up on one analysis after", self._spin("analysis_timeout_s", 60, 3600, " s")),
                self._check("final_audit", "Read everything back once more at the end of a run"),
                *([self._check("use_api_check", "Also check through the RadioBOSS API when it is available")]
                  if info.id == "radioboss" else []))
        section("Performance",
                ("Tracks analysed at the same time", self._spin("workers", 1, 8, "")),
                self._check("use_gpu", "Use the graphics card for vocal detection"),
                self._check("resume_on_start", "Continue an unfinished run when the program starts"))
        folder = label(str(data_dir()), "muted")
        folder.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        section("Program data", ("Folder", folder), row(button("Open folder", lambda: QDesktopServices.openUrl(
            QUrl.fromLocalFile(str(data_dir())))), None))
        col.addStretch(1)

    @staticmethod
    def _quiet(w, fn) -> None:
        w.blockSignals(True)
        fn()
        w.blockSignals(False)

    def _set(self, name: str, value) -> None:
        setattr(self.core.settings, name, value)
        if name == "medium_confidence" and value > self.core.settings.high_confidence:
            self.core.settings.high_confidence = value
            self.shown()
        elif name == "high_confidence" and value < self.core.settings.medium_confidence:
            self.core.settings.medium_confidence = value
            self.shown()
        self.core.save_settings()

    def _check(self, name: str, text: str) -> QCheckBox:
        c = QCheckBox(text)
        self.loaders.append(lambda: self._quiet(c, lambda: c.setChecked(getattr(self.core.settings, name))))
        c.toggled.connect(lambda on: self._set(name, on))
        return c

    def _spin(self, name: str, lo, hi, suffix: str, real: bool = False):
        w = QDoubleSpinBox() if real else QSpinBox()
        w.setRange(lo, hi)
        if real:
            w.setSingleStep(0.05 if hi <= 1 else 0.5)
            w.setDecimals(2 if hi <= 1 else 1)
        w.setSuffix(suffix)
        w.setMaximumWidth(130)
        w.setKeyboardTracking(False)
        w.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        w.wheelEvent = lambda e: e.ignore()     # scrolling the page must not change values
        self.loaders.append(lambda: self._quiet(w, lambda: w.setValue(getattr(self.core.settings, name))))
        w.valueChanged.connect(lambda v: self._set(name, v))
        return w

    def shown(self) -> None:
        for fn in self.loaders:
            fn()

    def _add(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "Choose a music folder")
        d = os.path.normpath(d) if d else ""
        if d and d not in self.core.settings.folders:
            self._set("folders", [*self.core.settings.folders, d])
            self.shown()
            self.core.refresh(True)

    def _remove(self) -> None:
        gone = {i.text() for i in self.folders.selectedItems()}
        if gone:
            self._set("folders", [f for f in self.core.settings.folders if f not in gone])
            self.shown()
            self.core.refresh(True)

