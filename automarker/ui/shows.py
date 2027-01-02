"""Syndicated shows and the RadioBOSS scheduler."""
from __future__ import annotations

import copy
import os
from datetime import date
from pathlib import Path
from typing import Callable, Optional

from PySide6.QtCore import Qt, QTime, QTimer, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QDialog, QFileDialog, QFormLayout, QLineEdit, QSpinBox,
                               QSplitter, QTimeEdit, QVBoxLayout, QWidget)

from ..analysis.decode import decode
from ..playback import Player
from ..playout.radioboss.schedule import DAYS, GROUP, OWN_GROUP, Event, day_mask
from ..shows import cuefile
from ..shows.audd import AuddError, Budget, cost
from ..shows.episodes import Episode, Show, analyse, audd_budget, audd_for, file_name, songs, source_folder, summary, target_folder, \
    write_cues
from ..shows.keeper import backups
from ..shows.match import AUDD, ESTIMATED, FOUND, LEFT_OUT, UNSURE, WRITTEN, Library
from .pages import confirm
from .widgets import (ACCENT, BAD, MUTED, OK, WARN, Page, Table, button, label, panel, parse_time, row, selected_rows,
                      table_view)

BY_HAND = "by hand"
COLORS = {FOUND: OK, AUDD: OK, WRITTEN: OK, BY_HAND: ACCENT, ESTIMATED: WARN, UNSURE: WARN, LEFT_OUT: BAD}
AUDIO_FILTER = "Audio (*.mp3 *.wav *.flac *.m4a *.aac *.ogg *.opus *.wma *.mp2 *.aif *.aiff)"


def clock(s: Optional[float]) -> str:
    if s is None:
        return ""
    s = round(s)
    return f"{s // 3600}:{s // 60 % 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


class Days(QWidget):
    def __init__(self, days: str = "0000000"):
        super().__init__()
        self.boxes = [QCheckBox(d) for d in DAYS]
        for b, on in zip(self.boxes, days.ljust(7, "0")):
            b.setChecked(on == "1")
        lay = row(*self.boxes, None)
        lay.setContentsMargins(0, 0, 0, 0)
        self.setLayout(lay)

    def value(self) -> str:
        return "".join(str(int(b.isChecked())) for b in self.boxes)


def time_edit(text: str) -> QTimeEdit:
    w = QTimeEdit(QTime.fromString(text, "HH:mm:ss"))
    w.setDisplayFormat("HH:mm:ss")
    w.setMaximumWidth(120)
    return w


class Form(QDialog):
    """A dialog with rows; `check` returns what is wrong, or nothing."""
    def __init__(self, parent, title: str, rows: list, check: Callable[[], str] = lambda: "", action: str = "Save"):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setObjectName("page")
        self.check = check
        form = QFormLayout()
        form.setHorizontalSpacing(24)
        form.setVerticalSpacing(10)
        for r in rows:
            form.addRow(label(r[0]), r[1]) if isinstance(r, tuple) else form.addRow(r)
        self.problem = label("", "", True)
        self.problem.setStyleSheet(f"color: {BAD}")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 20, 24, 20)
        lay.setSpacing(14)
        lay.addLayout(form)
        lay.addWidget(self.problem)
        lay.addLayout(row(None, button("Cancel", self.reject), button(action, self._ok, "primary")))
        self.setMinimumWidth(620)

    def _ok(self) -> None:
        text = self.check()
        self.problem.setText(text)
        if not text:
            self.accept()


class TrackEditor(QWidget):
    """The songs of a show with their times."""
    def __init__(self, core, player: Player, save: Callable[[], None]):
        super().__init__()
        self.core, self.player, self.save = core, player, save
        self.parts: list[dict] = []
        self.model = Table(["Part", "Time", "Song", "How it was found", "Note"],
                           lambda r, c: (r[0], clock(r[2]["start"]), r[2]["title"], r[2]["status"], r[2]["note"])[c],
                           lambda r, c: COLORS.get(r[2]["status"]) if c == 3 else None)
        self.view = table_view(self.model, [50, 80, 400, 125, 300], False)
        self.view.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.view.doubleClicked.connect(lambda _i: self.edit())
        self.view.selectionModel().selectionChanged.connect(lambda *_: self._buttons())
        self.listen = button("Listen", self.play, tip="Plays the 20 seconds from this time")
        self.change = button("Change...", self.edit)
        self.add_b = button("Add song...", self.add)
        self.remove_b = button("Remove", self.remove)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self.view, 1)
        lay.addLayout(row(self.listen, self.change, self.add_b, self.remove_b, None))
        self.set([])

    def set(self, parts: list[dict]) -> None:
        self.parts = parts
        self.model.set([(i + 1, p, t) for i, p in enumerate(parts) for t in p["tracks"]])
        self._buttons()

    def _selected(self):
        return next(iter(selected_rows(self.view)), None)

    def _buttons(self) -> None:
        r = self._selected()
        self.change.setEnabled(r is not None)
        self.remove_b.setEnabled(r is not None)
        self.listen.setEnabled(r is not None and r[2]["start"] is not None)
        self.add_b.setEnabled(bool(self.parts))

    def play(self) -> None:
        r = self._selected()
        if r is None or r[2]["start"] is None:
            return
        if self.player.playing:
            self.player.stop()
            return

        def done(result):
            try:
                self.player.load(result[0])
                self.player.play()
            except Exception as e:
                self.core.message.emit(f"The sound cannot be played: {e}", True)
        self.core.run(lambda: decode(r[1]["file"], start_s=max(0.0, r[2]["start"]), duration_s=20), done)

    def _dialog(self, title: str, part: int, t: dict) -> Optional[tuple[dict, dict]]:
        name, at, which = QLineEdit(t["title"]), QLineEdit(clock(t["start"])), QSpinBox()
        at.setPlaceholderText("m:ss or h:mm:ss. Empty: not in the cue file")
        which.setRange(1, len(self.parts))
        which.setValue(part)

        def check() -> str:
            if not name.text().strip():
                return "Enter artist and title"
            if at.text().strip():
                ms = parse_time(at.text(), None)
                if ms is None:
                    return "The time is not understood"
                if ms / 1000 >= self.parts[which.value() - 1]["seconds"]:
                    return f"Part {which.value()} is only {clock(self.parts[which.value() - 1]['seconds'])} long"
            return ""
        rows = [("Artist - Title", name), ("Starts at", at)] + ([("In part", which)] if len(self.parts) > 1 else [])
        if Form(self, title, rows, check).exec() != QDialog.DialogCode.Accepted:
            return None
        text = at.text().strip()
        start = None if not text else t["start"] if text == clock(t["start"]) else parse_time(text, 0) / 1000
        new = {"title": name.text().strip(), "start": start, "note": "", "status":
               LEFT_OUT if start is None else t["status"] if start == t["start"] else BY_HAND}
        return self.parts[which.value() - 1], new

    def _store(self, old_part: Optional[dict], old: Optional[dict], result) -> None:
        part, new = result
        pos = None
        if old is not None:
            pos = next(i for i, t in enumerate(old_part["tracks"]) if t is old)
            del old_part["tracks"][pos]
        if new["start"] is None:
            part["tracks"].insert(pos if part is old_part and pos is not None else len(part["tracks"]), new)
        else:
            i = next((i for i, t in enumerate(part["tracks"])
                      if t["start"] is not None and t["start"] > new["start"]), len(part["tracks"]))
            part["tracks"].insert(i, new)
        self.set(self.parts)
        self.save()

    def edit(self) -> None:
        r = self._selected()
        if r:
            result = self._dialog("Change song", r[0], r[2])
            if result:
                self._store(r[1], r[2], result)

    def add(self) -> None:
        r = self._selected()
        result = self._dialog("Add song", r[0] if r else 1, {"title": "", "start": None, "status": BY_HAND})
        if result:
            self._store(None, None, result)

    def remove(self) -> None:
        r = self._selected()
        if r:
            r[1]["tracks"][:] = [t for t in r[1]["tracks"] if t is not r[2]]
            self.set(self.parts)
            self.save()


class CueDialog(QDialog):
    """A cue file for any recording, beside that recording."""
    def __init__(self, parent, core, player: Player, parts: list[dict]):
        super().__init__(parent)
        self.setWindowTitle("Create a cue file")
        self.setObjectName("page")
        self.core, self.parts, self.player = core, parts, player
        self.editor = TrackEditor(core, player, lambda: None)
        self.editor.set(parts)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(22, 18, 22, 18)
        n = sum(len(p["tracks"]) for p in parts)
        lay.addWidget(label(f"{n} songs were read from the text file. Check the yellow and red ones, then save. The cue file "
                            "goes beside the recording; the recording itself is not changed.", "", True))
        lay.addWidget(self.editor, 1)
        lay.addLayout(row(None, button("Cancel", self.reject), button("Save cue file", self._save, "primary")))
        self.resize(1000, 600)

    def _save(self) -> None:
        there = [p for p in (Path(x["file"]).with_suffix(".cue") for x in self.parts) if p.exists()]
        if there and not confirm(self, "Replace cue file", f"“{there[0].name}” already exists. Replace it?", "Replace"):
            return
        try:
            for p in self.parts:
                write_cues(Path(p["file"]).stem, [p])
        except cuefile.CueError as e:
            self.core.message.emit(str(e), True)
            self.editor.view.setFocus()
            return
        self.core.message.emit("Cue file saved and checked: " + ", ".join(
            Path(p["file"]).with_suffix(".cue").name for p in self.parts), False)
        self.accept()

    def done(self, result: int) -> None:
        self.player.stop()
        super().done(result)


class ShowsPage(Page):
    def __init__(self, core):
        super().__init__(core, "Syndicated Shows", "New episodes are found, matched with their track list and handed to "
                                                   "RadioBOSS with a cue file, so listeners see the right titles.")
        self.keeper = core.keeper
        self.player = Player()
        self.busy: dict[str, str] = {}
        s = core.settings
        self.source, self.target = label("", "muted"), label("", "muted")
        self.watch = QCheckBox("Prepare new episodes automatically while AutoMarker is open")
        self.watch.setChecked(s.shows_watch)
        self.watch.toggled.connect(lambda on: self._setting("shows_watch", on))
        form = QFormLayout()
        form.setHorizontalSpacing(24)
        form.addRow(label("New episodes arrive in"), row(self.source, button("Choose...", self._choose_source), None))
        form.addRow(label("Episodes for RadioBOSS are kept in"), row(self.target, button(
            "Choose...", self._choose_target), None))
        form.addRow(self.watch)
        self.audd = QCheckBox("Ask AudD about songs that are not in the library (sends that part of the show to AudD, paid)")
        self.audd.setChecked(s.shows_audd)
        self.audd.clicked.connect(self._audd)
        self.audd_used = label("", "muted")
        form.addRow(row(self.audd, button("AudD key and limit...", self.audd_key), self.audd_used, None))
        self.body.addWidget(panel(form))

        self.add_b = button("Add show...", self.add, "primary")
        self.edit_b = button("Change...", self.edit)
        self.files_b = button("Choose files...", self.use_files, tip="Use certain files as the new episode of this show")
        self.again_b = button("Prepare again", self.again, tip="Goes through the newest episode once more, for example "
                                                               "after adding songs to the library")
        self.delete_b = button("Delete", self.delete)
        self.look_b = button("Look for new episodes", lambda: core.look_after_shows(True))
        self.cue_b = button("Cue file for a recording...", self.cue,
                            tip="Makes a cue file from any recording and its track list, without adding a show")
        self.body.addLayout(row(self.add_b, self.edit_b, self.files_b, self.again_b, self.delete_b, None, self.look_b, self.cue_b))
        self.model = Table(["Show", "On air", "Scheduled", "Episode", "Prepared", "Songs", "State"],
                           self._cell, self._color)
        self.view = table_view(self.model, [150, 170, 100, 190, 125, 185, 150], False)
        self.view.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.view.doubleClicked.connect(lambda _i: self.edit())
        self.view.selectionModel().selectionChanged.connect(lambda *_: self._selected())
        self.songs = TrackEditor(core, self.player, self._save_songs)
        self.songs_title = label("", "h2")
        self.folder_b = button("Open folder", self._open_folder)
        low = QWidget()
        lay = QVBoxLayout(low)
        lay.setContentsMargins(0, 6, 0, 0)
        lay.addLayout(row(self.songs_title, None, self.folder_b))
        lay.addWidget(self.songs, 1)
        split = QSplitter()
        split.setOrientation(Qt.Orientation.Vertical)
        split.addWidget(self.view)
        split.addWidget(low)
        split.setSizes([210, 380])
        split.setChildrenCollapsible(False)
        self.body.addWidget(split, 1)
        core.shows_changed.connect(self.shown)
        core.show_progress.connect(self._progress)

    # -- showing -------------------------------------------------------------
    def _cell(self, s: Show, c: int):
        if c == 1:
            days = " ".join(d for d, on in zip(DAYS, s.days) if on == "1")
            return f"{'Every day' if s.days == '1111111' else days} {s.time[:5]}, {s.minutes} min" if days else ""
        if c == 2:
            return "Yes" if s.scheduled and s.playlist else "After the first episode" if s.scheduled else "No"
        if c == 6:
            return self.busy.get(s.id) or self.keeper.problems.get(s.id) or s.warning or ("Ready" if s.prepared else "No episode yet")
        return (s.name, "", "", s.label, s.prepared, summary(s))[c]

    def _color(self, s: Show, c: int):
        if c == 6:
            return ACCENT if s.id in self.busy else BAD if s.id in self.keeper.problems else WARN if s.warning else OK if s.prepared else MUTED
        return None

    def shown(self) -> None:
        keep = self.current
        self.source.setText(source_folder(self.core.settings))
        self.target.setText(str(target_folder(self.core.settings)))
        self._usage()
        self.model.set(list(self.keeper.book.shows))
        ids = [s.id for s in self.model.rows]
        if ids:
            self.view.selectRow(ids.index(keep.id) if keep and keep.id in ids else 0)
        self._selected()

    @property
    def current(self) -> Optional[Show]:
        return next(iter(selected_rows(self.view)), None)

    def _selected(self) -> None:
        s = self.current
        self.songs.set(s.parts if s else [])
        self.songs_title.setText(f"{s.name}: {s.label}" if s and s.prepared else "Songs of the selected show")
        idle = s is not None and s.id not in self.busy
        for b in (self.edit_b, self.files_b, self.again_b, self.delete_b):
            b.setEnabled(idle)
        self.songs.setEnabled(idle)
        self.folder_b.setEnabled(bool(s and s.parts))

    def _progress(self, show_id: str, text: str) -> None:
        if text:
            self.busy[show_id] = text
        else:
            self.busy.pop(show_id, None)
        self._usage()
        self.model.layoutChanged.emit()
        self._selected() if not text or self.songs.isEnabled() else None

    # -- changing ------------------------------------------------------------
    def _setting(self, name: str, value) -> None:
        setattr(self.core.settings, name, value)
        self.core.save_settings()

    def _choose_source(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "Folder where new episodes arrive", source_folder(self.core.settings))
        if d:
            self._setting("shows_source", os.path.normpath(d))
            self.shown()

    def _choose_target(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "Folder for prepared episodes", str(target_folder(self.core.settings)))
        if d:
            self._setting("shows_folder", os.path.normpath(d))
            self.shown()

    def _usage(self) -> None:
        budget = audd_budget(self.core.settings)
        try:
            self.audd_used.setText(f"{budget.used():,} of {budget.limit:,} requests used in {Budget.DAYS} days")
        except AuddError as e:
            self.audd_used.setText(str(e))

    def _audd(self) -> None:
        on = self.audd.isChecked()
        if on and not self.core.settings.tool_secret("audd", "key") and not self.audd_key():
            on = False
        self.audd.setChecked(on)
        self._setting("shows_audd", on)

    def audd_key(self) -> bool:
        s = self.core.settings
        key = QLineEdit()
        key.setEchoMode(QLineEdit.EchoMode.Password)
        key.setMinimumWidth(380)
        saved = bool(s.tool_secret("audd", "key"))
        key.setPlaceholderText("A key is saved. Type a new one to replace it" if saved else "API token from dashboard.audd.io")
        about = label(f"AudD is a paid service of another company. AutoMarker uploads only the stretches of a show where songs "
                      f"are missing, without names or tags. One hour needs up to {cost(3600)} requests, and the same episode is "
                      "never paid for twice. Whatever would go over the limit is not sent. Only requests of this AutoMarker are "
                      "counted, not those of other computers. You need the right to send them the show. AudD does not say "
                      "how long it keeps uploads.", "", True)
        limit = QSpinBox()
        limit.setRange(0, 1_000_000)
        limit.setValue(s.shows_audd_limit)
        limit.setMaximumWidth(120)
        if Form(self, "AudD", [about, ("Your key", key), (f"Requests in {Budget.DAYS} days at most", limit)],
                lambda: "" if saved or key.text().strip() else "Enter the key").exec() \
                != QDialog.DialogCode.Accepted:
            return False
        if key.text().strip():
            s.set_tool_secret("audd", "key", key.text().strip())
        s.shows_audd_limit = limit.value()
        self.core.save_settings()
        self._usage()
        self.core.message.emit("The AudD key is saved, encrypted for your Windows account, and so is the limit", False)
        return True

    def _dialog(self, show: Show) -> bool:
        name, words = QLineEdit(show.name), QLineEdit(show.words)
        words.setPlaceholderText("Empty: the name of the show")
        days, at = Days(show.days), time_edit(show.time)
        length = QSpinBox()
        length.setRange(1, 1440)
        length.setSuffix(" min")
        length.setMaximumWidth(120)
        length.setValue(show.minutes)
        cut = QCheckBox("Start exactly on time, even in the middle of a song")
        cut.setChecked(show.cut_in)
        planned = QCheckBox("Put the show into RadioBOSS's schedule")
        planned.setChecked(show.scheduled)

        def check() -> str:
            n = file_name(name.text()).lower()
            if not name.text().strip():
                return "Enter the name of the show"
            if any(file_name(s.name).lower() == n for s in self.keeper.book.shows if s.id != show.id):
                return "There is already a show with this name"
            if planned.isChecked() and "1" not in days.value():
                return "Choose at least one day"
            return ""
        if Form(self, "Syndicated show", [
                ("Name", name), ("Its file names contain", words), ("On air on", days), ("Starts at", at),
                ("Lasts", length), cut, planned], check).exec() != QDialog.DialogCode.Accepted:
            return False
        with self.keeper.book.lock:
            show.name, show.words, show.days = name.text().strip(), words.text().strip(), days.value()
            show.time, show.minutes = at.time().toString("HH:mm:ss"), length.value()
            show.cut_in, show.scheduled = cut.isChecked(), planned.isChecked()
        return True

    def _saved(self, schedule: bool) -> None:
        try:
            self.keeper.book.save()
        except OSError as e:
            self.core.message.emit(f"The shows could not be saved: {e}", True)
            return
        self.shown()
        if schedule:
            self.core.run(self.core.sync_shows, lambda n: self.core.message.emit(
                f"RadioBOSS's schedule: {n[0]} events added, {n[1]} changed, {n[2]} removed, all checked"
                if any(n) else "Saved", False))

    def add(self) -> None:
        show = Show("")
        if self._dialog(show):
            self.keeper.book.shows.append(show)
            self._saved(False)          # there is nothing to play until the first episode is ready
            self.view.selectRow(len(self.model.rows) - 1)
            self.core.look_after_shows(True)

    def edit(self) -> None:
        s = self.current
        if s is None or s.id in self.busy:
            return
        before = copy.deepcopy(s)
        if self._dialog(s) and s != before:
            self._saved(bool(s.playlist) and (s.scheduled or before.scheduled))

    def delete(self) -> None:
        s = self.current
        if s and confirm(self, "Delete show", f"Delete “{s.name}” here" +
                         (" and its events in RadioBOSS's schedule" if s.scheduled else "") +
                         "? The prepared audio files stay on the disk.", "Delete"):
            self.keeper.book.shows.remove(s)
            self._saved(s.scheduled and bool(s.playlist))

    def _save_songs(self) -> None:
        s = self.current
        if s is None:
            return
        try:
            write_cues(s.name, s.parts)
            self.keeper.book.save()
            self.core.message.emit("Saved in the cue file and checked", False)
        except (cuefile.CueError, OSError) as e:
            self.core.message.emit(str(e), True)
        self.model.layoutChanged.emit()

    def _open_folder(self) -> None:
        s = self.current
        if s and s.parts:
            QDesktopServices.openUrl(QUrl.fromLocalFile(os.path.dirname(s.parts[0]["file"])))

    # -- files ---------------------------------------------------------------
    def _pick(self) -> Optional[tuple[list[Path], dict[int, Path]]]:
        start = source_folder(self.core.settings)
        files, _ = QFileDialog.getOpenFileNames(self, "Recording (choose all parts together)", start, AUDIO_FILTER)
        if not files:
            return None
        text, _ = QFileDialog.getOpenFileName(self, "Text file with the track list", os.path.dirname(files[0]),
                                              "Track list (*.txt);;All files (*)")
        return sorted(map(Path, files)), {0: Path(text)} if text else {}

    def use_files(self) -> None:
        s = self.current
        chosen = self._pick() if s else None
        if not chosen:
            return
        files, texts = chosen
        self._fetch(s, lambda: Episode(files[0].stem, files, texts, max(f.stat().st_mtime for f in files)))

    def again(self) -> None:
        s = self.current
        if s:
            self._fetch(s, lambda: self.keeper.newest(s))

    def _fetch(self, s: Show, find: Callable[[], Optional[Episode]]) -> None:
        def work():
            ep = find()
            if ep is None:
                self.core.show_progress.emit(s.id, "")
                raise RuntimeError(f"There is no episode of {s.name} in the folder for new episodes")
            try:
                self.keeper.fetch(s, ep, self.core.db, lambda t: self.core.show_progress.emit(s.id, t))
                self.keeper.problems.pop(s.id, None)
            finally:
                self.core.show_progress.emit(s.id, "")
            if s.scheduled:
                self.core.sync_shows()
        self._progress(s.id, "Waiting")
        self.core.run(work, lambda _r: (self.shown(), self.core.message.emit(f"{s.name} is ready", False)),
                      lambda m: (self.shown(), self.core.message.emit(m, True)))

    def cue(self) -> None:
        chosen = self._pick()
        if not chosen or not chosen[1]:
            return
        self.cue_b.setEnabled(False)
        title = self.cue_b.text()

        def work():
            return analyse(*chosen, Library(songs(self.core.db)), lambda t: self.core.show_progress.emit("cue", t),
                           self.keeper.stop.is_set, audd_for(self.core.settings),
                           lambda t: self.core.message.emit(t, True))

        def progress(i: str, t: str) -> None:
            if i == "cue":
                self.cue_b.setText(t)

        def over() -> None:
            self.core.show_progress.disconnect(progress)
            self.cue_b.setText(title)
            self.cue_b.setEnabled(True)
            self.busy.pop("cue", None)

        def done(parts):
            over()
            if not any(p["tracks"] for p in parts):
                self.core.message.emit("No songs were recognised in the text file. Each needs a line like “Artist - Title”",
                                       True)
                return
            CueDialog(self, self.core, self.player, parts).exec()
        self.core.show_progress.connect(progress)
        self.core.run(work, done, lambda m: (over(), self.core.message.emit(m, True)))


class SchedulerPage(Page):
    def __init__(self, core, go):
        super().__init__(core, "RadioBOSS Scheduler", "Every change is sent to the running RadioBOSS, read back and checked. "
                                                      "The schedule from before is kept.")
        self.events: list[Event] = []
        self.loading = False
        self.off = panel(label("RadioBOSS's API is not connected. RadioBOSS must be running with a password under "
                               "Settings > API. Enter the same password on the page Playout Software.", "", True),
                         row(button("Go to Playout Software", lambda: go("connection"), "primary"), None))
        self.body.addWidget(self.off)
        self.pause = QCheckBox(f"While a show is on, pause all events in the group “{GROUP}”")
        self.pause.setChecked(core.settings.shows_pause)
        self.pause.clicked.connect(self._pause)
        self.pause_info = label("", "", True)
        self.on = QWidget()
        lay = QVBoxLayout(self.on)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(12)
        lay.addWidget(panel(self.pause, self.pause_info, title="Rotation and ads during shows"))
        self.state = label("", "muted")
        self.add_b = button("Add event...", self.add, "primary")
        self.edit_b = button("Change...", self.edit)
        self.toggle_b = button("Switch off", self.toggle)
        self.group_b = button("Pause during shows", self.group,
                              tip="Puts the event into the group that stops while a show is on")
        self.run_b = button("Run now", self.run)
        self.delete_b = button("Delete", self.delete)
        lay.addLayout(row(self.add_b, self.edit_b, self.toggle_b, self.group_b, self.run_b, self.delete_b, None,
                          button("Restore...", self.restore), button("Refresh", self.load)))
        self.model = Table(["On", "Time", "Name", "What it does", "Days", "Group"],
                           lambda e, c: ("On" if e.enabled else "Off", e.time_text, e.name, e.what, e.days_text,
                                         e.group)[c],
                           lambda e, c: (OK if e.enabled else MUTED) if c == 0 else None if e.enabled else MUTED)
        self.view = table_view(self.model, [45, 205, 170, 360, 130, 150], False)
        self.view.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.view.doubleClicked.connect(lambda _i: self.edit())
        self.view.selectionModel().selectionChanged.connect(lambda *_: self._buttons())
        lay.addWidget(self.view, 1)
        lay.addWidget(self.state)
        self.body.addWidget(self.on, 1)
        self.gap = QWidget()
        self.body.addWidget(self.gap, 1)
        self.timer = QTimer(self)
        self.timer.timeout.connect(lambda: self.load(True) if self.isVisible() else None)
        self.timer.start(15_000)
        core.connection_changed.connect(lambda: self.shown() if self.isVisible() else None)
        self.shown()

    def shown(self) -> None:
        there = self.core.scheduler is not None
        self.off.setVisible(not there)
        self.gap.setVisible(not there)
        self.on.setVisible(there)
        if there:
            self.load()

    @property
    def current(self) -> Optional[Event]:
        return next(iter(selected_rows(self.view)), None)

    def load(self, quiet: bool = False) -> None:
        scheduler = self.core.scheduler
        if scheduler is None or self.loading:
            return
        self.loading = True

        def done(result):
            self.loading = False
            events, running = result
            keep = self.current
            self.events = events
            self.model.set(events)
            ids = [e.id for e in events]
            if keep and keep.id in ids:
                self.view.selectRow(ids.index(keep.id))
            self.state.setText(f"{len(events)} events" + ("" if running else
                                                          ".  The scheduler is switched off in RadioBOSS, so nothing runs"))
            self.state.setStyleSheet("" if running else f"color: {BAD}")
            paused = [e for e in events if e.group == GROUP]
            self.pause_info.setText(
                "Paused: " + ", ".join(e.name or e.what for e in paused) if paused else
                "No event is in this group yet. Select the events for your music rotation and ads below and press “Pause "
                "during shows”.")
            self.pause_info.setStyleSheet(f"color: {MUTED if paused else WARN}")
            self._buttons()

        def failed(text):
            self.loading = False
            self.state.setText(text)
            self.state.setStyleSheet(f"color: {BAD}")
            if not quiet:
                self.core.message.emit(text, True)
        self.core.run(lambda: (scheduler.events(), scheduler.running()), done, failed)

    def _buttons(self) -> None:
        e = self.current
        for b in (self.edit_b, self.toggle_b, self.group_b, self.run_b, self.delete_b):
            b.setEnabled(e is not None)
        own = e is not None and e.group == OWN_GROUP
        self.toggle_b.setText("Switch off" if e is None or e.enabled else "Switch on")
        self.group_b.setText("Do not pause" if e is not None and e.group == GROUP else "Pause during shows")
        if own:         # made from the page Syndicated Shows, and would be changed back from there
            for b in (self.edit_b, self.group_b, self.delete_b):
                b.setEnabled(False)

    def _do(self, fn: Callable, text: str) -> None:
        self.on.setEnabled(False)

        def over(message: str, bad: bool) -> None:
            self.on.setEnabled(True)
            self.core.message.emit(message, bad)
            self.load()

        def work():
            result = fn(self.core.scheduler)
            self.core.db.event(f"RadioBOSS schedule: {text}", "info")
            return result
        self.core.run(work, lambda _r: over(text, False), lambda m: over(m, True))

    def _pause(self) -> None:
        on = self.pause.isChecked()
        self.core.settings.shows_pause = on
        self.core.save_settings()
        if any(s.scheduled and s.playlist for s in self.core.keeper.book.shows):
            self._do(lambda _s: self.core.sync_shows(), "The pause for shows was " + ("set up" if on else "removed"))

    def _dialog(self, e: Optional[Event]) -> Optional[dict[str, str]]:
        name, what = QLineEdit(e.name if e else ""), QLineEdit(e.what if e else "")
        what.setPlaceholderText("An audio file, a playlist or a command such as: generate ads")
        what.setCursorPosition(0)

        def choose() -> None:
            f, _ = QFileDialog.getOpenFileName(self, "Audio file or playlist", "", "All files (*)")
            if f:
                what.setText(os.path.normpath(f))
        rows = [("Name", name), ("File or command", row(what, button("Choose...", choose)))]
        at = days = None
        if e is None or e.simple:
            at = time_edit(e.get("Time")[11:19] if e else "12:00:00")
            rows.append(("Time", at))
        else:
            rows.append(("Time", label(f"{e.time_text}  (change it in RadioBOSS)", "muted")))
        if e is None or e.days:
            days = Days(e.days if e else "1111111")
            rows.append(("Days", days))
        else:
            rows.append(("Date", label(e.days_text + "  (change it in RadioBOSS)", "muted")))
        now = QCheckBox("Start exactly on time, even in the middle of a song")
        now.setChecked(e.get("Imm") == "True" if e else False)
        rows.append(now)

        def check() -> str:
            if not what.text().strip():
                return "Enter a file or a command"
            return "Choose at least one day" if days and "1" not in days.value() else ""
        if Form(self, "Event", rows, check).exec() != QDialog.DialogCode.Accepted:
            return None
        out = {"TaskName": name.text().strip(), "FileName": what.text().strip(), "Imm": str(now.isChecked())}
        if days:
            out["Days"] = day_mask(days.value())
        if at:
            out["Time"] = f"{(e.get('Time')[:10] if e else '') or date.today().isoformat()} {at.time().toString('HH:mm:ss')}"
        return out

    def add(self) -> None:
        new = self._dialog(None)
        if new:
            self._do(lambda s: s.add(**new), f"Event added: {new['TaskName'] or new['FileName']}")

    def edit(self) -> None:
        e = self.current
        if e is None or e.group == OWN_GROUP:
            return
        new = self._dialog(e)
        if new and any(e.get(k) != v for k, v in new.items()):
            self._do(lambda s: s.update(e, **new), f"Event changed: {new['TaskName'] or new['FileName']}")

    def toggle(self) -> None:
        e = self.current
        if e:
            self._do(lambda s: s.update(e, EnabledEvent=str(not e.enabled)),
                     f"Event switched {'off' if e.enabled else 'on'}: {e.name or e.what}")

    def group(self) -> None:
        e = self.current
        if e is None:
            return
        on = e.group != GROUP
        if on and e.group and not confirm(self, "Change group", f"This event is in the group “{e.group}” and would leave it.",
                                          "Continue"):
            return
        self._do(lambda s: s.update(e, GroupName=GROUP if on else ""),
                 f"{e.name or e.what} {'is paused' if on else 'keeps running'} during shows")

    def run(self) -> None:
        e = self.current
        if e and confirm(self, "Run now", f"RadioBOSS runs “{e.name or e.what}” immediately. If RadioBOSS is on the air, "
                                          "listeners may hear it.", "Run now"):
            self._do(lambda s: s.run(e), f"Event started: {e.name or e.what}")

    def delete(self) -> None:
        e = self.current
        if e and confirm(self, "Delete event", f"Delete “{e.name or e.what}” from RadioBOSS's schedule? It can be brought "
                                               "back with Restore.", "Delete"):
            self._do(lambda s: s.delete(e), f"Event deleted: {e.name or e.what}")

    def restore(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Earlier schedule", str(backups()), "Saved schedules (schedule-*.xml)")
        scheduler = self.core.scheduler
        if not path or scheduler is None:
            return

        def compared(result):
            missing, different = result
            if not missing and not different:
                self.core.message.emit("Nothing to bring back: all those events are as they were", False)
                return
            names = "\n".join(f"- {e.name or e.what}" for e in (missing + different)[:15])
            if confirm(self, "Restore schedule", f"Bring back {len(missing)} deleted and {len(different)} changed events? "
                       f"Newer events stay.\n\n{names}", "Restore"):
                self._do(lambda s: s.restore(Path(path)), "The earlier schedule was brought back")
        self.core.run(lambda: scheduler.compare(Path(path)), compared)

