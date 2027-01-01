"""Theme and small building blocks shared by the pages."""
from __future__ import annotations

from typing import Callable, Optional

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QPointF, Qt
from PySide6.QtGui import QColor, QFont, QPainter, QPalette, QPen, QPixmap, QPolygonF, QValidator
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QFrame, QHBoxLayout, QHeaderView, QLabel,
                               QPushButton, QSpinBox, QTableView, QVBoxLayout, QWidget)

from ..config import data_dir
from ..db import Status

BG, PANEL, RAISED, LINE = "#0e1217", "#161c23", "#1f2730", "#2b3541"
TEXT, MUTED = "#e3e9f0", "#8b9aab"
ACCENT, OK, WARN, BAD = "#3b9cff", "#35c46a", "#f2a93b", "#ff5d5d"

STATUS_COLORS = {
    Status.COMPLETED: OK, Status.PARTIAL: WARN, Status.VERIFY_FAILED: BAD, Status.ANALYSIS_FAILED: BAD,
    Status.SKIPPED: MUTED, Status.PENDING: MUTED, Status.ANALYSING: ACCENT, Status.GENERATED: ACCENT,
    Status.WRITING: ACCENT, Status.VERIFYING: ACCENT,
    "verified": OK, "failed": BAD, "review": WARN, "unchanged": MUTED, "preserved": MUTED, "restored": ACCENT,
    "error": BAD, "warning": WARN,
}

QSS = f"""
* {{ font-family: 'Segoe UI'; font-size: 13px; }}
QWidget {{ color: {TEXT}; }}
QMainWindow, #page {{ background: {BG}; }}
QToolTip {{ background: {RAISED}; color: {TEXT}; border: 1px solid {LINE}; padding: 4px; }}
#sidebar {{ background: {PANEL}; border-right: 1px solid {LINE}; }}
#nav {{ text-align: left; padding: 10px 16px; border: none; border-left: 3px solid transparent;
        background: transparent; color: {MUTED}; border-radius: 0; }}
#nav:hover {{ color: {TEXT}; background: {RAISED}; }}
#nav:checked {{ color: {TEXT}; background: {RAISED}; border-left: 3px solid {ACCENT}; font-weight: 600; }}
#nav:focus {{ color: {TEXT}; }}
#panel {{ background: {PANEL}; border: 1px solid {LINE}; border-radius: 6px; }}
#h1 {{ font-size: 21px; font-weight: 600; }}
#h2 {{ font-size: 14px; font-weight: 600; }}
#muted {{ color: {MUTED}; }}
#value {{ font-size: 25px; font-weight: 600; }}
QPushButton {{ background: {RAISED}; border: 1px solid {LINE}; border-radius: 4px; padding: 6px 14px; }}
QPushButton:hover {{ border-color: {MUTED}; }}
QPushButton:focus {{ border-color: {ACCENT}; }}
QPushButton:pressed {{ background: {LINE}; }}
QPushButton:disabled {{ color: #5b6877; background: {PANEL}; }}
QPushButton:checked {{ border-color: {ACCENT}; color: {ACCENT}; }}
QPushButton#primary {{ background: {ACCENT}; color: #06121f; border: 1px solid {ACCENT}; font-weight: 600; }}
QPushButton#primary:hover {{ background: #62b1ff; }}
QPushButton#primary:disabled {{ background: #24405c; color: #7f95ab; border-color: #24405c; }}
QPushButton#big {{ background: {ACCENT}; color: #06121f; border: 2px solid {ACCENT}; font-weight: 700;
                   font-size: 18px; padding: 18px 28px; border-radius: 6px; }}
QPushButton#big:hover {{ background: #62b1ff; }}
QPushButton#big:focus {{ border: 2px solid {TEXT}; }}
QPushButton#big:disabled {{ background: #24405c; color: #7f95ab; border-color: #24405c; }}
QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox, QPlainTextEdit, QListWidget {{
    background: {BG}; border: 1px solid {LINE}; border-radius: 4px; padding: 5px;
    selection-background-color: #24507c; }}
QLineEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus, QComboBox:focus, QPlainTextEdit:focus,
QListWidget:focus, QTableView:focus {{ border-color: {ACCENT}; }}
QComboBox QAbstractItemView {{ background: {RAISED}; selection-background-color: #24507c; }}
QTableView {{ background: {PANEL}; alternate-background-color: #1a2129; border: 1px solid {LINE};
              border-radius: 6px; gridline-color: {LINE}; selection-background-color: #24507c;
              selection-color: {TEXT}; }}
QHeaderView::section {{ background: {RAISED}; color: {MUTED}; border: none; border-right: 1px solid {LINE};
                        padding: 6px 8px; font-weight: 600; }}
QTableCornerButton::section {{ background: {RAISED}; border: none; }}
QProgressBar {{ background: {BG}; border: 1px solid {LINE}; border-radius: 4px; height: 18px; text-align: center; }}
QProgressBar::chunk {{ background: #2673b8; border-radius: 3px; }}
QScrollArea {{ border: none; background: transparent; }}
QScrollArea > QWidget > QWidget {{ background: transparent; }}
QSplitter::handle {{ background: {BG}; }}
QMenu {{ background: {RAISED}; border: 1px solid {LINE}; }}
QMenu::item:selected {{ background: #24507c; }}
QTableView::item {{ padding-left: 5px; }}
QCheckBox::indicator, QRadioButton::indicator {{ width: 15px; height: 15px; border: 1px solid {MUTED};
    background: {BG}; border-radius: 3px; }}
QRadioButton::indicator {{ border-radius: 8px; }}
QCheckBox::indicator:checked {{ background: {ACCENT}; border-color: {ACCENT}; image: url(ICONS/check.png); }}
QRadioButton::indicator:checked {{ background: {ACCENT}; border-color: {ACCENT}; image: url(ICONS/dot.png); }}
QCheckBox::indicator:focus, QRadioButton::indicator:focus {{ border: 2px solid {TEXT}; }}
QCheckBox::indicator:disabled, QRadioButton::indicator:disabled {{ border-color: {LINE}; }}
QAbstractSpinBox::up-button, QAbstractSpinBox::down-button {{ width: 18px; border: none; background: transparent; }}
QAbstractSpinBox::up-button:hover, QAbstractSpinBox::down-button:hover {{ background: {LINE}; }}
QAbstractSpinBox::up-arrow {{ image: url(ICONS/up.png); width: 9px; height: 6px; }}
QAbstractSpinBox::down-arrow {{ image: url(ICONS/down.png); width: 9px; height: 6px; }}
QScrollBar:vertical {{ background: transparent; width: 12px; margin: 0; }}
QScrollBar:horizontal {{ background: transparent; height: 12px; margin: 0; }}
QScrollBar::handle {{ background: #3c4958; border-radius: 4px; margin: 2px; }}
QScrollBar::handle:vertical {{ min-height: 30px; }}
QScrollBar::handle:horizontal {{ min-width: 30px; }}
QScrollBar::handle:hover {{ background: #536376; }}
QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; }}
QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}
QTabWidget::pane {{ border: none; }}
QTabBar::tab {{ background: transparent; color: {MUTED}; padding: 8px 16px; border-bottom: 2px solid transparent; }}
QTabBar::tab:selected {{ color: {TEXT}; border-bottom: 2px solid {ACCENT}; }}
"""


def _icons() -> str:
    """Style sheets can only use picture files, so the few small symbols are drawn once."""
    folder = data_dir() / "ui"
    folder.mkdir(exist_ok=True)
    for name, size, points, color in (
            ("check", (15, 15), [(3.5, 7.5), (6.5, 10.5), (11.5, 4.5)], "#06121f"),
            ("dot", (15, 15), None, "#06121f"), ("up", (9, 6), [(1, 5), (4.5, 1.5), (8, 5)], TEXT),
            ("down", (9, 6), [(1, 1), (4.5, 4.5), (8, 1)], TEXT)):
        px = QPixmap(size[0] * 2, size[1] * 2)
        px.fill(Qt.GlobalColor.transparent)
        q = QPainter(px)
        q.setRenderHint(QPainter.RenderHint.Antialiasing)
        q.scale(2, 2)
        if points:
            q.setPen(QPen(QColor(color), 2))
            q.drawPolyline(QPolygonF([QPointF(*p) for p in points]))
        else:
            q.setBrush(QColor(color))
            q.setPen(Qt.PenStyle.NoPen)
            q.drawEllipse(QPointF(7.5, 7.5), 3.2, 3.2)
        q.end()
        px.save(str(folder / f"{name}.png"))
    return folder.as_posix()


def apply_theme(app: QApplication) -> None:
    app.setStyle("Fusion")
    p = QPalette()
    for role, color in ((QPalette.ColorRole.Window, BG), (QPalette.ColorRole.WindowText, TEXT),
                        (QPalette.ColorRole.Base, PANEL), (QPalette.ColorRole.AlternateBase, RAISED),
                        (QPalette.ColorRole.Text, TEXT), (QPalette.ColorRole.Button, RAISED),
                        (QPalette.ColorRole.ButtonText, TEXT), (QPalette.ColorRole.Highlight, ACCENT),
                        (QPalette.ColorRole.HighlightedText, "#06121f"),
                        (QPalette.ColorRole.PlaceholderText, MUTED), (QPalette.ColorRole.Mid, LINE),
                        (QPalette.ColorRole.Light, "#4a5867"), (QPalette.ColorRole.Dark, "#05080b"),
                        (QPalette.ColorRole.Link, ACCENT)):
        p.setColor(role, QColor(color))
    for role in (QPalette.ColorRole.Text, QPalette.ColorRole.WindowText, QPalette.ColorRole.ButtonText):
        p.setColor(QPalette.ColorGroup.Disabled, role, QColor("#5b6877"))
    app.setPalette(p)
    app.setStyleSheet(QSS.replace("ICONS", _icons()))


def label(text: str = "", kind: str = "", wrap: bool = False) -> QLabel:
    w = QLabel(text)
    if kind:
        w.setObjectName(kind)
    w.setWordWrap(wrap)
    w.setTextFormat(Qt.TextFormat.PlainText)    # titles may contain "<"
    return w


def button(text: str, slot: Optional[Callable] = None, kind: str = "", tip: str = "") -> QPushButton:
    b = QPushButton(text.replace("&", "&&"))
    b.setAccessibleName(text)
    if kind:
        b.setObjectName(kind)
    if tip:
        b.setToolTip(tip)
    if slot:
        b.clicked.connect(lambda _checked=False: slot())
    return b


def row(*items, spacing: int = 8) -> QHBoxLayout:
    """Widgets and layouts side by side; None adds stretch."""
    lay = QHBoxLayout()
    lay.setSpacing(spacing)
    for it in items:
        if it is None:
            lay.addStretch(1)
        elif isinstance(it, QWidget):
            lay.addWidget(it)
        else:
            lay.addLayout(it)
    return lay


def panel(*items, title: str = "") -> QFrame:
    f = QFrame()
    f.setObjectName("panel")
    lay = QVBoxLayout(f)
    lay.setContentsMargins(14, 12, 14, 12)
    lay.setSpacing(8)
    if title:
        lay.addWidget(label(title, "h2"))
    for it in items:
        if it is None:
            lay.addStretch(1)
        elif isinstance(it, QWidget):
            lay.addWidget(it)
        else:
            lay.addLayout(it)
    return f


class Tile(QFrame):
    def __init__(self, caption: str):
        super().__init__()
        self.setObjectName("panel")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(14, 10, 14, 10)
        lay.setSpacing(2)
        self.value = label("–", "value")
        cap = label(caption, "muted")
        lay.addWidget(self.value)
        lay.addWidget(cap)

    def set(self, value, color: str = TEXT) -> None:
        self.value.setText(f"{value:,}" if isinstance(value, int) else str(value))
        self.value.setStyleSheet(f"color: {color}")


class Page(QWidget):
    """Base of all pages: title line plus content.  `shown()` runs when the page is opened."""
    def __init__(self, core, title: str, subtitle: str = ""):
        super().__init__()
        self.core = core
        self.setObjectName("page")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self.body = QVBoxLayout(self)
        self.body.setContentsMargins(22, 18, 22, 18)
        self.body.setSpacing(12)
        self.title = label(title, "h1")
        self.head = row(self.title, None)
        self.body.addLayout(self.head)
        if subtitle:
            self.body.addWidget(label(subtitle, "muted", True))

    def shown(self) -> None:
        pass


class Table(QAbstractTableModel):
    """Rows of plain values.  `color(row, col)` and `text(value, col)` may be supplied."""
    def __init__(self, head: list[str], text: Callable = None, color: Callable = None, tip: Callable = None):
        super().__init__()
        self.head, self.rows = head, []
        self._text, self._color, self._tip = text, color, tip

    def set(self, rows: list) -> None:
        self.beginResetModel()
        self.rows = rows
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self.head)

    def headerData(self, i, orientation, role=Qt.ItemDataRole.DisplayRole):
        if role == Qt.ItemDataRole.DisplayRole and orientation == Qt.Orientation.Horizontal:
            return self.head[i]
        if role == Qt.ItemDataRole.TextAlignmentRole:
            return Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        return None

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        r, c = self.rows[index.row()], index.column()
        if role == Qt.ItemDataRole.DisplayRole:
            v = self._text(r, c) if self._text else r[c]
            return "" if v is None else str(v)
        if role == Qt.ItemDataRole.ForegroundRole and self._color:
            color = self._color(r, c)
            return QColor(color) if color else None
        if role == Qt.ItemDataRole.ToolTipRole:
            v = self._tip(r, c) if self._tip else self.data(index)
            return str(v) if v else None
        return None

    def sort(self, col, order=Qt.SortOrder.AscendingOrder) -> None:
        if not 0 <= col < len(self.head):
            return
        self.layoutAboutToBeChanged.emit()

        def key(r):
            v = r[col]
            return (v is not None and v != "", isinstance(v, str), v.lower() if isinstance(v, str) else v or 0)
        self.rows.sort(key=key, reverse=order == Qt.SortOrder.DescendingOrder)
        self.layoutChanged.emit()


def table_view(model: QAbstractTableModel, widths: list[int], sortable: bool = True) -> QTableView:
    v = QTableView()
    v.setModel(model)
    v.setAlternatingRowColors(True)
    v.setShowGrid(False)
    v.setWordWrap(False)
    v.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    v.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    v.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
    v.setTabKeyNavigation(False)
    v.verticalHeader().hide()
    v.verticalHeader().setDefaultSectionSize(28)
    h = v.horizontalHeader()
    h.setHighlightSections(False)
    h.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
    h.setStretchLastSection(True)
    for i, w in enumerate(widths):
        v.setColumnWidth(i, w)
    if sortable:
        h.setSortIndicator(-1, Qt.SortOrder.AscendingOrder)
        v.setSortingEnabled(True)
    return v


def selected_rows(view: QTableView) -> list:
    return [view.model().rows[i.row()] for i in view.selectionModel().selectedRows()]


class TimeSpin(QSpinBox):
    """Position in ms shown as m:ss.mmm; the lowest value means "not set"."""
    def __init__(self, length_ms: int = 0):
        super().__init__()
        self.setRange(-1, max(0, length_ms))
        self.setSingleStep(10)
        self.setSpecialValueText("not set")
        self.setKeyboardTracking(False)
        self.setMinimumWidth(104)

    def textFromValue(self, v: int) -> str:
        return f"{v // 60000}:{v % 60000 // 1000:02d}.{v % 1000:03d}"

    def valueFromText(self, text: str) -> int:
        return parse_time(text, -1)

    def validate(self, text: str, pos: int):
        t = text.strip()
        if not t or t == self.specialValueText() or parse_time(t, None) is not None:
            return QValidator.State.Acceptable, text, pos
        ok = all(ch in "0123456789:.," for ch in t)
        return (QValidator.State.Intermediate if ok else QValidator.State.Invalid), text, pos

    def position(self) -> Optional[int]:
        return None if self.value() < 0 else self.value()

    def set_position(self, ms: Optional[int]) -> None:
        self.blockSignals(True)
        self.setValue(-1 if ms is None else int(ms))
        self.blockSignals(False)


def parse_time(text: str, default):
    try:
        parts = text.strip().replace(",", ".").split(":")
        total = 0.0
        for p in parts:
            total = total * 60 + float(p)
        return int(round(total * 1000)) if total >= 0 and len(parts) <= 3 else default
    except ValueError:
        return default


def bold() -> QFont:
    f = QFont()
    f.setBold(True)
    return f


def duration(seconds: Optional[float]) -> str:
    if seconds is None:
        return "–"
    s = int(seconds)
    if s >= 3600:
        return f"{s // 3600} h {s % 3600 // 60:02d} min"
    return f"{s // 60} min {s % 60:02d} s" if s >= 60 else f"{s} s"

