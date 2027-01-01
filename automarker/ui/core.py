"""Connects the processing engine to the interface.  Nothing slow runs on the interface thread."""
from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Optional

from PySide6.QtCore import QObject, Qt, QTimer, Signal

from .. import library
from ..config import Settings, db_path
from ..db import Database
from ..processor import BulkProcessor
from ..playout import ConnectionState, TrackRow, create


class Core(QObject):
    engine_event = Signal(str, object)      # kind, payload - see BulkProcessor.notify
    connection_changed = Signal()
    library_changed = Signal()
    track_changed = Signal(str)
    settings_changed = Signal()
    open_editor = Signal(str)
    open_transition = Signal(str)
    tool_change = Signal(str)           # the user chose another playout tool
    message = Signal(str, bool)             # text, is_error
    job_finished = Signal(object, object)

    def __init__(self):
        super().__init__()
        self.settings = Settings.load()
        self.db = Database(db_path(self.settings.playout))      # used by the processing thread
        self.view = Database(self.db.path)  # separate connection, so the interface never waits for it
        self.service = create(self.settings)
        self.processor = BulkProcessor(self.service, self.db, self.settings, self.engine_event.emit)
        self.rows: dict[str, TrackRow] = {}
        self._token: Optional[tuple] = None
        self._busy = False
        self._checking = False
        self._next_try = 0.0
        self._scan_stop = threading.Event()
        self.engine_event.connect(self._on_engine, Qt.ConnectionType.QueuedConnection)
        # bound methods of this object, so Qt delivers both on the interface thread
        self.job_finished.connect(self._deliver, Qt.ConnectionType.QueuedConnection)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._tick)
        self.pool = ThreadPoolExecutor(4, "job")

    def start(self) -> None:
        self.connect_tool()
        self.timer.start(3000)

    def shutdown(self) -> None:
        self.timer.stop()
        self._scan_stop.set()
        self.processor.stop(30)
        self.pool.shutdown(wait=False, cancel_futures=True)
        self.db.close()
        self.view.close()

    # -- background jobs --------------------------------------------------
    def run(self, fn: Callable, done: Callable = lambda r: None, failed: Optional[Callable] = None) -> None:
        failed = failed or (lambda text: self.message.emit(text, True))

        def job() -> None:
            try:
                call, value = done, fn()
            except Exception as e:
                call, value = failed, str(e) or type(e).__name__
            try:
                self.job_finished.emit(call, value)
            except RuntimeError:        # the window was closed in the meantime
                pass
        self.pool.submit(job)

    def _deliver(self, call: Callable, value) -> None:
        call(value)

    # -- playout tool -------------------------------------------------------
    def connect_tool(self, then: Callable = lambda: None) -> None:
        if self._checking or self.processor.running:
            return
        self._checking = True
        before = self.service.state

        def done(_):
            self._checking = False
            self.connection_changed.emit()
            if self.service.store and (not self.rows or before != self.service.state):
                self.refresh(folders=False)
            then()

        def failed(msg):
            self._checking = False
            self.message.emit(msg, True)
        self.run(self.service.connect, done, failed)

    def _tick(self) -> None:
        if self.processor.running or self._busy or self._checking:
            return
        if self.service.state != ConnectionState.CONNECTED:
            if time.monotonic() >= self._next_try:
                self._next_try = time.monotonic() + self.service.info.poll_s
                self.connect_tool()
            return
        # did the tool itself, or another program, save something?
        store = self.service.store
        token = store.change_token()
        if token != self._token:
            if not store.available():
                self.connect_tool()
            else:
                self.refresh(folders=False)

    def refresh(self, folders: bool = True) -> None:
        """Read the playout tool again; with `folders` also walk the extra music folders."""
        if folders and self.service.info.uses_folders and not self._checking and not self.processor.running \
                and getattr(self, "_folders", None) != self.settings.folders:
            self._folders = list(self.settings.folders)
            self.connect_tool(lambda: self.refresh(True))
            return
        if self._busy or self.processor.running or self.service.store is None:
            return
        self._busy = True
        token = self.service.store.change_token()

        def work():
            if folders or not self.rows or not self.settings.folders:
                return library.refresh(self.service, self.db, self.settings, stop=self._scan_stop.is_set,
                                       progress=lambda n, w: self.engine_event.emit(
                                           "scan", {"count": n, "where": w}))
            return self.service.require_store().read_all()

        def done(rows):
            self._busy, self._token, self.rows = False, token, rows
            self.library_changed.emit()

        def failed(msg):
            self._busy = False
            self.message.emit(msg, True)
        self.run(work, done, failed)

    def reload_track(self, key: str) -> None:
        t = self.view.track(key)

        def done(row):
            if row:
                self.rows[key] = row
            self.track_changed.emit(key)
        self.run(lambda: self.service.require_store().read_track(t["path"] if t else key), done)

    def _on_engine(self, kind: str, info: dict) -> None:
        if kind == "track":
            self.reload_track(info["key"])
        elif kind == "error":
            self.message.emit(info["message"], True)
        elif kind == "finished":
            self.refresh(folders=False)
            self.connection_changed.emit()

    def process(self, mode: str, keys: Optional[list[str]] = None) -> bool:
        try:
            self.processor.start(mode, keys)
            return True
        except Exception as e:
            self.message.emit(str(e), True)
            return False

    def save_settings(self) -> None:
        try:
            self.settings.save()
        except OSError as e:
            self.message.emit(f"The settings could not be saved: {e}", True)
        self.settings_changed.emit()
