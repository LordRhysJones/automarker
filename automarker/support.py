"""Text for a bug report: everything needed to find a problem with a playout tool, without passwords."""
from __future__ import annotations

import os
import platform
import re

from . import APP_NAME, __version__
from .db import Database
from .playout.base import PlayoutService


def report(service: PlayoutService, db: Database) -> str:
    info = service.info
    lines = [f"{APP_NAME} {__version__}, Windows {platform.version()}", f"Playout software: {info.name} ({info.id})",
             f"State: {service.state.value}: {service.message}", "", "Checks"]
    lines += [f"- {d.name}: {({True: 'OK', False: 'PROBLEM', None: 'info'})[d.ok]}: {d.detail}" for d in service.diagnostics]
    lines += ["", "Cue points as the program stores them"]
    try:
        lines += [f"- {s}" for s in service.samples()] or ["- none"]
    except Exception as e:      # a broken connection is the very thing being reported
        lines.append(f"- could not be read: {e}")
    lines += ["", "Latest writes"]
    lines += [f"- {r['at']} {r['marker']}: {r['previous']} -> {r['intended']}, read back {r['verified']} "
              f"({r['status']}) {r['error'] or ''}".rstrip() for r in
              db.all("SELECT * FROM marker_log WHERE status IN ('verified','failed','restored') ORDER BY id DESC LIMIT 12")]
    lines += ["", "Latest problems"]
    lines += [f"- {r['at']} {r['message']}" for r in
              db.all("SELECT * FROM events WHERE level <> 'info' ORDER BY id DESC LIMIT 15")]
    # people post this in public: folders must not give away the Windows user name
    home = re.escape(os.path.expanduser("~")).replace(r"\\", r"[\\/]+")
    return re.sub(home, lambda _m: "%USERPROFILE%", "\n".join(lines), flags=re.IGNORECASE)
