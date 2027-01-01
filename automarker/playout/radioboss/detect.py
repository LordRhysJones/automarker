"""Find RadioBOSS installations and read the settings that matter for markers."""
from __future__ import annotations

import configparser
import os
import re
import winreg
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import psutil

STORAGE_LABELS = {
    "aiSQLite": "Database (SQLite)",
    "aiMySQL": "Database (MySQL)",
    "aiTag": "Tag (APEv2, inside the audio files)",
    "aiFile": "File (.rbdata)",
}


@dataclass
class Installation:
    directory: Path
    version: str = ""
    settings_dir: Optional[Path] = None
    storage: str = "aiSQLite"
    dedicated_db: bool = False
    api_enabled: bool = False
    api_port: int = 9000
    api_localhost_only: bool = False

    @property
    def storage_label(self) -> str:
        return STORAGE_LABELS.get(self.storage, self.storage)

    @property
    def database(self) -> Optional[Path]:
        if self.storage != "aiSQLite" or self.settings_dir is None:
            return None
        base = self.settings_dir if self.dedicated_db else self.settings_dir.parent
        return base / "tracks.db"

    def running_pid(self) -> Optional[int]:
        target = os.path.normcase(str(self.directory / "radioboss.exe"))
        for proc in psutil.process_iter(["name", "exe"]):
            try:
                if (proc.info["name"] or "").lower() == "radioboss.exe" and \
                        os.path.normcase(proc.info["exe"] or target) == target:
                    return proc.pid
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        return None


def parse_settings(path: Path) -> dict[str, str]:
    """Top-level values of RadioBOSS's Delphi-style settings files."""
    out: dict[str, str] = {}
    try:
        text = path.read_text("utf-8", errors="replace")
    except OSError:
        return out
    for line in text.splitlines():
        m = re.match(r"^  (\w[\w.]*) = (.*)$", line)
        if m:
            out[m.group(1)] = m.group(2).strip().strip("'")
    return out


def _registry_entries():
    roots = ((winreg.HKEY_LOCAL_MACHINE, winreg.KEY_WOW64_64KEY),
             (winreg.HKEY_LOCAL_MACHINE, winreg.KEY_WOW64_32KEY),
             (winreg.HKEY_CURRENT_USER, 0))
    base = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"
    for hive, flag in roots:
        try:
            root = winreg.OpenKey(hive, base, 0, winreg.KEY_READ | flag)
        except OSError:
            continue
        with root:
            for i in range(winreg.QueryInfoKey(root)[0]):
                try:
                    with winreg.OpenKey(root, winreg.EnumKey(root, i)) as key:
                        name = winreg.QueryValueEx(key, "DisplayName")[0]
                        if not str(name).lower().startswith("radioboss"):
                            continue
                        loc = winreg.QueryValueEx(key, "InstallLocation")[0]
                        ver = winreg.QueryValueEx(key, "DisplayVersion")[0]
                        yield Path(loc), str(ver)
                except OSError:
                    continue


def load_installation(directory: Path, version: str = "") -> Installation:
    inst = Installation(Path(directory), version)
    roaming = Path(os.environ.get("APPDATA", "")) / "djsoft.net"
    cp = configparser.ConfigParser()
    uid = ""
    try:
        cp.read(inst.directory / "uid.ini", "utf-8-sig")
        uid = cp.get("Settings", "uid", fallback="")
    except configparser.Error:
        pass
    if uid and (roaming / f"RadioBOSS_{uid}").is_dir():
        inst.settings_dir = roaming / f"RadioBOSS_{uid}"
    elif roaming.is_dir():
        candidates = [p for p in roaming.glob("RadioBOSS_*") if p.is_dir()]
        if len(candidates) == 1:        # several and no uid: refuse to guess
            inst.settings_dir = candidates[0]
    if inst.settings_dir:
        system = parse_settings(inst.settings_dir / "system.ini")
        player = parse_settings(inst.settings_dir / "player.ini")
        inst.storage = system.get("AdditionalInfoStorage", "aiSQLite")
        inst.dedicated_db = system.get("SQLitePathDedicated", "False") == "True"
        inst.api_enabled = player.get("RemoteEnable", "False") == "True"
        inst.api_localhost_only = player.get("RemoteLocalhostOnly", "False") == "True"
        try:
            inst.api_port = int(player.get("RemotePort", "9000"))
        except ValueError:
            pass
    return inst


def detect_installations(manual_dir: str = "") -> list[Installation]:
    if manual_dir:
        d = Path(manual_dir)
        ver = next((v for p, v in _registry_entries()
                    if os.path.normcase(str(p)).rstrip("\\") == os.path.normcase(str(d)).rstrip("\\")), "")
        return [load_installation(d, ver)] if (d / "radioboss.exe").is_file() else []
    found: dict[str, Installation] = {}
    for path, ver in _registry_entries():
        if (path / "radioboss.exe").is_file():
            found.setdefault(os.path.normcase(str(path)).rstrip("\\"), load_installation(path, ver))
    return list(found.values())
