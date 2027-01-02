"""Looks after all shows: fetches new episodes by itself and makes sure the rotation comes back after a show."""
from __future__ import annotations

import threading
import time
from dataclasses import fields
from datetime import datetime
from typing import Callable, Optional

from ..config import Settings, data_dir
from ..db import Database
from ..playout.radioboss.schedule import GROUP, LEAD_S, WEEK, Scheduler, Slot
from .episodes import Episode, EpisodeError, Show, ShowBook, audd_for, find_episodes, prepare, source_folder, songs, summary, \
    target_folder
from .match import Library

RESULT = ("playlist", "episode", "label", "prepared", "parts", "folders", "warning")
RETRY_S = 1800
LATE_S = 3600           # wait this long for the remaining parts
OVERDUE_S = 120         # the rotation should have come back by then
FORGET_S = 12 * 3600    # longer ago: somebody switched it off on purpose


def slots(shows: list[Show]) -> list[Slot]:
    return [Slot(s.name, s.playlist, s.days, s.start_s, s.minutes, s.cut_in) for s in shows
            if s.scheduled and s.playlist and "1" in s.days]


def last_end(slots_: list[Slot], now: datetime) -> Optional[float]:
    """Seconds since the last show ended; 0 while one is on, None without shows."""
    moment = now.weekday() * 86400 + now.hour * 3600 + now.minute * 60 + now.second
    ago = []
    for s in slots_:
        for d in range(7):
            if s.days[d] == "1":
                since = (moment - (d * 86400 + s.start_s - LEAD_S)) % WEEK
                ago.append(max(0, since - s.minutes * 60 + LEAD_S))
    return min(ago, default=None)


class Keeper:
    def __init__(self, settings: Settings, event: Callable[[str, str], None] = lambda text, level: None):
        self.settings, self.event = settings, event
        self.book = ShowBook()
        self.stop = threading.Event()
        self.lock = threading.Lock()                # one episode at a time
        self.failed: dict[str, tuple[str, float]] = {}      # show -> episode that could not be prepared, and when
        self.problems: dict[str, str] = {}          # show -> what is wrong now
        self.resumed = 0.0
        self.halfway = False                        # some events were switched on, then RadioBOSS stopped answering

    def newest(self, show: Show) -> Optional[Episode]:
        found = find_episodes(show, source_folder(self.settings), target_folder(self.settings))
        return found[0] if found else None

    def fetch(self, show: Show, ep: Episode, db: Database, progress: Callable[[str], None] = lambda t: None) -> Show:
        with self.lock:
            new = prepare(show, ep, self.settings, Library(songs(db)), progress, self.stop.is_set,
                          audd_for(self.settings))
            with self.book.lock:        # the user may have changed name or times in the meantime
                current = self.book.get(show.id)
                if current is None:
                    raise EpisodeError("The show was deleted in the meantime")
                for name in RESULT:
                    setattr(current, name, getattr(new, name))
                self.book.save()
        self.event(f"{current.name}: “{current.label}” is ready ({summary(current) or 'no track list'})", "info")
        if current.warning:
            self.event(f"{current.name}: {current.warning}", "warning")
        return current

    def due(self, show: Show) -> Optional[Episode]:
        """A complete new episode."""
        ep = self.newest(show)
        if ep is None or ep.key == show.episode or not ep.ready:
            return None
        if not ep.archive and len(ep.files) < len(show.parts) and time.time() - ep.newest < LATE_S:
            return None
        key, at = self.failed.get(show.id, ("", 0.0))
        return None if key == ep.key and time.monotonic() - at < RETRY_S else ep

    def fetch_new(self, db: Database, progress: Callable[[str, str], None] = lambda show_id, text: None) -> list[Show]:
        done = []
        for show in list(self.book.shows):
            if self.stop.is_set():
                break
            key = ""
            try:
                ep = self.due(show)
                if ep is not None:
                    key = ep.key
                    done.append(self.fetch(show, ep, db, lambda text, i=show.id: progress(i, text)))
                    self.failed.pop(show.id, None)
                if show.id not in self.failed:
                    self.problems.pop(show.id, None)
            except (EpisodeError, OSError) as e:
                if self.stop.is_set():
                    break
                if key:
                    self.failed[show.id] = key, time.monotonic()
                if self.problems.get(show.id) != str(e):        # not the same message every minute
                    self.problems[show.id] = str(e)
                    self.event(f"{show.name}: {e}", "error")
            progress(show.id, "")
        return done

    def resume(self, scheduler: Scheduler, now: Optional[datetime] = None) -> int:
        """If RadioBOSS was off when a show ended, its "resume" event never ran.  Returns how many were switched on."""
        ago = last_end(slots(self.book.shows), now or datetime.now())
        if not self.settings.shows_pause or ago is None or not OVERDUE_S <= ago <= FORGET_S:
            return 0
        if self.resumed and time.monotonic() - self.resumed < ago:
            return 0        # once after each show: whoever switches it off later means it
        paused = [e for e in scheduler.events() if e.group == GROUP]
        if not self.halfway and any(e.enabled for e in paused):
            paused = []
        self.halfway = bool(paused)
        off = [e for e in paused if not e.enabled]
        for e in off:
            scheduler.update(e, EnabledEvent="True")
        self.halfway, self.resumed = False, time.monotonic()
        if off:
            self.event(f"The rotation was still paused after a show, so {len(off)} events were switched on again",
                       "warning")
        return len(off)


def backups():
    return data_dir() / "schedule-backups"


__all__ = ["Keeper", "RESULT", "backups", "last_end", "slots"]
