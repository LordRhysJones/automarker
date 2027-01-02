"""Finds RadioBOSS, its marker storage and, if it is switched on, its Remote API."""
from __future__ import annotations

from typing import Optional

from ...config import Settings
from ...markers import MARKER_KEYS, MARKERS
from ..base import ConnectionState, Diagnostic, PlayoutService, StoreError, ToolInfo, UnsupportedStorage, WriteOutcome, \
    matches
from .api import ApiError, RadioBossApi
from .detect import Installation, detect_installations
from .store import RadioBossStore


class RadioBossService(PlayoutService):
    info = ToolInfo(
        "radioboss", "RadioBOSS", MARKER_KEYS, tested=True, hook_limit_ms=21000, default_mix_ms=2500, poll_s=3.0,
        how="Markers are written straight into RadioBOSS's track database and read back. RadioBOSS may stay open.")
    store: Optional[RadioBossStore]

    def __init__(self, settings: Settings):
        super().__init__(settings)
        self.installation: Optional[Installation] = None
        self.api: Optional[RadioBossApi] = None
        self.api_trusted = False    # proven to report markers the same way the database stores them

    def connect(self) -> ConnectionState:
        with self._lock:
            self.installation = self.api = None
            return super().connect()

    def _connect(self, diag: list[Diagnostic]) -> tuple[ConnectionState, str]:
        found = detect_installations(self.settings.radioboss_dir)
        if not found:
            diag.append(Diagnostic("Installation", False, "RadioBOSS was not found on this computer"))
            return ConnectionState.DISCONNECTED, "RadioBOSS is not installed, or its folder is not set"
        running = [i for i in found if i.running_pid()]
        inst = self.installation = (running or found)[0]
        diag.append(Diagnostic("Installation", True, f"{inst.directory}  ({inst.version or 'version unknown'})"))
        pid = inst.running_pid()
        diag.append(Diagnostic("RadioBOSS program", None, f"Running (process {pid})" if pid else
                               "Not running - markers can still be written"))
        if inst.settings_dir is None:
            diag.append(Diagnostic("Settings folder", False, "Not found or ambiguous"))
            return ConnectionState.ERROR, "RadioBOSS's settings folder could not be identified"
        diag.append(Diagnostic("Settings folder", True, str(inst.settings_dir)))
        if inst.database is None:
            diag.append(Diagnostic("Marker storage", False, f"{inst.storage_label} - not supported"))
            return (ConnectionState.ERROR,
                    f"RadioBOSS keeps markers in '{inst.storage_label}'. AutoMarker supports "
                    "'Database (SQLite)' (RadioBOSS Settings > General > Additional track information).")
        diag.append(Diagnostic("Marker storage", True, inst.storage_label +
                               (", dedicated" if inst.dedicated_db else ", shared")))
        store = RadioBossStore(inst.database)
        try:
            store.check_schema()
            n = store.counts()
        except UnsupportedStorage as e:
            diag.append(Diagnostic("Database layout", False, str(e)))
            return ConnectionState.ERROR, str(e)
        except StoreError as e:
            diag.append(Diagnostic("Database", False, str(e)))
            return ConnectionState.ERROR, str(e)
        self.store = store
        diag.append(Diagnostic("Database", True, f"{inst.database}  ({n['tracks']} tracks, "
                                                 f"{n['libraries']} libraries)"))
        ok, why = store.can_write()
        diag.append(Diagnostic("Write permission", ok, why))
        self._connect_api(inst, pid, diag)
        if not ok:
            return ConnectionState.READ_ONLY, f"Markers can be read but not written: {why}"
        return ConnectionState.CONNECTED, f"RadioBOSS {inst.version} - {n['tracks']} known tracks"

    def _connect_api(self, inst: Installation, pid: Optional[int], diag: list[Diagnostic]) -> None:
        name = "Remote API (scheduler, second check)"
        if not pid or not inst.api_enabled:
            diag.append(Diagnostic(name, None, "Off. To use it, set a password and enable it in RadioBOSS: "
                                               "Settings > API"))
            return
        if not self.settings.api_password:
            diag.append(Diagnostic(name, None, "Enabled in RadioBOSS; enter its password here to use it "
                                               "(RadioBOSS does not start the API without one)"))
            return
        api = RadioBossApi(self.settings.api_port or inst.api_port, self.settings.api_password)
        try:
            info = api.status()
        except ApiError as e:
            diag.append(Diagnostic(name, False, str(e)))
            return
        self.api = api
        if not self.settings.use_api_check:
            diag.append(Diagnostic(name, True, "Connected. The second check of markers is switched off in Settings"))
            return
        self.api_trusted = self._calibrate_api()
        diag.append(Diagnostic(name, True, f"Connected, RadioBOSS {info.get('version', '?')}" +
                               ("" if self.api_trusted else
                                ". No track confirms yet that it reports markers in the same form, so "
                                "differences are logged but do not count as failures")))

    def _calibrate_api(self) -> bool:
        """Compare API and database on tracks that already have markers."""
        known = [t for t in self.store.read_all().values()
                 if sum(t.markers_raw[k] > 0 for k in ("outro", "mix", "start", "end", "intro")) >= 2][:5]
        for t in known:
            try:
                seen = self.api.read_markers(t.key)
            except ApiError:
                continue
            if seen and all(matches(v, t.markers_raw[k], 1) for k, v in seen.items()):
                return True
        return False

    def _second_check(self, path: str, out: WriteOutcome, tol: int) -> None:
        """The running RadioBOSS must not report something different from its database."""
        if self.api is None or not self.settings.use_api_check:
            return
        try:
            seen = self.api.read_markers(path)
        except ApiError as e:
            out.errors.append(f"API check skipped: {e}")
            return
        out.api_checked = True
        for k in list(out.verified):
            if k in seen and not matches(seen[k], out.results[k].intended, tol):
                res = out.results[k]
                if not self.api_trusted:
                    out.errors.append(f"The API reports {seen[k]} for {MARKERS[k].label}, the database {res.actual}")
                    continue
                res.verified, res.actual = False, seen[k]
                res.error = (f"Saved in the database, but the running RadioBOSS reports {seen[k]} "
                             f"instead of {res.intended}")

    def editor_command(self, path: str) -> Optional[list[str]]:
        return [str(self.installation.directory / "TrackTool.exe"), path] if self.installation else None
