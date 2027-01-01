"""Waveform editor and transition preview."""
from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass, field
from typing import Optional

import numpy as np
from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (QCheckBox, QComboBox, QCompleter, QGridLayout, QLineEdit, QScrollArea, QScrollBar,
                               QSlider, QWidget)

from .. import recommend as rec
from .. import transition
from ..analysis import decode as dec
from ..analysis.model import TrackAnalysis
from ..db import Status
from ..markers import MARKERS, encode, fmt, validate
from ..playback import Player
from .widgets import MUTED, OK, WARN, Page, TimeSpin, button, label, panel, row
from .waveform import WaveformView


@dataclass
class Loaded:
    key: str
    path: str
    title: str
    length: int
    row: object = None                      # TrackRow as read from the playout tool
    analysis: Optional[TrackAnalysis] = None
    recs: dict = field(default_factory=dict)
    peaks: bytes = b""
    audio: Optional[np.ndarray] = None
    short: bool = False

    @property
    def saved(self) -> dict:
        return self.row.positions() if self.row else {k: None for k in MARKERS}

    @property
    def suggested(self) -> dict:
        return {k: r.position for k, r in self.recs.items()}


def load_track(core, key: str) -> Loaded:
    """Everything except the audio itself.  Runs on a background thread."""
    t = core.view.track(key)
    if t is None:
        raise RuntimeError("This track is no longer in the library")
    r = core.service.require_store().read_track(t["path"])
    a = core.view.one("SELECT * FROM analysis WHERE key = ?", (key,))
    an = TrackAnalysis.from_json(a["data"]) if a else None
    length = (r.length_ms if r else 0) or (an.length_ms if an else 0) or t["length_ms"]
    out = Loaded(key, t["path"], f"{t['artist']} – {t['title']}".strip(" –") or t["path"], length, r, an,
                 peaks=a["peaks"] if a else b"", short=bool(t["excluded"]) or 0 < length < 60000)
    if an and an.length_ms == length:
        recs = rec.recommend(an, t["genre"], core.settings.max_overlap_s, core.settings.trim_long_outros)
        out.recs = {k: v for k, v in recs.items() if k in core.service.info.markers}
    return out


def verified_markers(core, key: str, r) -> set:
    """Markers whose last write was verified and that still hold that value."""
    if r is None:
        return set()
    out = set()
    for m in core.view.all("SELECT marker, verified, status FROM marker_log WHERE id IN (SELECT max(id) FROM "
                           "marker_log WHERE key = ? AND status IN ('verified','failed','restored') GROUP BY marker)",
                           (key,)):
        if m["status"] != "failed" and r.markers_raw.get(m["marker"]) == m["verified"]:
            out.add(m["marker"])
    return out


class PlayerMixin:
    def _init_player(self) -> None:
        self.player = Player()
        self.clock = QTimer(self)
        self.clock.timeout.connect(self._tick)

    def _start(self, a: float, b: Optional[float] = None) -> None:
        try:
            self.player.play(a, b)
        except Exception as e:
            self.core.message.emit(f"No sound output: {e}", True)
            return
        self.clock.start(30)

    def hideEvent(self, e) -> None:     # leaving the page stops the sound
        self.stop()
        super().hideEvent(e)

    def stop(self) -> None:
        self.player.stop()
        self.clock.stop()
        self._tick()


class Editor(PlayerMixin, Page):
    def __init__(self, core):
        super().__init__(core, "Waveform Editor")
        self._init_player()
        self.t: Optional[Loaded] = None
        self.edited: dict = {}
        self._request = 0
        self.cursor = 0.0
        self.info = label("Open a track from the Music Library (double-click).", "muted", True)
        self.body.addWidget(self.info)
        info = core.service.info
        self.wave = WaveformView()
        self.wave.allowed = info.markers
        self.body.addWidget(self.wave, 3)
        self.bar = QScrollBar(Qt.Orientation.Horizontal)
        self.body.addWidget(self.bar)
        self.bar.valueChanged.connect(self._scrolled)
        self.wave.view_changed.connect(self._view)
        self.wave.seek.connect(self._seek)
        self.wave.marker_moved.connect(lambda k, v: self._set(k, v, False))
        self.wave.marker_dropped.connect(lambda k, v: self._set(k, v))
        self.wave.marker_removed.connect(lambda k: self._set(k, None))

        self.play_b = button("Play", self._toggle, "primary", "Space")
        self.time = label("0:00.00")
        self.time.setMinimumWidth(64)
        self.vol = QSlider(Qt.Orientation.Horizontal)
        self.vol.setRange(0, 100)
        self.vol.setValue(80)
        self.vol.setMaximumWidth(110)
        self.vol.setAccessibleName("Volume")
        self.vol.valueChanged.connect(lambda v: setattr(self.player, "volume", v / 100))
        self.snap = QCheckBox("Snap to beat")
        self.snap.toggled.connect(lambda on: setattr(self.wave, "snap", on))
        self.body.addLayout(row(
            self.play_b, button("Stop", self.stop), self.time, label("Volume", "muted"), self.vol, self.snap, None,
            button("Intro", lambda: self._jump(0), tip="Show the first 30 seconds"),
            button("Ending", lambda: self._jump(1), tip="Show the last 30 seconds"),
            button("Zoom in", lambda: self.wave.zoom(0.6, self.cursor)),
            button("Zoom out", lambda: self.wave.zoom(1 / 0.6, self.cursor)), button("Whole track", self.wave.fit)))

        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(5)
        for c, text in enumerate(("Marker", "Position", info.now, "Suggested", "", "")):
            grid.addWidget(label(text, "muted"), 0, c)
        self.ui = {}
        for i, (k, m) in enumerate(((k, MARKERS[k]) for k in MARKERS if k in info.markers), 1):
            name = label(m.label)
            name.setStyleSheet(f"color: {m.color}; font-weight: 600")
            name.setToolTip(m.description)
            spin = TimeSpin()
            spin.setAccessibleName(m.label)
            spin.valueChanged.connect(lambda _v, k=k, s=spin: self._set(k, s.position()))
            saved, sug = label(), label("", "", True)
            listen = button("Listen", lambda k=k: self._listen(k), tip="Plays the section around this marker")
            use = button("Use suggestion", lambda k=k: self._set(k, self.t.suggested.get(k)))
            for c, w in enumerate((name, spin, saved, sug, use, listen)):
                grid.addWidget(w, i, c)
            self.ui[k] = (spin, saved, sug, use, listen)
        grid.setColumnStretch(3, 1)
        box = QWidget()
        box.setLayout(grid)
        area = QScrollArea()
        area.setWidgetResizable(True)
        area.setWidget(box)
        area.setMinimumHeight(170)
        self.fade_in, self.fade_out = TimeSpin(), TimeSpin()
        for spin, k in ((self.fade_in, "fadein"), (self.fade_out, "fadeout")):
            spin.setSpecialValueText("none")
            spin.valueChanged.connect(lambda _v, k=k, s=spin: self._fade(k, s.position()))
        self.problems = label("", "", True)
        self.problems.setStyleSheet(f"color: {WARN}")
        self.save_text = "Save for export" if info.exports else f"Save to {info.name} and verify"
        self.save_b = button(self.save_text, self._save, "primary")
        self.all_b = button("Use all suggestions", self._use_all)
        self.undo_b = button("Undo changes", self._undo)
        self.analyse_b = button("Analyse", self._analyse)
        self.tool_b = button("Open in Track Tool", self._track_tool, tip="RadioBOSS's own marker editor")
        self.tool_b.setVisible(info.id == "radioboss")
        fades = [row(label(text), None, spin) for text, spin, k in (
            ("Fade in", self.fade_in, "fadein"), ("Fade out", self.fade_out, "fadeout")) if k in info.markers]
        side = panel(*([label("Fade lengths", "h2"), *fades] if fades else []), self.problems, None, self.analyse_b, self.all_b,
                     self.undo_b, self.tool_b, self.save_b)
        side.setFixedWidth(270)
        low = row(area, side)
        self.body.addLayout(low, 4)
        core.open_editor.connect(self.load)
        core.track_changed.connect(self._external)
        core.engine_event.connect(lambda k, _i: self._state() if k in ("state", "finished") else None)
        core.connection_changed.connect(self._state)
        core.settings_changed.connect(self._state)
        self._state()

    # -- loading -----------------------------------------------------------------
    @property
    def dirty(self) -> bool:
        return self.t is not None and self.edited != self.t.saved

    def load(self, key: str, keep_edits: bool = False) -> None:
        if self.dirty and not keep_edits and self.t.key != key:
            from .pages import confirm
            if not confirm(self, "Unsaved markers", f"The changes to “{self.t.title}” have not been "
                           "saved.", "Discard changes"):
                return
        self._request += 1
        req = self._request
        same = self.t is not None and self.t.key == key
        if not same:
            self.stop()
            self.t = None
            self.wave.clear("Loading ...")
            self._state()

        def loaded(t: Loaded):
            if req != self._request:
                return
            if same:
                t.audio = self.t.audio
            edits = self.edited if same and keep_edits else dict(t.saved)
            self.t, self.edited = t, edits
            self.title.setText(t.title)
            self.cursor = 0.0 if not same else self.cursor
            if t.audio is None and t.peaks:
                self.wave.set_overview(t.peaks, t.length)
            for spin, *_ in self.ui.values():
                spin.blockSignals(True)
                spin.setMaximum(t.length)
                spin.blockSignals(False)
            for s in (self.fade_in, self.fade_out):
                s.blockSignals(True)
                s.setMaximum(t.length)
                s.blockSignals(False)
            self._show()
            if t.audio is None:
                self.core.run(lambda: dec.decode(t.path)[0], lambda a: audio(a),
                              lambda m: self._failed(m, req))

        def audio(a):
            if req == self._request and self.t:
                self.t.audio = a
                self.player.load(a)
                if not self.t.length:
                    self.t.length = int(len(a) * 1000 / dec.SR)
                    for spin, *_ in self.ui.values():
                        spin.setMaximum(self.t.length)
                self.wave.set_audio(a, self.t.length)
                self._show()
        self.core.run(lambda: load_track(self.core, key), loaded, lambda m: self._failed(m, req))

    def _failed(self, message: str, req: int) -> None:
        if req == self._request:
            self.core.message.emit(message, True)
            if self.wave.lo is None:
                self.wave.clear(message)

    def _external(self, key: str) -> None:
        if self.t and self.t.key == key:
            self.load(key, keep_edits=self.dirty)

    # -- showing -------------------------------------------------------------------
    def _show(self) -> None:
        t = self.t
        good = verified_markers(self.core, t.key, t.row)
        w = self.wave
        w.saved, w.suggested, w.verified, w.edited = t.saved, t.suggested, good, self.edited
        a = t.analysis
        if a:
            w.vocals, w.beats, w.phrases = a.vocals, a.beats, a.phrases
            bits = [f"{a.bpm:.0f} BPM" if a.bpm else "", f"{a.lufs:.1f} LUFS", "instrumental" if a.instrumental else
                    "vocals " + ("(separated)" if a.vocal_method == "separation" else "(estimated)"),
                    {"fade": "fades out", "ring": "rings out", "cold": "cold ending"}[a.ending]]
            self.info.setText(f"{fmt(t.length)}, " + ", ".join(b for b in bits if b) +
                              ". Green bar below the waveform: vocals. Wheel zooms, Shift+wheel scrolls, right-click "
                              "sets a marker." + (f" Note: {a.warnings[0]}" if a.warnings else ""))
        else:
            self.info.setText(f"{fmt(t.length)}, not analysed yet. Wheel zooms, Shift+wheel scrolls, right-click "
                              "sets a marker.")
        for k, (spin, saved, sug, use, listen) in self.ui.items():
            pos, have = self.edited.get(k), t.saved.get(k)
            spin.set_position(pos)
            shown = have is not None and k in good
            saved.setText(fmt(have) + ((" ✓ prepared" if self.core.service.info.exports else " ✓ verified") if shown else ""))
            saved.setStyleSheet(f"color: {OK if shown else MUTED}")
            r = t.recs.get(k)
            sug.setText("" if r is None else f"{fmt(r.position)}  {r.confidence:.0%}  {r.reason}"
                        if r.needed else f"not needed: {r.reason}")
            use.setEnabled(r is not None and r.position != pos)
            use.setVisible(r is not None)
            listen.setEnabled(pos is not None and t.audio is not None)
        start = self.edited.get("start") or 0
        end = self.edited.get("end") if self.edited.get("end") is not None else t.length
        fi, fo = self.edited.get("fadein"), self.edited.get("fadeout")
        self.fade_in.set_position(None if fi is None else max(0, fi - start))
        self.fade_out.set_position(None if fo is None else max(0, end - fo))
        self._state()
        w.update()

    def _state(self) -> None:
        t, ok = self.t, self.core.service.writable
        bad = validate(self.edited, t.length, hook_limit_ms=self.core.service.info.hook_limit_ms) \
            if t and t.length else []
        self.problems.setText("\n".join(bad))
        self.save_b.setEnabled(bool(t and ok and self.dirty and not bad))
        self.undo_b.setEnabled(self.dirty)
        self.all_b.setEnabled(bool(t and t.recs and any(self.edited.get(k) != v for k, v in t.suggested.items())))
        self.analyse_b.setEnabled(bool(t and ok and not self.core.processor.running))
        self.analyse_b.setText("Analyse again" if t and t.analysis else "Analyse")
        self.tool_b.setEnabled(bool(t and self.core.service.editor_command(t.path)))
        self.play_b.setEnabled(bool(t and t.audio is not None))
        for spin, *_ in self.ui.values():
            spin.setEnabled(t is not None)
        self.fade_in.setEnabled(t is not None)
        self.fade_out.setEnabled(t is not None)

    # -- editing -----------------------------------------------------------------------
    def _set(self, key: str, ms: Optional[int], final: bool = True) -> None:
        if self.t is None:
            return
        self.edited[key] = None if ms is None else int(min(max(0, ms), self.t.length))
        if key == "mixstart" and self.edited.get("start") is None and ms is not None:
            self.edited["start"] = 0        # RadioBOSS ignores Mix Start without Start
        if final:
            self._show()
        else:
            self.ui[key][0].set_position(self.edited[key])
            self.wave.edited = self.edited
            self.wave.update()

    def _fade(self, key: str, length: Optional[int]) -> None:
        start = self.edited.get("start") or 0
        end = self.edited.get("end") if self.edited.get("end") is not None else self.t.length
        self._set(key, None if not length else start + length if key == "fadein" else end - length)

    def _use_all(self) -> None:
        self.edited.update(self.t.suggested)
        self._show()

    def _undo(self) -> None:
        self.edited = dict(self.t.saved)
        self._show()

    def _save(self) -> None:
        t = self.t
        changes = {k: encode(k, self.edited.get(k), t.length) for k in MARKERS if self.edited.get(k) != t.saved.get(k)}
        self.save_b.setEnabled(False)
        self.save_b.setText("Writing and verifying ...")

        def work():
            return self.core.processor.write(None, t.key, t.path, t.row, t.length, changes, None, "manual")

        def done(result):
            self.save_b.setText(self.save_text)
            status, error = result
            good = status == Status.COMPLETED
            self.core.message.emit(f"{len(changes)} marker(s): {self.core.service.info.saved.lower() if self.core.service.info.exports else 'saved and verified'}" if good else
                                   f"{status}: {error}", not good)
            # keep the user's values on screen if something was not saved
            if self.t is t and not good:
                self.load(t.key, keep_edits=True)
            elif self.t is t:
                self.edited = dict(t.saved)
            self.core.reload_track(t.key)

        def failed(msg):
            self.save_b.setText(self.save_text)
            self.core.message.emit(f"Nothing was confirmed as saved: {msg}", True)
            self._state()
        self.core.run(work, done, failed)

    def _analyse(self) -> None:
        """Measures only; nothing is written until Save is pressed."""
        t = self.t
        self.analyse_b.setEnabled(False)
        self.analyse_b.setText("Analysing ...")
        settings, db = self.core.settings, self.core.db

        def work():
            from ..analysis import engine
            st = os.stat(t.path)
            a, peaks = engine.analyse(t.path, t.row.length_ms if t.row else 0, settings.use_gpu)
            db.save_analysis(t.key, st.st_size, st.st_mtime, a.engine, a.length_ms, a.to_json(), peaks)
            genre = db.track(t.key)["genre"]
            db.save_recommendation(t.key, a.length_ms, rec.to_json(rec.recommend(
                a, genre, settings.max_overlap_s, settings.trim_long_outros)))

        def done(_):
            if self.t and self.t.key == t.key:
                self.load(t.key, keep_edits=True)

        def failed(msg):
            self.core.message.emit(f"Analysis failed: {msg}", True)
            self._state()
        self.core.run(work, done, failed)

    def _track_tool(self) -> None:
        command = self.core.service.editor_command(self.t.path)
        try:
            subprocess.Popen(command, cwd=os.path.dirname(command[0]))
        except OSError as e:
            self.core.message.emit(f"Track Tool could not be started: {e}", True)

    # -- listening ------------------------------------------------------------------------
    def _toggle(self) -> None:
        if self.player.playing:
            self.cursor = self.player.position_ms
            self.stop()
        elif self.t and self.t.audio is not None:
            self._start(self.cursor)
        self._tick()

    def _seek(self, ms: float) -> None:
        self.cursor = ms
        if self.player.playing:
            self._start(ms)
        self._tick()

    def _listen(self, key: str) -> None:
        pos = self.edited.get(key)
        if pos is not None:
            before = 0 if key in ("start", "hookin") else 4000
            self._start(max(0, pos - before), pos if key in ("end", "hookout") else pos + 4000)

    def _jump(self, which: int) -> None:
        if self.t:
            span = min(30000, self.t.length)
            self.wave.set_view(*((0, span) if which == 0 else (self.t.length - span, self.t.length)))

    def _tick(self) -> None:
        if self.player.playing:
            self.cursor = self.player.position_ms
            w = self.wave
            if w.v1 - w.v0 < w.length and not w.v0 <= self.cursor <= w.v1 and w._drag is None:
                w.set_view(self.cursor, self.cursor + w.v1 - w.v0)
        else:
            self.clock.stop()
        self.play_b.setText("Pause" if self.player.playing else "Play")
        self.time.setText(fmt(int(self.cursor)))
        self.wave.play_ms = self.cursor if self.t else None
        self.wave.update()

    def _view(self, a: float, b: float) -> None:
        self.bar.blockSignals(True)
        self.bar.setRange(0, max(0, int(self.wave.length - (b - a))))
        self.bar.setPageStep(int(b - a))
        self.bar.setSingleStep(max(1, int((b - a) / 10)))
        self.bar.setValue(int(a))
        self.bar.blockSignals(False)

    def _scrolled(self, v: int) -> None:
        self.wave.set_view(v, v + self.wave.v1 - self.wave.v0)

    def keyPressEvent(self, e) -> None:
        if e.key() == Qt.Key.Key_Space:
            self._toggle()
        else:
            super().keyPressEvent(e)


# ------------------------------------------------------------------------------------------
class TransitionPage(PlayerMixin, Page):
    def __init__(self, core):
        super().__init__(core, "Transition Preview")
        self._init_player()
        self.tracks: list[Optional[Loaded]] = [None, None]
        self.marks: list[dict] = [{}, {}]
        self.plan: Optional[transition.Transition] = None
        self.origin = 0
        self.keys: dict[str, str] = {}
        self.pick, self.source, self.waves = [], [], []
        for i, text in enumerate(("Outgoing track", "Incoming track")):
            e = QLineEdit()
            e.setPlaceholderText("Type part of a title or artist")
            e.setAccessibleName(text)
            e.returnPressed.connect(lambda i=i: self._chosen(i))
            s = QComboBox()
            s.addItems(["Recommended", "As stored now", "Before AutoMarker", "No markers"])
            s.setAccessibleName(f"{text}: which markers")
            s.currentIndexChanged.connect(lambda _n, i=i: self._use_source(i))
            head = label(text, "h2")
            head.setMinimumWidth(120)
            self.body.addLayout(row(head, e, label("Markers", "muted"), s))
            w = WaveformView()
            w.allowed = core.service.info.markers
            w.clear("Choose a track above, or right-click one in the Music Library")
            w.marker_moved.connect(lambda k, v, i=i: self._moved(i, k, v))
            w.marker_dropped.connect(lambda k, v, i=i: self._moved(i, k, v))
            w.marker_removed.connect(lambda k, i=i: self._moved(i, k, None))
            w.view_changed.connect(lambda a, b, i=i: self._synced(i, a, b))
            w.seek.connect(lambda ms, i=i: self._seek(i, ms))
            self.pick.append(e)
            self.source.append(s)
            self.waves.append(w)
            self.body.addWidget(w, 1)
        self.kind = label("", "h2")
        self.notes = label("", "muted", True)
        self.play_b = button("Play transition", self._toggle, "primary")
        self.swap_b = button("Swap tracks", self._swap)
        self.save_b = button("Save changes and verify", self._save)
        self.body.addWidget(panel(self.kind, self.notes, row(self.play_b, self.swap_b, None, self.save_b)))
        self._syncing = False
        self._slot = 0
        core.open_transition.connect(self._from_library)
        core.library_changed.connect(self._titles)
        core.engine_event.connect(lambda k, _i: self._buttons() if k in ("state", "finished") else None)
        self._buttons()

    def shown(self) -> None:
        self._titles()

    def _titles(self) -> None:
        self.keys = {}
        for r in self.core.view.all("SELECT key, artist, title FROM tracks WHERE present = 1 ORDER BY artist, title"):
            name = f"{r['artist']} – {r['title']}".strip(" –") or r["key"]
            if name in self.keys:
                name += "  [" + r["key"].rsplit("\\", 2)[-2] + "]"
            self.keys[name] = r["key"]
        for i, e in enumerate(self.pick):
            c = QCompleter(list(self.keys), e)
            c.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
            c.setFilterMode(Qt.MatchFlag.MatchContains)
            c.activated.connect(lambda _t, i=i: self._chosen(i))
            e.setCompleter(c)

    def _from_library(self, key: str) -> None:
        self._load(self._slot, key)
        self._slot = 1 - self._slot

    def _chosen(self, i: int) -> None:
        key = self.keys.get(self.pick[i].text())
        if key:
            self._load(i, key)

    def _load(self, i: int, key: str) -> None:
        self.stop()
        self.waves[i].clear("Loading ...")

        def work():
            t = load_track(self.core, key)
            t.audio = dec.decode(t.path)[0]
            t.length = t.length or int(len(t.audio) * 1000 / dec.SR)
            return t

        def done(t: Loaded):
            self.tracks[i] = t
            self.pick[i].setText(t.title)
            w = self.waves[i]
            w.set_audio(t.audio, t.length)
            if t.analysis:
                w.vocals, w.beats, w.phrases = t.analysis.vocals, t.analysis.beats, t.analysis.phrases
            if not t.recs and self.source[i].currentIndex() == 0:
                self.source[i].blockSignals(True)
                self.source[i].setCurrentIndex(1)
                self.source[i].blockSignals(False)
            self._use_source(i)
        self.core.run(work, done, lambda m: (self.waves[i].clear(m), self.core.message.emit(m, True)))

    def _use_source(self, i: int) -> None:
        t = self.tracks[i]
        if t is None:
            return
        name = self.source[i].currentText()
        empty = {k: None for k in MARKERS}
        if name == "Recommended":
            marks = {**t.saved, **t.suggested}
            if not t.recs:
                self.core.message.emit("This track has not been analysed yet, so there are no recommendations", True)
        elif name == "As stored now":
            marks = dict(t.saved)
        elif name == "Before AutoMarker":
            import json
            from ..markers import decode_all
            b = self.core.view.one("SELECT data, length_ms FROM backups WHERE key = ? AND reason = 'automatic' "
                                   "ORDER BY id LIMIT 1", (t.key,))
            marks = decode_all(next(iter(json.loads(b["data"]).values()), {}), b["length_ms"]) if b else dict(t.saved)
        else:
            marks = empty
        self.marks[i] = marks
        self._replan(True)

    def _moved(self, i: int, key: str, ms: Optional[int]) -> None:
        self.marks[i][key] = ms
        self._replan(False)

    def _replan(self, recenter: bool) -> None:
        self.stop()
        for i, t in enumerate(self.tracks):
            if t:
                w = self.waves[i]
                w.edited, w.saved = self.marks[i], t.saved
                w.verified = verified_markers(self.core, t.key, t.row)
                w.update()
        a, b = self.tracks
        self.plan = None
        if a and b:
            self.plan = p = transition.plan(self.marks[0], a.length, self.marks[1], b.length, a.analysis, b.analysis,
                                            a.short, b.short, self.core.service.info.name,
                                            self.core.service.info.default_mix_ms)
            self.kind.setText(f"{p.kind}:  {p.overlap / 1000:.1f} s overlap. Mix at {fmt(p.out_mix)}, "
                              f"next track starts from {fmt(p.next_start)}")
            self.notes.setText(". ".join(p.notes) or "No conflicts found")
            shift = p.next_at - p.next_start        # incoming time + shift = outgoing time
            self.waves[0].shade = (p.next_at, p.out_end)
            self.waves[1].shade = (p.next_start, p.next_start + p.overlap)
            lo, hi = (p.out_mix - 9000, p.out_end + 9000) if recenter else (self.waves[0].v0, self.waves[0].v1)
            self._syncing = True
            self.waves[0].set_view(lo, hi, False)
            self.waves[1].set_view(lo - shift, hi - shift, False)
            self._syncing = False
        self._buttons()

    def _synced(self, i: int, a: float, b: float) -> None:
        """Both waveforms always show the same moment above each other."""
        if self._syncing or self.plan is None:
            return
        shift = self.plan.next_at - self.plan.next_start
        self._syncing = True
        self.waves[1 - i].set_view(*((a - shift, b - shift) if i == 0 else (a + shift, b + shift)), False)
        self._syncing = False

    def _buttons(self) -> None:
        ready = self.plan is not None
        self.play_b.setEnabled(ready)
        self.swap_b.setEnabled(any(self.tracks))
        self.save_b.setEnabled(self.core.service.writable and any(
            t and self.marks[i] != t.saved and not self._problems(i)
            for i, t in enumerate(self.tracks)))

    def _problems(self, i: int) -> list[str]:
        return validate(self.marks[i], self.tracks[i].length, hook_limit_ms=self.core.service.info.hook_limit_ms)

    def _render(self) -> None:
        a, b = self.tracks
        mix, self.origin = transition.render(self.plan, a.audio, self.marks[0], b.audio, self.marks[1])
        self.player.load(mix)

    def _toggle(self) -> None:
        if self.player.playing:
            self.stop()
        else:
            self._render()
            self._start(0)
            self.play_b.setText("Stop")

    def _seek(self, i: int, ms: float) -> None:
        if self.plan is None:
            return
        if i == 1:
            ms += self.plan.next_at - self.plan.next_start
        self._render()
        if ms >= self.origin:
            self._start(ms - self.origin)
            self.play_b.setText("Stop")

    def _tick(self) -> None:
        if not self.player.playing:
            self.clock.stop()
            self.play_b.setText("Play transition")
        for i, w in enumerate(self.waves):
            on = self.player.playing and self.plan is not None
            at = self.origin + self.player.position_ms
            w.play_ms = (at if i == 0 else at - self.plan.next_at + self.plan.next_start) if on else None
            w.update()

    def _swap(self) -> None:
        self.stop()
        self.tracks.reverse()
        self.marks.reverse()
        for i, t in enumerate(self.tracks):
            w = self.waves[i]
            self.pick[i].setText(t.title if t else "")
            if t:
                w.set_audio(t.audio, t.length)
                w.vocals = t.analysis.vocals if t.analysis else []
                w.beats = t.analysis.beats if t.analysis else []
                w.phrases = t.analysis.phrases if t.analysis else []
            else:
                w.clear("Choose a track above")
        self._replan(True)

    def _save(self) -> None:
        jobs = []
        for i, t in enumerate(self.tracks):
            if t and self.marks[i] != t.saved and not self._problems(i):
                jobs.append((t, {k: encode(k, self.marks[i].get(k), t.length) for k in MARKERS
                                 if self.marks[i].get(k) != t.saved.get(k)}))
        self.save_b.setEnabled(False)

        def work():
            return [(t, *self.core.processor.write(None, t.key, t.path, t.row, t.length, ch, None, "manual"),
                     self.core.service.require_store().read_track(t.path)) for t, ch in jobs]

        def done(results):
            bad = [f"{t.title}: {error}" for t, status, error, _ in results if status != Status.COMPLETED]
            for t, _s, _e, fresh in results:
                t.row = fresh
                self.core.reload_track(t.key)
            self.core.message.emit("; ".join(bad) if bad else
                                   f"Markers of {len(results)} track(s) saved and verified", bool(bad))
            self._replan(False)
        self.core.run(work, done, lambda m: (self.core.message.emit(m, True), self._buttons()))

