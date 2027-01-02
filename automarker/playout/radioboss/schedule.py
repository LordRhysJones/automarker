"""The RadioBOSS scheduler, read and changed through the Remote API.

An event is an `<item .../>` with about fifty attributes.  AutoMarker always sends back every attribute it received and
changes only the ones it means to, keeps a copy of the whole schedule before each change, and reads the schedule again
afterwards: a change counts only if the event then looks as intended and no other event changed.
"""
from __future__ import annotations

import random
import string
import threading
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Iterable, Optional

from .api import ApiError, RadioBossApi

DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
# RadioBOSS keeps these up to date itself (seen with version 7.2.5)
LIVE = {"TimeToStart", "IntTimeToStart", "NextRunStr", "WasStartedLast", "ManualStart", "ItemDuration",
        "ItemDurationTS", "ItemImageIndex"}
GROUP = "Paused during shows"       # events in this group stop while a show is on
OWN_GROUP = "AutoMarker shows"
# attributes and neutral values from the example in RadioBOSS's API manual
TEMPLATE = {
    "EnabledEvent": "True", "UseDate": "False", "EveryYear": "False", "Imm": "False", "Above": "False", "FileName": "",
    "MuteLev": "50", "DelPrev": "True", "DoNotRunIfStopped": "False", "bRepeat": "False", "nRepeatPer": "60",
    "DoNotMarkAsScheduled": "False", "nRepeat": "1", "RepeatLimit": "False", "Shuffle": "False",
    "PausePlaylist": "False", "UseWeeks": "False", "Enqueue": "False", "DelTaskAction": "0", "DelTaskUseDate": "False",
    "TaskName": "", "ClearMainPlaylist": "False", "UseDaysOfWeek": "True", "Hours": "0" * 24, "Minutes": "0",
    "Seconds": "0", "TimeType": "0", "TaskNameAsTitle": "False", 
    "FontColor": "-16777208", "BackColor": "-16777211", "GroupName": "", "DTMFOn": "False", "DTMFString": "",
    "DTMFOnly": "False", "DTMFExitOn": "False", "DTMFExitString": "", "MaxTimeWaitOn": "False", "MaxTimeWaitSec": "0",
    "MaxTimeWaitAction": "0", "UseFillers": "False", "FillersSource": "", "FillersRecurse": "True",
    "FillerMaxAmount": "120", "Id": "", "Days": "1111111", "Weeks": "00000", "Time": "", "DelTaskTime": ""}


class ScheduleError(Exception):
    pass


def day_mask(days: str) -> str:
    """RadioBOSS counts from Sunday, AutoMarker from Monday."""
    return days[6] + days[:6]


@dataclass
class Event:
    attrs: dict[str, str] = field(default_factory=dict)

    def get(self, key: str) -> str:
        return self.attrs.get(key, "")

    @property
    def id(self) -> str:
        return self.get("Id")

    @property
    def enabled(self) -> bool:
        return self.get("EnabledEvent") == "True"

    @property
    def name(self) -> str:
        return self.get("TaskName")

    @property
    def what(self) -> str:
        return self.get("FileName")

    @property
    def group(self) -> str:
        return self.get("GroupName")

    @property
    def days(self) -> str:
        """Seven characters, Monday first; empty if the event does not go by days."""
        d = self.get("Days")
        return d[1:] + d[0] if self.get("UseDaysOfWeek") == "True" and len(d) == 7 else ""

    @property
    def days_text(self) -> str:
        if not self.days:
            return self.get("Time")[:10]
        if self.days == "1111111":
            return "Every day"
        return " ".join(d for d, on in zip(DAYS, self.days) if on == "1")

    @property
    def simple(self) -> bool:
        """Runs at one time of day, the only kind whose time can be edited here."""
        return self.get("TimeType") in ("", "0")

    @property
    def time_text(self) -> str:
        if self.simple:
            text = self.get("Time")[11:19]
        elif self.get("TimeType") != "1":
            return "Special (see RadioBOSS)"
        else:
            hours = [str(i) for i, on in enumerate(self.get("Hours")) if on == "1"]
            text = f"Hours {', '.join(hours) if len(hours) < 24 else '0-23'}, minute {self.get('Minutes')}"
            if self.get("Seconds") not in ("", "0"):
                text += f", second {self.get('Seconds')}"
        if self.get("bRepeat") == "True":
            text += f", then every {self.get('nRepeatPer')} min"
        return text

    def xml(self) -> str:
        return ET.tostring(ET.Element("item", self.attrs), encoding="unicode")

    def same(self, other: "Event") -> bool:
        return {k: v for k, v in self.attrs.items() if k not in LIVE} == \
            {k: v for k, v in other.attrs.items() if k not in LIVE}


def parse(text: str) -> list[Event]:
    try:
        root = ET.fromstring(text.lstrip("\ufeff").strip())
    except ET.ParseError:
        raise ScheduleError(f"RadioBOSS sent an unexpected answer: {text[:120]!r}") from None
    return [Event(dict(n.attrib)) for n in root.iter("item")]


class Scheduler:
    def __init__(self, api: RadioBossApi, backups: Path):
        self.api, self.backups = api, backups
        self._lock = threading.Lock()

    def _call(self, kind: str, **params: str) -> str:
        try:
            return self.api.schedule(kind, **params)
        except ApiError as e:
            raise ScheduleError(str(e)) from e

    def events(self) -> list[Event]:
        return parse(self._call("list"))

    def running(self) -> bool:
        return self._call("state").strip().lower() == "on"

    def _save(self, events: list[Event]) -> Path:
        self.backups.mkdir(parents=True, exist_ok=True)
        root = ET.Element("Events")
        for e in events:
            ET.SubElement(root, "item", e.attrs)
        p = self.backups / f"schedule-{datetime.now():%Y%m%d-%H%M%S-%f}.xml"
        ET.ElementTree(root).write(p, "utf-8", True)
        for old in sorted(self.backups.glob("schedule-*.xml"))[:-200]:
            old.unlink(missing_ok=True)
        return p

    def _change(self, kind: str, before: list[Event], **params: str) -> list[Event]:
        """One change, and the schedule after it.  Everything that was not meant to change must be as before."""
        self._save(before)
        answer = self._call(kind, **params).strip()
        if answer.upper() != "OK":
            raise ScheduleError(f"RadioBOSS refused the change: {answer[:200] or 'empty answer'}")
        after = self.events()
        target = params.get("id", "")
        now = {e.id: e for e in after}
        for e in before:
            if e.id != target and (e.id not in now or not now[e.id].same(e)):
                raise ScheduleError(f"Another event changed at the same moment: “{e.name or e.what}”. Check it in "
                                    f"RadioBOSS. The schedule from before is in {self.backups}")
        return after

    def _current(self, event: Event) -> tuple[list[Event], Event]:
        events = self.events()
        now = next((e for e in events if e.id == event.id), None)
        if now is None:
            raise ScheduleError("This event no longer exists in RadioBOSS")
        if not now.same(event):
            raise ScheduleError("This event was changed in RadioBOSS in the meantime. Nothing was overwritten")
        return events, now

    @staticmethod
    def _verify(e: Optional[Event], wanted: dict[str, str]) -> Event:
        if e is None:
            raise ScheduleError("RadioBOSS said OK, but the event is not in its schedule")
        wrong = [k for k, v in wanted.items() if k not in LIVE and k in e.attrs and e.attrs[k] != v]
        if wrong:
            raise ScheduleError("RadioBOSS stored something else than intended: " +
                                ", ".join(f"{k} is “{e.attrs[k]}” instead of “{wanted[k]}”" for k in wrong[:4]))
        return e

    def update(self, event: Event, **changes: str) -> Event:
        with self._lock:
            events, now = self._current(event)
            wanted = {**now.attrs, **changes}
            if wanted == now.attrs:
                return now
            after = self._change("update", events, id=event.id, event=Event(wanted).xml())
            return self._verify(next((e for e in after if e.id == event.id), None), wanted)

    def add(self, **attrs: str) -> Event:
        with self._lock:
            events = self.events()
            today = f"{datetime.now():%Y-%m-%d} 00:00:00"
            wanted = {**TEMPLATE, "Time": today, "DelTaskTime": today,
                      "Id": "".join(random.choices(string.ascii_uppercase, k=20)), **attrs}
            known = {e.id for e in events}
            after = self._change("add", events, event=Event(wanted).xml())
            new = [e for e in after if e.id not in known]
            if len(new) > 1:
                raise ScheduleError("Several events appeared at the same moment. Check the schedule in RadioBOSS")
            wanted.pop("Id")        # RadioBOSS may give it another one
            return self._verify(new[0] if new else None, wanted)

    def delete(self, event: Event) -> None:
        with self._lock:
            events, _ = self._current(event)
            if any(e.id == event.id for e in self._change("delete", events, id=event.id)):
                raise ScheduleError("RadioBOSS said OK, but the event is still there")

    def compare(self, saved: Path) -> tuple[list[Event], list[Event]]:
        """Events of a saved schedule that are missing now, and those that are different now."""
        try:
            old = parse(saved.read_text("utf-8"))
        except OSError as e:
            raise ScheduleError(f"The saved schedule cannot be read: {e.strerror}") from e
        now = {e.id: e for e in self.events()}

        def content(e: Event) -> tuple:     # RadioBOSS may have given a restored event another Id
            return tuple(sorted((k, v) for k, v in e.attrs.items() if k != "Id" and k not in LIVE))
        there = {content(e) for e in now.values()}
        return [e for e in old if e.id not in now and content(e) not in there], [e for e in old if e.id in now and not e.same(now[e.id])]

    def restore(self, saved: Path) -> int:
        """Brings back missing and changed events.  Events that were added since then stay."""
        missing, different = self.compare(saved)
        for e in missing:
            self.add(**{k: v for k, v in e.attrs.items() if k not in LIVE})
        now = {e.id: e for e in self.events()}
        for e in different:
            self.update(now[e.id], **{k: v for k, v in e.attrs.items() if k not in LIVE})
        return len(missing) + len(different)

    def run(self, event: Event) -> None:
        answer = self._call("run", id=event.id).strip()
        if answer.upper() != "OK":
            raise ScheduleError(f"RadioBOSS did not start the event: {answer[:200]}")


# -- shows ------------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Slot:
    """When a show is on."""
    name: str
    playlist: str
    days: str           # seven characters, Monday first
    start_s: int        # second of the day
    minutes: int
    cut_in: bool        # start exactly on time, or after the song that is playing


LEAD_S = 20             # the pause begins and ends this long before the show, because events often run seconds early
WEEK = 7 * 86400


def _at(days: str, second: int) -> tuple[str, str]:
    """Days and time of day of a moment that may fall on the day before or after."""
    shift, second = divmod(second, 86400)
    return "".join(days[(i - shift) % 7] for i in range(7)), \
        f"{second // 3600:02d}:{second // 60 % 60:02d}:{second % 60:02d}"


def plan(slots: Iterable[Slot], pause: bool) -> list[dict[str, str]]:
    """The events AutoMarker needs for these shows."""
    slots = list(slots)
    out = []

    def event(name: str, what: str, days: str, second: int, **more: str) -> None:
        mask, clock = _at(days, second)
        if "1" in mask:
            out.append({"TaskName": name, "FileName": what, "GroupName": OWN_GROUP, "Days": day_mask(mask),
                        "clock": clock, **more})

    def busy(moment: int, but: Slot) -> bool:
        """Another show is on, or about to start, at this second of the week."""
        for s in slots:
            for d in range(7):
                if s is not but and s.days[d] == "1":
                    if (moment - (d * 86400 + s.start_s - LEAD_S)) % WEEK < s.minutes * 60:
                        return True
        return False
    for s in slots:
        event(f"{s.name}: show", s.playlist, s.days, s.start_s, Imm=str(s.cut_in))
        if pause:
            event(f"{s.name}: pause rotation", f"disablegroup {GROUP}", s.days, s.start_s - LEAD_S)
            end = s.start_s + s.minutes * 60 - LEAD_S
            # shows that follow each other: only the last one starts the rotation again
            days = "".join("1" if on == "1" and not busy((d * 86400 + end) % WEEK, s) else "0"
                           for d, on in enumerate(s.days))
            event(f"{s.name}: resume rotation", f"enablegroup {GROUP}", days, end)
    return out


def sync(scheduler: Scheduler, slots: Iterable[Slot], pause: bool) -> tuple[int, int, int]:
    """Makes AutoMarker's own events match the shows.  Other events are never touched here."""
    wanted = {w["TaskName"]: w for w in plan(slots, pause)}
    added = changed = removed = 0
    mine = {e.name: e for e in scheduler.events() if e.group == OWN_GROUP}
    # first add and change, then remove: there is never a moment without the event that ends a pause
    for name, w in wanted.items():
        w = dict(w)
        clock = w.pop("clock")
        e = mine.get(name)
        if e is None:
            scheduler.add(Time=f"{datetime.now():%Y-%m-%d} {clock}", **w)
            added += 1
        else:
            w["Time"] = f"{e.get('Time')[:10] or f'{datetime.now():%Y-%m-%d}'} {clock}"
            w["EnabledEvent"] = "True"
            if any(e.get(k) != v for k, v in w.items()):
                scheduler.update(e, **w)
                changed += 1
    for name, e in mine.items():
        if name not in wanted:
            scheduler.delete(e)
            removed += 1
    return added, changed, removed
