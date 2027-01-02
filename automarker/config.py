"""Paths and user settings."""
from __future__ import annotations

import base64
import ctypes
import json
import os
import shutil
import sys
import threading
from ctypes import wintypes
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

from .markers import AUTO_KEYS


def app_root() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def _writable(path: Path) -> bool:
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / f".w{os.getpid()}"
        probe.write_text("x")
        probe.unlink()
        return True
    except OSError:
        return False


class DataFolderError(OSError):
    pass


def _installed_data() -> Path | None:
    """The data folder chosen in the installer, or None when the program was not installed."""
    try:
        text = (app_root() / "data-folder.txt").read_text("utf-8-sig").strip()
    except OSError:
        return None
    return Path(text) if text else None


def data_dir() -> Path:
    """The folder chosen at installation, else next to the program, else the user's local profile."""
    override = os.environ.get("AUTOMARKER_DATA")
    if override:
        p = Path(override)
        p.mkdir(parents=True, exist_ok=True)
        return p
    chosen = _installed_data()
    if chosen:
        # never fall back to another folder: that would look as if all history and backups were gone
        if not _writable(chosen):
            raise DataFolderError(f"AutoMarker cannot use its data folder:\n{chosen}\n\nConnect the drive, or run the "
                                  "installer again to choose another folder.")
        return chosen
    for base in _search_roots():
        if (base / "data").is_dir() and _writable(base / "data"):
            return base / "data"
    local = app_root() / "data"
    if _writable(local):
        return local
    base = Path(os.environ.get("LOCALAPPDATA", Path.home()))
    old = base / "RadioBOSS AutoMarker"         # name of version 1.0
    p = old if (old / "automarker.db").is_file() else base / "AutoMarker"
    p.mkdir(parents=True, exist_ok=True)
    return p


def db_path(tool: str) -> Path:
    """Every playout tool has its own history, so markers of one are never taken for those of another."""
    return data_dir() / ("automarker.db" if tool in ("", "radioboss") else f"automarker-{tool}.db")


def _search_roots() -> list[Path]:
    root = app_root()
    # a frozen build lives in <project>/dist/<name>/, so also look upwards
    return [root, *list(root.parents)[:2]] if getattr(sys, "frozen", False) else [root]


def find_tool(name: str) -> str:
    """Locate ffmpeg/ffprobe: bundled copy first, then PATH."""
    for base in _search_roots():
        for folder in (base, base / "tools" / "ffmpeg"):
            if folder == base:
                hit = folder / f"{name}.exe"
                if hit.is_file():
                    return str(hit)
            elif folder.is_dir():
                hits = sorted(folder.glob(f"**/{name}.exe"))
                if hits:
                    return str(hits[0])
    found = shutil.which(name)
    if found:
        return found
    raise FileNotFoundError(f"{name}.exe was not found. Put it in the 'tools\\ffmpeg' folder.")


def models_dir() -> Path:
    for base in _search_roots():
        if (base / "models").is_dir():
            return base / "models"
    return data_dir() / "models"


@dataclass
class Settings:
    playout: str = ""                   # id of the playout tool, empty = not chosen yet
    tools: dict[str, dict] = field(default_factory=dict)        # connection settings per tool
    preserve: dict[str, bool] = field(default_factory=dict)     # "keep markers set by hand" per tool
    # RadioBOSS
    radioboss_dir: str = ""             # empty = detect automatically
    api_port: int = 0                   # 0 = read from RadioBOSS settings
    api_password_enc: str = ""          # protected with Windows DPAPI
    use_api_check: bool = True          # second opinion through readtag when reachable
    # library
    folders: list[str] = field(default_factory=list)
    include_known_tracks: bool = True
    exclude_words: list[str] = field(default_factory=lambda: [
        "jingle", "sweeper", "voicetracks", "voice tracks", "station id", "chart numbers",
        "stream archive", "promo", "advert"])
    min_duration_s: int = 60
    max_duration_s: int = 1200
    # what to write
    update_markers: dict[str, bool] = field(default_factory=lambda: {k: True for k in AUTO_KEYS})
    replace_automatic: bool = True
    min_change_ms: int = 150
    high_confidence: float = 0.75
    medium_confidence: float = 0.50
    apply_medium: bool = True
    # reliability
    tolerance_ms: int = 1
    write_retries: int = 3
    retry_delay_s: float = 1.0
    analysis_retries: int = 1
    analysis_timeout_s: int = 420
    final_audit: bool = True
    # performance
    workers: int = 3
    use_gpu: bool = True
    shows_source: str = ""              # where new episodes arrive, empty = the Downloads folder
    shows_folder: str = ""              # where prepared episodes are kept for RadioBOSS, empty = Music
    shows_watch: bool = True            # prepare new episodes without being asked
    shows_audd: bool = False            # ask AudD about unknown songs; the key is tool_secret("audd", "key")
    shows_audd_limit: int = 900         # requests in any 31 days; the smallest plan includes 1,000 a month
    shows_pause: bool = True            # rotation and ads stop while a show is on
    resume_on_start: bool = False
    # musical preferences
    trim_long_outros: bool = False
    max_overlap_s: float = 10.0

    @classmethod
    def load(cls, path: Path | None = None) -> "Settings":
        path = path or settings_path()
        s = cls()
        if path.is_file():
            try:
                raw = json.loads(path.read_text("utf-8"))
            except (OSError, ValueError):
                # keep the unreadable file for inspection rather than overwriting it
                try:
                    path.replace(path.with_suffix(".unreadable.json"))
                except OSError:
                    pass
                return s
            known = {f.name for f in fields(cls)}
            for k, v in raw.items():
                if k in known and isinstance(v, type(getattr(s, k))) or \
                        k in known and isinstance(getattr(s, k), float) and isinstance(v, int):
                    setattr(s, k, v)
            if "playout" not in raw:        # written by version 1.0, which knew RadioBOSS only
                s.playout = "radioboss"
                s.preserve = {"radioboss": bool(raw.get("preserve_manual", True))}
            s.update_markers = {k: bool(s.update_markers.get(k, True)) for k in AUTO_KEYS}
        return s

    _lock = threading.Lock()

    def save(self, path: Path | None = None) -> None:
        path = path or settings_path()
        with Settings._lock:
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(asdict(self), indent=2), "utf-8")
            tmp.replace(path)

    def enabled_markers(self) -> list[str]:
        return [k for k in AUTO_KEYS if self.update_markers.get(k)]

    @property
    def preserve_manual(self) -> bool:
        return self.preserve.get(self.playout or "radioboss", True)

    @preserve_manual.setter
    def preserve_manual(self, on: bool) -> None:
        self.preserve[self.playout or "radioboss"] = on

    def tool_option(self, tool: str, key: str) -> str:
        return str(self.tools.get(tool, {}).get(key, ""))

    def set_tool_option(self, tool: str, key: str, value: str) -> None:
        self.tools.setdefault(tool, {})[key] = value

    def tool_secret(self, tool: str, key: str) -> str:
        value = self.tool_option(tool, key + "_enc")
        return _dpapi(value, protect=False) if value else ""

    def set_tool_secret(self, tool: str, key: str, value: str) -> None:
        self.set_tool_option(tool, key + "_enc", _dpapi(value, protect=True) if value else "")

    def without_secrets(self) -> dict:
        d = asdict(self)
        del d["api_password_enc"]
        d["tools"] = {t: {k: v for k, v in o.items() if not k.endswith("_enc")} for t, o in self.tools.items()}
        return d

    @property
    def api_password(self) -> str:
        return _dpapi(self.api_password_enc, protect=False) if self.api_password_enc else ""

    @api_password.setter
    def api_password(self, value: str) -> None:
        self.api_password_enc = _dpapi(value, protect=True) if value else ""


def settings_path() -> Path:
    return data_dir() / "settings.json"


class _Blob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _dpapi(value: str, protect: bool) -> str:
    """Encrypt/decrypt for the current Windows user.  Returns '' if it cannot be decrypted."""
    data = value.encode("utf-8") if protect else base64.b64decode(value)
    buf = ctypes.create_string_buffer(data, len(data))
    src, dst = _Blob(len(data), buf), _Blob()
    crypt = ctypes.windll.crypt32
    fn = crypt.CryptProtectData if protect else crypt.CryptUnprotectData
    if not fn(ctypes.byref(src), None, None, None, None, 0, ctypes.byref(dst)):
        if protect:
            raise OSError("Windows could not protect the password")
        return ""
    try:
        out = ctypes.string_at(dst.pbData, dst.cbData)
    finally:
        kernel = ctypes.windll.kernel32
        kernel.LocalFree.argtypes = [ctypes.c_void_p]
        kernel.LocalFree(ctypes.cast(dst.pbData, ctypes.c_void_p))
    return base64.b64encode(out).decode("ascii") if protect else out.decode("utf-8")
