"""What every playout tool has in common: the data model and the verified write workflow.

A tool consists of a *store*, which reads and writes the tool's own storage, and a *service*, which finds
that storage and runs write -> read back -> compare -> retry.

Inside AutoMarker a stored marker value is always the integer made by markers.encode(), whatever the tool
itself uses.  Each store translates to and from the tool's own form.
"""
from __future__ import annotations

import ctypes
import re
import threading
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Callable, Optional

from ..config import Settings
from ..markers import MARKER_KEYS, MARKERS, decode_all


class StoreError(Exception):
    """The storage refused or failed an operation."""


class UnsupportedStorage(StoreError):
    """The storage is not in a form this application may write to."""


class ConflictError(StoreError):
    """The markers changed since they were read."""


def _lower(text: str) -> str:
    """Lower-case the way Windows programs do."""
    buf = ctypes.create_unicode_buffer(text)     # sized in UTF-16 units, so emoji are safe
    ctypes.windll.user32.CharLowerBuffW(buf, len(buf) - 1)
    return buf.value


def path_key(path: str) -> str:
    """Canonical identity of a file: lower case, single backslashes."""
    p = _lower(str(path).replace("/", "\\"))
    unc = p.startswith("\\\\")
    p = re.sub(r"\\{2,}", r"\\", p)
    return "\\" + p if unc else p


@dataclass
class TrackRow:
    """One audio file as the playout tool knows it.

    A tool can hold several rows for one file; all of them are kept in step.
    """
    key: str
    rows: dict[int | str, str] = field(default_factory=dict)        # row id -> path as stored by the tool
    raw: dict[int | str, dict[str, int]] = field(default_factory=dict)      # row id -> marker values
    length_ms: int = 0
    title: str = ""
    artist: str = ""
    album: str = ""
    genre: str = ""
    bpm: str = ""
    identifier: str = ""        # the tool's own type of item, "" or "music" for songs
    native: dict[int | str, str] = field(default_factory=dict)      # row id -> the tool's own text

    @property
    def primary_id(self) -> Optional[int | str]:
        if not self.rows:
            return None
        exact = [i for i, fn in self.rows.items() if fn == self.key]
        return exact[0] if exact else min(self.rows)

    @property
    def markers_raw(self) -> dict[str, int]:
        pid = self.primary_id
        return dict(self.raw[pid]) if pid is not None else {k: -1 for k in MARKER_KEYS}

    def positions(self) -> dict[str, Optional[int]]:
        return decode_all(self.markers_raw, self.length_ms)


@dataclass(frozen=True)
class TrackRef:
    """What is known about a track when its markers are written."""
    length_ms: int = 0
    title: str = ""
    artist: str = ""


class Store:
    """Access to one tool's storage.  Every read must go to the storage itself, never to a cache."""
    snapshot_ext = ".bak"

    def check_schema(self) -> None:
        """Raise unless the storage looks like the one this code was written for."""

    def can_write(self) -> tuple[bool, str]:
        raise NotImplementedError

    def available(self) -> bool:
        return True

    def change_token(self) -> tuple:
        """Cheap value that changes when somebody else writes.  () = cannot tell."""
        return ()

    def read_all(self) -> dict[str, TrackRow]:
        raise NotImplementedError

    def read_track(self, path: str) -> Optional[TrackRow]:
        raise NotImplementedError

    def other_paths(self, on_error: Callable[[str], None]) -> list[str]:
        """Files the tool lists without having a marker record for them."""
        return []

    def preview(self, row: Optional[TrackRow], changes: dict[str, int], length_ms: int) -> dict[str, int]:
        """What reading back must return after `changes` were written.

        Differs from `changes` only where the tool has one form for two meanings, for example
        "End not set" and "End at the end of the file".
        """
        return dict(changes)

    def write_markers(self, path: str, changes: dict[str, int], expected: Optional[dict] = None,
                      ref: TrackRef = TrackRef()) -> None:
        """Write marker values.  `expected` holds the values read earlier; if anything differs now,
        somebody edited the track in between and ConflictError is raised.  A successful return is
        not proof of anything, the caller reads the values back."""
        raise NotImplementedError

    def snapshot(self, destination: Path) -> Path:
        """Copy of everything this store may change."""
        raise NotImplementedError


class ConnectionState(str, Enum):
    CONNECTED = "Connected"
    READ_ONLY = "Read-only"
    DISCONNECTED = "Disconnected"
    ERROR = "Connection error"


@dataclass
class Diagnostic:
    name: str
    ok: Optional[bool]      # None = information only
    detail: str


@dataclass
class MarkerResult:
    key: str
    intended: int
    previous: int
    actual: Optional[int] = None    # value read back from the tool's storage
    verified: bool = False
    attempts: int = 0
    error: str = ""


@dataclass
class WriteOutcome:
    results: dict[str, MarkerResult] = field(default_factory=dict)
    attempts: int = 0
    errors: list[str] = field(default_factory=list)
    api_checked: bool = False

    @property
    def verified(self) -> list[str]:
        return [k for k, r in self.results.items() if r.verified]

    @property
    def failed(self) -> list[str]:
        return [k for k, r in self.results.items() if not r.verified]


@dataclass(frozen=True)
class Field:
    """One connection setting, shown on the Playout Software page."""
    key: str
    label: str
    kind: str = "text"          # text, number, password, file, folder
    default: str = ""
    hint: str = ""


@dataclass(frozen=True)
class ToolInfo:
    id: str
    name: str
    markers: tuple[str, ...]    # the markers this tool can store
    how: str                    # where the markers go, in words for the user
    after: str = ""             # what the user has to do afterwards
    tested: bool = False        # checked by hand with the real program
    exports: bool = False       # AutoMarker prepares a file; the tool has to import it
    export_name: str = ""
    export_filter: str = ""
    fields: tuple[Field, ...] = ()
    uses_folders: bool = False  # the tool has no library AutoMarker can read, so music folders are needed
    known_only: bool = False    # only tracks the tool already has can be marked
    sets_own: bool = False      # the tool sets cue points by itself, so "already set" does not mean "by hand"
    hook_limit_ms: int = 0
    default_mix_ms: int = 0     # how early the next item starts when there is no Mix marker
    poll_s: float = 30.0

    @property
    def saved(self) -> str:
        """Column and tile title for markers that were read back."""
        return f"Prepared for {self.name}" if self.exports else f"Verified in {self.name}"

    @property
    def now(self) -> str:
        return "Prepared" if self.exports else f"In {self.name}"


class PlayoutService:
    info: ToolInfo

    def __init__(self, settings: Settings):
        self.settings = settings
        self.store: Optional[Store] = None
        self.state = ConnectionState.DISCONNECTED
        self.message = "Not connected yet"
        self.diagnostics: list[Diagnostic] = []
        self._lock = threading.RLock()

    # -- connection -------------------------------------------------------
    def connect(self) -> ConnectionState:
        with self._lock:
            diag: list[Diagnostic] = []
            self.store = None
            self.state, self.message = self._connect(diag)
            self.diagnostics = diag
            return self.state

    def _connect(self, diag: list[Diagnostic]) -> tuple[ConnectionState, str]:
        raise NotImplementedError

    def _open(self, store: Store, diag: list[Diagnostic], message: str) -> tuple[ConnectionState, str]:
        """Check a store and use it.  For tools without further needs."""
        try:
            store.check_schema()
        except StoreError as e:
            diag.append(Diagnostic("Storage", False, str(e)))
            return ConnectionState.ERROR, str(e)
        self.store = store
        ok, why = store.can_write()
        diag.append(Diagnostic("Write permission", ok, why))
        if not ok:
            return ConnectionState.READ_ONLY, f"Markers can be read but not written: {why}"
        return ConnectionState.CONNECTED, message

    def option(self, key: str) -> str:
        """A connection setting, or its default."""
        f = next(f for f in self.info.fields if f.key == key)
        if f.kind == "password":
            return self.settings.tool_secret(self.info.id, key)
        return self.settings.tool_option(self.info.id, key) or f.default

    def samples(self) -> list[str]:
        """Markers as the tool really stores them, for a bug report."""
        if self.store is None:
            return []
        rows = [r for r in self.store.read_all().values() if r.native][:3]
        return [f"{r.length_ms} ms: {t}" for r in rows for t in r.native.values()]

    @property
    def writable(self) -> bool:
        return self.state == ConnectionState.CONNECTED and self.store is not None

    def require_store(self) -> Store:
        if self.store is None:
            raise StoreError(f"{self.info.name} is not connected")
        return self.store

    def enabled_markers(self) -> list[str]:
        """Markers the user wants and the tool can store."""
        return [k for k in self.settings.enabled_markers() if k in self.info.markers]

    def editor_command(self, path: str) -> Optional[list[str]]:
        """Command that opens the tool's own marker editor for a file."""
        return None

    # -- verified writing -------------------------------------------------
    def write_verified(self, path: str, changes: dict[str, int], before: Optional[TrackRow],
                       on_stage: Callable[[str], None] = lambda s: None,
                       sleep: Callable[[float], None] = time.sleep, ref: TrackRef = TrackRef()) -> WriteOutcome:
        """Write marker values, read every one back independently, retry those that differ.

        A marker counts as verified only if a fresh read returns the intended value, in every row
        the tool holds for the file, within the configured tolerance.
        """
        store = self.require_store()
        unknown = [MARKERS[k].label for k in changes if k not in self.info.markers]
        if unknown:
            raise ValueError(f"{self.info.name} has no place for: {', '.join(unknown)}")
        if before and before.length_ms:
            ref = TrackRef(before.length_ms, ref.title, ref.artist)
        prev = before.markers_raw if before else {}
        wanted = store.preview(before, changes, ref.length_ms) if changes else {}
        out = WriteOutcome({k: MarkerResult(k, wanted[k], prev.get(k, -1)) for k in changes})
        expected = before.raw if before else {}     # {} = there must still be no record
        tol = max(0, self.settings.tolerance_ms)
        pending = dict(changes)
        for attempt in range(1, self.settings.write_retries + 2 if changes else 1):
            if attempt > 1:
                sleep(self.settings.retry_delay_s * (attempt - 1))
            out.attempts = attempt
            for k in pending:
                out.results[k].attempts = attempt
            error = ""
            on_stage("writing")
            try:
                with self._lock:
                    store.write_markers(path, pending, expected, ref)
                expected = None     # our own write has changed the row from here on
            except ConflictError as e:
                # someone edited the track: do not overwrite their work
                self._fail(out, pending, str(e))
                self._read_actual(store, path, out)
                return out
            except (StoreError, OSError, ValueError) as e:
                error = str(e)
                out.errors.append(f"Attempt {attempt}: {error}")
            on_stage("verifying")
            try:
                pending = self._verify(store, path, out, pending, tol, error)
            except (StoreError, OSError) as e:
                self._fail(out, pending, f"Read-back failed: {e}")
                out.errors.append(f"Attempt {attempt}: read-back failed: {e}")
            if not pending:
                break
        if out.verified:
            self._second_check(path, out, tol)
        return out

    def _verify(self, store: Store, path: str, out: WriteOutcome,
                pending: dict[str, int], tol: int, error: str) -> dict[str, int]:
        row = store.read_track(path)
        left: dict[str, int] = {}
        for k, value in pending.items():
            res = out.results[k]
            values = [r[k] for r in row.raw.values()] if row else []
            wrong = [v for v in values if not matches(v, res.intended, tol)]
            res.actual = wrong[0] if wrong else (values[0] if values else None)
            res.verified = bool(values) and not wrong
            if res.verified:
                res.error = ""
            else:
                res.error = error or (f"{self.info.name} returned {res.actual}, expected {res.intended}"
                                      if values else f"{self.info.name} has no record of this file")
                left[k] = value
        return left

    def _second_check(self, path: str, out: WriteOutcome, tol: int) -> None:
        """Another independent way to look at the markers, if the tool offers one."""

    @staticmethod
    def _fail(out: WriteOutcome, keys, message: str) -> None:
        for k in keys:
            out.results[k].verified = False
            out.results[k].error = message

    @staticmethod
    def _read_actual(store: Store, path: str, out: WriteOutcome) -> None:
        try:
            row = store.read_track(path)
        except StoreError:
            return
        if row:
            for k, r in out.results.items():
                r.actual = row.markers_raw[k]

    def audit(self, path: str, intended: dict[str, int]) -> dict[str, Optional[int]]:
        """Re-read a track; return the markers that no longer hold the intended value."""
        row = self.require_store().read_track(path)
        if row is None:
            return {k: None for k in intended}
        tol = max(0, self.settings.tolerance_ms)
        return {k: row.markers_raw[k] for k, v in intended.items()
                if any(not matches(r[k], v, tol) for r in row.raw.values())}


def matches(actual: int, want: int, tol: int) -> bool:
    """'Not set' must match exactly; a tolerance never turns -1 into 0."""
    if want < 0 or actual < 0:
        return actual < 0 and want < 0
    return abs(actual - want) <= tol
