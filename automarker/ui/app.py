"""Main window."""
from __future__ import annotations

import sys
import traceback

from PySide6.QtCore import QLockFile, QSettings, Qt, QTimer
from PySide6.QtGui import QColor, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import (QApplication, QButtonGroup, QHBoxLayout, QMainWindow, QMessageBox, QPushButton,
                               QStackedWidget, QVBoxLayout, QWidget)

from .. import APP_NAME, __version__
from ..config import DataFolderError, Settings, data_dir
from .core import Core
from .editor import Editor, TransitionPage
from .pages import STATE_COLORS, Bulk, Connection, Dashboard, Library, Logs, Queue, Reports, SettingsPage, choose_tool, confirm
from .shows import SchedulerPage, ShowsPage
from .widgets import BAD, OK, PANEL, apply_theme, label


def icon() -> QIcon:
    px = QPixmap(64, 64)
    px.fill(Qt.GlobalColor.transparent)
    q = QPainter(px)
    q.setRenderHint(QPainter.RenderHint.Antialiasing)
    q.setBrush(QColor(PANEL))
    q.setPen(Qt.PenStyle.NoPen)
    q.drawRoundedRect(0, 0, 64, 64, 12, 12)
    q.setBrush(QColor("#5f86ad"))
    for i, h in enumerate((14, 30, 44, 24, 38, 18)):
        q.drawRect(7 + i * 9, 32 - h // 2, 5, h)
    q.setBrush(QColor("#ff5c8a"))
    q.drawRect(42, 6, 3, 52)
    q.end()
    return QIcon(px)


class MainWindow(QMainWindow):
    def __init__(self, core: Core):
        super().__init__()
        self.core = core
        self.replaced = False       # another window has taken over
        self.setWindowTitle(APP_NAME)
        self.resize(1360, 860)
        self.setMinimumSize(1080, 680)
        side = QWidget()
        side.setObjectName("sidebar")
        side.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        side.setFixedWidth(214)
        nav = QVBoxLayout(side)
        nav.setContentsMargins(0, 18, 0, 14)
        nav.setSpacing(1)
        name = label(APP_NAME, "h1")
        name.setContentsMargins(18, 0, 0, 14)
        nav.addWidget(name)
        self.stack = QStackedWidget()
        self.pages: dict[str, QWidget] = {}
        self.buttons: dict[str, QPushButton] = {}
        group = QButtonGroup(self)
        extra = [("shows", "Syndicated Shows", ShowsPage(core)), ("scheduler", "RadioBOSS Scheduler",
                                                                 SchedulerPage(core, self.go))] if core.keeper else []
        for key, text, page in (
                ("dashboard", "Dashboard", Dashboard(core, self.go)), ("library", "Music Library", Library(core)),
                ("bulk", "Bulk Auto-Marker", Bulk(core)), ("editor", "Waveform Editor", Editor(core)),
                ("transition", "Transition Preview", TransitionPage(core)), *extra, ("queue", "Processing Queue", Queue(core)),
                ("logs", "Verification & Logs", Logs(core)), ("reports", "Reports", Reports(core)),
                ("connection", "Playout Software", Connection(core)), ("settings", "Settings", SettingsPage(core))):
            b = QPushButton(text.replace("&", "&&"))
            b.setObjectName("nav")
            b.setCheckable(True)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.clicked.connect(lambda _=False, k=key: self.go(k))
            group.addButton(b)
            nav.addWidget(b)
            self.buttons[key], self.pages[key] = b, page
            self.stack.addWidget(page)
        nav.addStretch(1)
        self.conn = label("", "", True)
        self.conn.setContentsMargins(18, 0, 10, 0)
        nav.addWidget(self.conn)
        version = label(f"Version {__version__}", "muted")
        version.setContentsMargins(18, 0, 0, 0)
        nav.addWidget(version)

        self.toast = label("", "", True)
        self.toast.hide()
        self.toast.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.toast_timer = QTimer(self)
        self.toast_timer.setSingleShot(True)
        self.toast_timer.timeout.connect(self.toast.hide)
        right = QWidget()
        col = QVBoxLayout(right)
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(0)
        col.addWidget(self.stack, 1)
        col.addWidget(self.toast)
        main = QWidget()
        lay = QHBoxLayout(main)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        lay.addWidget(side)
        lay.addWidget(right, 1)
        self.setCentralWidget(main)

        core.message.connect(self.show_message)
        core.connection_changed.connect(self._connection)
        core.open_editor.connect(lambda _k: self.go("editor"))
        core.open_transition.connect(lambda _k: self.go("transition"))
        self._connection()
        self.go("dashboard")

    def go(self, key: str) -> None:
        self.buttons[key].setChecked(True)
        self.stack.setCurrentWidget(self.pages[key])
        self.pages[key].shown()

    def show_message(self, text: str, error: bool) -> None:
        color = BAD if error else OK
        self.toast.setStyleSheet(f"background: {PANEL}; border-top: 2px solid {color}; padding: 10px 22px;")
        self.toast.setText(text)
        self.toast.show()
        self.toast_timer.start(12000 if error else 6000)

    def _connection(self) -> None:
        st = self.core.service.state
        self.conn.setText(f"● {self.core.service.info.name}\n{st.value}")
        self.conn.setStyleSheet(f"color: {STATE_COLORS[st]}")

    def may_leave(self) -> bool:
        editor = self.pages["editor"]
        return not editor.dirty or confirm(self, "Unsaved markers", f"The changes to “{editor.t.title}” have not been "
                                           "saved.", "Continue without saving")

    def closeEvent(self, e) -> None:
        if self.replaced:
            e.accept()
            return
        if not self.may_leave():
            e.ignore()
            return
        if self.core.processor.running and not confirm(
                self, "Processing is running", "The track being written is finished and checked first. You can "
                "continue the rest the next time you start AutoMarker.", "Stop and close"):
            e.ignore()
            return
        self.setEnabled(False)
        QApplication.processEvents()
        self.release()
        e.accept()

    def release(self) -> None:
        for name in ("editor", "transition", "shows"):
            if name in self.pages:
                self.pages[name].player.stop()
        QSettings(str(data_dir() / "window.ini"), QSettings.Format.IniFormat).setValue("geometry", self.saveGeometry())
        self.core.shutdown()


class Windows:
    """Keeps the one window.  Another playout tool has other data and other markers, so it gets a new one."""
    def __init__(self):
        self.win: MainWindow | None = None
        self.open()

    def open(self) -> None:
        core = Core()
        self.win = MainWindow(core)
        geo = QSettings(str(data_dir() / "window.ini"), QSettings.Format.IniFormat).value("geometry")
        if geo:
            self.win.restoreGeometry(geo)
        core.tool_change.connect(self.switch, Qt.ConnectionType.QueuedConnection)
        self.win.show()
        core.start()

    def switch(self, tool: str) -> None:
        old = self.win
        if old.core.processor.running or not old.may_leave():
            old.pages["connection"].shown()
            return
        old.release()
        old.core.settings.playout = tool
        old.core.settings.save()
        self.open()
        self.win.go("connection")
        old.replaced = True
        old.close()
        old.deleteLater()


def run() -> int:
    try:        # own taskbar entry instead of Python's
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("AutoMarker.AutoMarker")
    except OSError:
        pass
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setWindowIcon(icon())
    try:
        data_dir()
    except DataFolderError as e:
        QMessageBox.critical(None, APP_NAME, str(e))
        return 2
    apply_theme(app)
    lock = QLockFile(str(data_dir() / "app.lock"))
    lock.setStaleLockTime(0)        # the lock dies with its process
    if not lock.tryLock(200):
        QMessageBox.information(None, APP_NAME, "AutoMarker is already open.")
        return 0
    settings = Settings.load()
    if not settings.playout:
        if not choose_tool(settings):
            return 0
        settings.save()
    windows = Windows()

    def report(kind, value, tb) -> None:
        """An unexpected error is shown and logged, never silently lost."""
        text = "".join(traceback.format_exception(kind, value, tb))
        if sys.stderr:
            sys.stderr.write(text)
        core = windows.win.core
        try:
            core.view.event(text[-2000:], "error")
        except Exception:
            pass
        core.message.emit(f"Unexpected error: {value}", True)
    sys.excepthook = report
    core = windows.win.core
    if core.settings.resume_on_start and core.view.unfinished_session():
        def resume_when_ready():
            s = core.view.unfinished_session()
            if s and core.service.writable and not core.processor.running:
                core.connection_changed.disconnect(resume_when_ready)
                core.processor.resume_session(s["id"])
                windows.win.go("bulk")
        core.connection_changed.connect(resume_when_ready)
    return app.exec()

