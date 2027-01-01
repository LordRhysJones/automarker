"""Interactive waveform with markers."""
from __future__ import annotations

from typing import Optional

import numpy as np
from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QAction, QColor, QFont, QPainter, QPen, QPolygonF
from PySide6.QtWidgets import QMenu, QToolTip, QWidget

from ..analysis.decode import SR
from ..markers import MARKERS, fmt
from .widgets import BG, LINE, MUTED, PANEL

BASE = 256      # samples per entry of the overview used for drawing
TOP, BOTTOM = 62, 34


class WaveformView(QWidget):
    seek = Signal(float)
    marker_moved = Signal(str, int)         # while dragging
    marker_dropped = Signal(str, int)
    marker_removed = Signal(str)
    view_changed = Signal(float, float)

    def __init__(self, editable: bool = True):
        super().__init__()
        self.setMinimumHeight(210)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAccessibleName("Waveform")
        self.editable = editable
        self.length = 0
        self.v0, self.v1 = 0.0, 1.0
        self.mono: Optional[np.ndarray] = None
        self.lo = self.hi = None
        self.bin_ms = 1.0
        self.edited: dict = {}      # key -> position, what the user is working on
        self.allowed = tuple(MARKERS)       # markers the playout tool can store
        self.saved: dict = {}       # key -> position, what the playout tool holds
        self.suggested: dict = {}
        self.verified: set = set()
        self.vocals: list = []
        self.beats: list = []
        self.phrases: list = []
        self.play_ms: Optional[float] = None
        self.shade: Optional[tuple] = None
        self.snap = False
        self.note = "No track loaded"
        self._drag: Optional[str] = None
        self._pan: Optional[tuple] = None
        self._flags: list = []
        self._cache = None

    # -- data -----------------------------------------------------------------
    def clear(self, note: str = "No track loaded") -> None:
        self.length, self.mono, self.lo, self.hi, self.note = 0, None, None, None, note
        self.edited, self.saved, self.suggested, self.verified = {}, {}, {}, set()
        self.vocals, self.beats, self.phrases, self.play_ms, self.shade = [], [], [], None, None
        self._cache = None
        self.update()

    def set_overview(self, peaks: bytes, length_ms: int) -> None:
        """Stored coarse picture, shown until the audio has been decoded."""
        p = np.frombuffer(peaks, np.int8).reshape(-1, 2).astype(np.float32) / 127
        self.lo, self.hi, self.mono = p[:, 0], p[:, 1], None
        self.length, self.bin_ms = length_ms, length_ms / max(1, len(p))
        self._cache = None
        self.fit()

    def set_audio(self, audio: np.ndarray, length_ms: int) -> None:
        keep = self.length == length_ms and self.v1 - self.v0 > 1
        self.mono = audio.mean(axis=1)
        n = len(self.mono) // BASE
        block = self.mono[:n * BASE].reshape(n, BASE)
        self.lo, self.hi = block.min(axis=1), block.max(axis=1)
        self.bin_ms = BASE * 1000 / SR
        self.length = length_ms
        self._cache = None
        if keep:
            self.update()
        else:
            self.fit()

    # -- view -------------------------------------------------------------------
    def set_view(self, a: float, b: float, limit: bool = True) -> None:
        span = max(40.0, b - a)
        if limit:
            span = min(span, self.length or 1)
            a = min(max(0.0, a), max(0.0, self.length - span))
        self.v0, self.v1 = a, a + span
        self._cache = None
        self.view_changed.emit(self.v0, self.v1)
        self.update()

    def fit(self) -> None:
        self.set_view(0, self.length or 1)

    def zoom(self, factor: float, center: Optional[float] = None) -> None:
        c = center if center is not None else (self.v0 + self.v1) / 2
        self.set_view(c - (c - self.v0) * factor, c + (self.v1 - c) * factor)

    def focus_on(self, ms: float, span: float = 8000) -> None:
        self.set_view(ms - span / 2, ms + span / 2)

    def x(self, ms: float) -> float:
        return (ms - self.v0) / (self.v1 - self.v0) * self.width()

    def ms(self, x: float) -> float:
        return self.v0 + x / max(1, self.width()) * (self.v1 - self.v0)

    # -- painting -------------------------------------------------------------------
    def _columns(self, w: int):
        """Lowest and highest sample for every pixel column."""
        if self._cache and self._cache[0] == w:
            return self._cache[1]
        edges = np.linspace(self.v0, self.v1, w + 1)
        src_lo, src_hi, step = self.lo, self.hi, self.bin_ms
        if self.mono is not None and (self.v1 - self.v0) / w < self.bin_ms * 1.5:
            src_lo = src_hi = self.mono
            step = 1000 / SR
        idx = (edges / step).astype(np.int64)
        n = len(src_lo)
        valid = (idx[:-1] >= 0) & (idx[:-1] < n)
        i = np.clip(idx, 0, n - 1)
        a, b = int(i[0]), int(i[-1]) + 1
        rel = i[:-1] - a
        # decoded MP3s can exceed full scale a little
        lo = np.maximum(np.minimum.reduceat(src_lo[a:b], rel), -1) * valid
        hi = np.minimum(np.maximum.reduceat(src_hi[a:b], rel), 1) * valid
        self._cache = (w, (lo, hi))
        return lo, hi

    def paintEvent(self, _event) -> None:
        q = QPainter(self)
        w, h = self.width(), self.height()
        q.fillRect(0, 0, w, h, QColor(BG))
        area = QRectF(0, TOP, w, h - TOP - BOTTOM)
        q.fillRect(area, QColor(PANEL))
        self._flags = []
        if self.lo is None or not self.length:
            q.setPen(QColor(MUTED))
            q.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, self.note)
            return
        self._ruler(q, w, h)
        mid, half = area.center().y(), area.height() / 2 - 4

        if self.shade:
            x0, x1 = self.x(self.shade[0]), self.x(self.shade[1])
            q.fillRect(QRectF(x0, TOP, x1 - x0, area.height()), QColor(59, 156, 255, 38))
        span = self.v1 - self.v0
        if span < 20000:
            q.setPen(QPen(QColor(255, 255, 255, 22)))
            for t in self.beats:
                if self.v0 <= t <= self.v1:
                    q.drawLine(QPointF(self.x(t), TOP), QPointF(self.x(t), h - BOTTOM))
        if span < 90000:
            q.setPen(QPen(QColor(255, 255, 255, 50)))
            for t in self.phrases:
                if self.v0 <= t <= self.v1:
                    q.drawLine(QPointF(self.x(t), TOP), QPointF(self.x(t), h - BOTTOM))

        lo, hi = self._columns(w)
        q.setPen(QPen(QColor("#5f86ad"), 1))
        q.drawLines([p for x in range(w) for p in
                     (QPointF(x + .5, mid - hi[x] * half - .5), QPointF(x + .5, mid - lo[x] * half + .5))])

        start = self.edited.get("start") or 0
        end = self.edited.get("end") if self.edited.get("end") is not None else self.length
        dim = QColor(8, 11, 15, 185)
        if self.x(start) > 0:
            q.fillRect(QRectF(0, TOP, min(w, self.x(start)), area.height()), dim)
        if self.x(end) < w:
            q.fillRect(QRectF(max(0, self.x(end)), TOP, w, area.height()), dim)
        self._fades(q, start, end, area)

        # where the singer was heard
        q.setPen(Qt.PenStyle.NoPen)
        q.setBrush(QColor("#2ecc71"))
        for s, e in self.vocals:
            if e >= self.v0 and s <= self.v1:
                q.drawRect(QRectF(self.x(s), h - BOTTOM + 3, max(1.5, self.x(e) - self.x(s)), 5))

        for key, pos in self.suggested.items():
            if pos is not None and self.edited.get(key) != pos:
                self._marker(q, key, pos, "suggested")
        for key, pos in self.saved.items():
            if pos is not None and self.edited.get(key) != pos:
                self._marker(q, key, pos, "saved")
        for key, pos in self.edited.items():
            if pos is not None:
                same = self.saved.get(key) == pos
                self._marker(q, key, pos, ("verified" if key in self.verified else "written") if same else "edited")
        if self.play_ms is not None:
            q.setPen(QPen(QColor("#ffffff"), 1.5))
            q.drawLine(QPointF(self.x(self.play_ms), TOP - 4), QPointF(self.x(self.play_ms), h - BOTTOM))
        if self.hasFocus():
            q.setPen(QPen(QColor("#3b9cff"), 1))
            q.setBrush(Qt.BrushStyle.NoBrush)
            q.drawRect(0, 0, w - 1, h - 1)

    def _ruler(self, q: QPainter, w: int, h: int) -> None:
        span = self.v1 - self.v0
        step = next((s for s in (10, 50, 100, 250, 500, 1000, 2000, 5000, 10000, 15000, 30000, 60000, 120000,
                                 300000) if s / span * w >= 85), 600000)
        t = int(self.v0 // step * step)
        while t <= self.v1:
            if 0 <= t <= self.length:
                x = self.x(t)
                q.setPen(QColor(LINE))
                q.drawLine(QPointF(x, TOP), QPointF(x, h - BOTTOM))
                q.setPen(QColor(MUTED))
                text = f"{t // 60000}:{t % 60000 // 1000:02d}" + (f".{t % 1000:03d}" if step < 1000 else "")
                q.drawText(QPointF(x + 3, h - 8), text)
            t += step

    def _fades(self, q: QPainter, start: float, end: float, area: QRectF) -> None:
        q.setBrush(QColor(8, 11, 15, 140))
        fi, fo = self.edited.get("fadein"), self.edited.get("fadeout")
        if fi is not None and fi > start:
            q.setPen(QPen(QColor(MARKERS["fadein"].color), 1))
            a, b = self.x(start), self.x(fi)
            q.drawPolygon(QPolygonF([QPointF(a, area.top()), QPointF(b, area.top()), QPointF(a, area.bottom())]))
        if fo is not None and fo < end:
            q.setPen(QPen(QColor(MARKERS["fadeout"].color), 1))
            a, b = self.x(fo), self.x(end)
            curve = [QPointF(a + (b - a) * i / 20, area.top() + area.height() * (i / 20) ** 2) for i in range(21)]
            q.drawPolygon(QPolygonF([*curve, QPointF(b, area.top())]))

    def _marker(self, q: QPainter, key: str, pos: int, state: str) -> None:
        x = self.x(pos)
        if not -2 <= x <= self.width() + 2:
            return
        m = MARKERS[key]
        color = QColor(m.color)
        solid = state in ("written", "verified", "edited")
        pen = QPen(color, 2 if solid else 1.2)
        if state == "suggested":
            pen.setStyle(Qt.PenStyle.DashLine)
        elif state == "saved":
            pen.setStyle(Qt.PenStyle.DotLine)
        q.setPen(pen)
        q.drawLine(QPointF(x, TOP - 2), QPointF(x, self.height() - BOTTOM))
        f = QFont(self.font())
        f.setPixelSize(11)
        f.setBold(solid)
        q.setFont(f)
        text = m.label + {"verified": " ✓", "edited": " •", "suggested": " ?", "saved": " (saved)"}.get(state, "")
        tw = q.fontMetrics().horizontalAdvance(text) + 10
        left = x if x + tw < self.width() else x - tw
        # three rows of flags, so neighbouring markers stay readable
        for level in range(3):
            box = QRectF(left, 4 + level * 19, tw, 17)
            if not any(box.intersects(other) for other, *_ in self._flags):
                break
        q.setPen(QPen(color, 1))
        q.setBrush(color if solid else QColor(BG))
        q.drawRoundedRect(box, 3, 3)
        q.setPen(QColor("#0b0f14") if solid else color.lighter(130))
        q.drawText(box, Qt.AlignmentFlag.AlignCenter, text)
        self._flags.append((box, key, state, pos))
        q.setFont(self.font())

    # -- mouse and keyboard -----------------------------------------------------------
    def _hit(self, p: QPointF):
        for box, key, state, pos in reversed(self._flags):
            if box.contains(p):
                return key, state, pos
        if self.editable:
            near = [(abs(self.x(v) - p.x()), k, v) for k, v in self.edited.items() if v is not None]
            if near and min(near)[0] <= 4 and p.y() > TOP - 4:
                _, k, v = min(near)
                return k, "edited", v
        return None

    def mousePressEvent(self, e) -> None:
        if not self.length:
            return
        hit = self._hit(e.position())
        if e.button() == Qt.MouseButton.LeftButton:
            if hit and self.editable and hit[1] not in ("suggested", "saved"):
                self._drag = hit[0]
            elif hit and self.editable:     # clicking a suggestion or the saved value adopts it
                self.marker_dropped.emit(hit[0], hit[2])
            elif e.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                self._pan = (e.position().x(), self.v0, self.v1)
            else:
                self.seek.emit(min(max(0.0, self.ms(e.position().x())), self.length))
        elif e.button() == Qt.MouseButton.MiddleButton:
            self._pan = (e.position().x(), self.v0, self.v1)

    def mouseMoveEvent(self, e) -> None:
        if not self.length:
            return
        x = e.position().x()
        if self._drag:
            self.marker_moved.emit(self._drag, self._snapped(self.ms(x), e.modifiers()))
        elif self._pan:
            dx = (self._pan[0] - x) / max(1, self.width()) * (self._pan[2] - self._pan[1])
            self.set_view(self._pan[1] + dx, self._pan[2] + dx)
        else:
            hit = self._hit(e.position())
            self.setCursor(Qt.CursorShape.SizeHorCursor if hit else Qt.CursorShape.ArrowCursor)
            if hit:
                what = {"suggested": "suggested by the analysis, click to use it", "verified": "saved and read back",
                        "written": "stored", "saved": "still stored",
                        "edited": "not saved yet"}[hit[1]]
                QToolTip.showText(e.globalPosition().toPoint(), f"{MARKERS[hit[0]].label} {fmt(hit[2])} – {what}")

    def mouseReleaseEvent(self, e) -> None:
        if self._drag:
            key, self._drag = self._drag, None
            self.marker_dropped.emit(key, self._snapped(self.ms(e.position().x()), e.modifiers()))
        self._pan = None

    def _snapped(self, ms: float, mods) -> int:
        ms = min(max(0.0, ms), float(self.length))
        if self.snap and self.beats and not mods & Qt.KeyboardModifier.AltModifier:
            b = min(self.beats, key=lambda t: abs(t - ms))
            if abs(self.x(b) - self.x(ms)) < 12:
                return int(b)
        return int(ms)

    def wheelEvent(self, e) -> None:
        if not self.length:
            return
        d = e.angleDelta()
        if d.x() or e.modifiers() & Qt.KeyboardModifier.ShiftModifier:
            shift = -(d.x() or d.y()) / 120 * (self.v1 - self.v0) * 0.1
            self.set_view(self.v0 + shift, self.v1 + shift)
        else:
            self.zoom(0.8 ** (d.y() / 120), self.ms(e.position().x()))
        e.accept()

    def keyPressEvent(self, e) -> None:
        span = self.v1 - self.v0
        k = e.key()
        if k in (Qt.Key.Key_Plus, Qt.Key.Key_Equal):
            self.zoom(0.7, self.play_ms)
        elif k == Qt.Key.Key_Minus:
            self.zoom(1 / 0.7, self.play_ms)
        elif k == Qt.Key.Key_Left:
            self.set_view(self.v0 - span * .15, self.v1 - span * .15)
        elif k == Qt.Key.Key_Right:
            self.set_view(self.v0 + span * .15, self.v1 + span * .15)
        elif k == Qt.Key.Key_Home:
            self.fit()
        else:
            super().keyPressEvent(e)

    def contextMenuEvent(self, e) -> None:
        if not (self.editable and self.length):
            return
        ms = self._snapped(self.ms(e.pos().x()), Qt.KeyboardModifier.NoModifier)
        menu = QMenu(self)
        hit = self._hit(QPointF(e.pos()))
        if hit and self.edited.get(hit[0]) is not None:
            act = QAction(f"Remove {MARKERS[hit[0]].label}", menu)
            act.triggered.connect(lambda: self.marker_removed.emit(hit[0]))
            menu.addAction(act)
            menu.addSeparator()
        for key, m in MARKERS.items():
            if key not in self.allowed:
                continue
            act = QAction(f"Set {m.label} here ({fmt(ms)})", menu)
            act.triggered.connect(lambda _=False, k=key: self.marker_dropped.emit(k, ms))
            menu.addAction(act)
        menu.exec(e.globalPos())

