"""The scheduler code against a stand-in that answers like RadioBOSS 7.2.5 did when it was tried by hand: it gives new
events an Id of its own, changes some attributes by itself and counts days from Sunday.
"""
import threading
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from automarker.playout.radioboss.api import RadioBossApi
from automarker.playout.radioboss.schedule import GROUP, OWN_GROUP, TEMPLATE, Event, Scheduler, ScheduleError, Slot, day_mask, \
    plan, sync


class StandIn:
    """Answers like the manual says.  `fault` makes it misbehave."""
    def __init__(self):
        self.items: list[dict] = []
        self.on, self.fault, self.ran, self.countdown = True, "", [], 1000
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                q = {k: v[0] for k, v in urllib.parse.parse_qs(
                    urllib.parse.urlsplit(self.path).query, keep_blank_values=True).items()}
                if q.pop("pass", "") != "test":
                    self.send_error(401)
                    return
                data = outer.answer(q).encode()
                self.send_response(200)
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *_):
                pass
        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def answer(self, q: dict) -> str:
        if q["action"] != "schedule":
            return "Unknown"
        kind = q["type"]
        if kind == "list":
            self.countdown -= 1
            root = ET.Element("Events")
            for i in self.items:
                ET.SubElement(root, "item", {**i, "IntTimeToStart": str(self.countdown),
                                         "NextRunStr": str(self.countdown), "ItemImageIndex": "2"})
            return ET.tostring(root, encoding="unicode")
        if kind == "state":
            return "on" if self.on else "off"
        if kind == "run":
            self.ran.append(q["id"])
            return "OK"
        if self.fault == "refuse":
            return "Access denied"
        if self.fault == "ignore":
            return "OK"
        if kind == "delete":
            self.items = [i for i in self.items if i["Id"] != q["id"]]
        else:
            new = dict(ET.fromstring(q["event"]).attrib)
            if self.fault == "alter":
                new["Days"] = "1000000"
            if self.fault == "disturb":
                self.items[0]["FileName"] = "something else"
            if kind == "add":
                self.items.append({**new, "Id": f"GIVEN{len(self.items)}"})
            else:
                self.items = [{**new, "Id": q["id"]} if i["Id"] == q["id"] else i for i in self.items]
        return "OK"


def item(i, **more):
    return {**TEMPLATE, "Id": i, "Time": "2026-12-01 00:00:00", "DelTaskTime": "2026-12-01 00:00:00", **more}


@pytest.fixture
def rb(tmp_path):
    s = StandIn()
    s.items = [item("ROT", TaskName="", FileName="generate 247 rotation | \"-starttime=now\" \"-startday=now\"", TimeType="1",
                    Hours="1" * 24, Minutes="59", Seconds="50", GroupName=GROUP),
               item("ADS", TaskName="Ads & more <x>", FileName="generate ads", TimeType="1", Hours="1" * 24, Minutes="27",
                    Seconds="50", GroupName=GROUP),
               item("LIB", TaskName="LibraryUpdate-main", FileName="makelibrary main", Time="2026-12-01 03:00:00")]
    s.scheduler = Scheduler(RadioBossApi(s.server.server_port, "test"), tmp_path / "backups")
    yield s
    s.server.shutdown()
    s.server.server_close()


def test_list_shows_what_radioboss_has(rb):
    rot, ads, lib = rb.scheduler.events()
    assert '"-starttime=now"' in rot.what and rot.time_text == "Hours 0-23, minute 59, second 50"
    assert ads.name == "Ads & more <x>"
    assert (lib.time_text, lib.days_text, lib.simple) == ("03:00:00", "Every day", True)
    assert rb.scheduler.running()


def test_update_changes_one_attribute_and_keeps_a_copy(rb, tmp_path):
    before = [dict(i) for i in rb.items]
    ads = rb.scheduler.events()[1]
    rb.scheduler.update(ads, EnabledEvent="False")
    assert rb.items[1].pop("EnabledEvent") == "False" and before[1].pop("EnabledEvent") == "True"
    assert all(Event(was).same(Event(now)) for was, now in zip(before, rb.items))
    saved = list((tmp_path / "backups").iterdir())
    assert len(saved) == 1 and "Ads &amp; more" in saved[0].read_text("utf-8")


def test_add_and_delete(rb):
    e = rb.scheduler.add(TaskName="Ünïcode & co", FileName=r"C:\Shows\A & B.m3u8", Time="2027-01-02 20:00:00", Days="0000001")
    assert e.id == "GIVEN3" and e.days_text == "Sat" and e.time_text == "20:00:00"
    rb.scheduler.delete(e)
    assert [i["Id"] for i in rb.items] == ["ROT", "ADS", "LIB"]


@pytest.mark.parametrize("fault, text", [("refuse", "Access denied"), ("ignore", "not in its schedule"),
                                         ("alter", "something else than intended"), ("disturb", "Another event changed")])
def test_failures_are_reported(rb, fault, text):
    rb.fault = fault
    with pytest.raises(ScheduleError, match=text):
        rb.scheduler.add(TaskName="x", FileName="y", Days="0100000")


def test_ignored_update_and_delete_are_noticed(rb):
    lib = rb.scheduler.events()[2]
    rb.fault = "ignore"
    with pytest.raises(ScheduleError, match="something else than intended"):
        rb.scheduler.update(lib, TaskName="new")
    with pytest.raises(ScheduleError, match="still there"):
        rb.scheduler.delete(lib)


def test_event_changed_in_radioboss_is_not_overwritten(rb):
    lib = rb.scheduler.events()[2]
    rb.items[2]["Time"] = "2026-12-01 04:00:00"
    with pytest.raises(ScheduleError, match="in the meantime"):
        rb.scheduler.update(lib, TaskName="new")
    assert rb.items[2]["TaskName"] == "LibraryUpdate-main"


def test_wrong_password_stays_secret(rb, tmp_path):
    with pytest.raises(ScheduleError) as e:
        Scheduler(RadioBossApi(rb.server.server_port, "s3cret"), tmp_path).events()
    assert "401" in str(e.value) and "s3cret" not in str(e.value)


def test_restore_a_saved_schedule_once(rb, tmp_path):
    _, ads, lib = rb.scheduler.events()
    rb.scheduler.delete(ads)
    rb.scheduler.update(lib, TaskName="renamed")
    first = sorted((tmp_path / "backups").iterdir())[0]
    missing, different = rb.scheduler.compare(first)
    assert [e.id for e in missing] == ["ADS"] and [e.id for e in different] == ["LIB"]
    assert rb.scheduler.restore(first) == 2
    assert {i["TaskName"] for i in rb.items} == {"", "Ads & more <x>", "LibraryUpdate-main"}
    assert rb.scheduler.restore(first) == 0 and len(rb.items) == 3


def test_days_are_counted_from_sunday():
    """Seen in RadioBOSS 7.2.5: an event with Days=0000001 is next run on a Saturday, 1000000 on a Sunday."""
    assert day_mask("0000010") == "0000001" and day_mask("0000001") == "1000000"
    for i in range(7):
        days = "".join("1" if k == i else "0" for k in range(7))
        assert Event({"UseDaysOfWeek": "True", "Days": day_mask(days)}).days == days


def by_name(slots, pause=True):
    """Days from Monday, as in AutoMarker."""
    return {e["TaskName"]: {**e, "Days": e["Days"][1:] + e["Days"][0]} for e in plan(slots, pause)}


def test_plan_pauses_before_and_resumes_at_the_end():
    p = by_name([Slot("Club Night", "c.m3u8", "0000110", 20 * 3600, 120, True)])
    assert (p["Club Night: show"]["clock"], p["Club Night: show"]["Imm"]) == ("20:00:00", "True")
    # the rotation runs at 59:50, so the pause begins before it and ends before it
    assert p["Club Night: pause rotation"]["clock"] == "19:59:40"
    assert p["Club Night: resume rotation"]["clock"] == "21:59:40"
    assert {e["Days"] for e in p.values()} == {"0000110"}
    assert p["Club Night: pause rotation"]["FileName"] == f"disablegroup {GROUP}"
    assert list(by_name([Slot("Club Night", "c", "0000110", 72000, 120, True)], False)) == ["Club Night: show"]


def test_plan_over_midnight():
    p = by_name([Slot("Late", "l", "0000001", 23 * 3600, 120, False), Slot("Early", "e", "1000000", 0, 60, False)], True)
    assert p["Early: pause rotation"]["clock"] == "23:59:40" and p["Early: pause rotation"]["Days"] == "0000001"
    # Late ends on Monday at 1:00
    assert p["Late: resume rotation"]["clock"] == "00:59:40" and p["Late: resume rotation"]["Days"] == "1000000"


def test_plan_shows_in_a_row_resume_once():
    a, b = Slot("A", "a", "0000110", 20 * 3600, 60, False), Slot("B", "b", "0000010", 21 * 3600, 60, False)
    p = by_name([a, b])
    assert p["A: resume rotation"]["Days"] == "0000100"        # on Saturday B follows
    assert p["B: resume rotation"]["Days"] == "0000010"


def test_sync_touches_only_its_own_events(rb):
    others = [dict(i) for i in rb.items]
    s = Slot("Club", r"C:\Shows\Club.m3u8", "0000100", 72000, 60, False)
    assert sync(rb.scheduler, [s], True) == (3, 0, 0)
    assert sync(rb.scheduler, [s], True) == (0, 0, 0)
    later = Slot("Club", s.playlist, s.days, 75600, 60, False)
    assert sync(rb.scheduler, [later], True) == (0, 3, 0)
    assert {i["Time"][11:] for i in rb.items if i["GroupName"] == OWN_GROUP} == {"21:00:00", "20:59:40", "21:59:40"}
    assert all(i["Time"][:10] == f"{datetime.now():%Y-%m-%d}" for i in rb.items if i["GroupName"] == OWN_GROUP)
    assert sync(rb.scheduler, [], True) == (0, 0, 3)
    for was, now in zip(others, rb.items):
        was.pop("IntTimeToStart", None), now.pop("IntTimeToStart", None)
    assert others == rb.items
