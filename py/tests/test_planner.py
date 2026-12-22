"""Tests for singine calendar plan: a topic for each work block of a day, kept only when accepted."""

import json
import tempfile
import unittest
import xml.etree.ElementTree as ET
from datetime import date
from pathlib import Path
from unittest.mock import patch

from singine import google_calendar as gc, message, planner, topicspace
from singine import timespace as ts
from singine.message import Refused

SATURDAY = date(2026, 12, 26)
CSV = """Event,Calendar,RRULE,First start (Asia/Tehran),End,Event ID
Planning: week plan,me,FREQ=WEEKLY;BYDAY=SA,2026-12-19T09:30,10:00,a
Singine: deep build,me,FREQ=WEEKLY;BYDAY=SA,2026-12-19T10:00,11:30,b
Singine: deep build (cont.),me,FREQ=WEEKLY;BYDAY=SA,2026-12-19T11:45,12:30,c
silkpage: build,me,FREQ=WEEKLY;BYDAY=SA,2026-12-19T13:30,15:30,d
Gym,me,FREQ=DAILY;INTERVAL=2,2026-12-20T18:00,19:30,e
Dentist: check,me,,2026-12-26T16:00,16:30,f
"""


class Planner(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        for p in (patch.dict(message.HOMES, {"singine": self.folder / "home"}),
                  patch.dict("os.environ", {"SINGINE_GOOGLE_CALENDAR_TOKEN": str(self.folder / "token.json")}),
                  patch.object(ts, "today", lambda: date(2026, 12, 20)),
                  patch.object(ts, "local", lambda at, zone: at)):
            p.start()
            self.addCleanup(p.stop)
        (self.folder / "events.csv").write_text(CSV)
        ts.take_in([self.folder / "events.csv"])
        self.space = topicspace.Space(self.folder / "data")
        self.strength = {}
        self.ids = {name: self.topic(name, stream, strength) for name, stream, strength in (
            ("Old", "People", 2), ("Page", "Silkpage", 1), ("New", "People", 2), ("Parked", "singine", 0))}

    def topic(self, name, stream, strength, recurrence=""):
        tid = self.space.add(name, stream, "self", recurrence).get("id")
        self.strength[tid] = strength
        return tid

    def engine(self):
        doc = ET.Element("topics")
        for i, (tid, strength) in enumerate(self.strength.items()):
            ET.SubElement(doc, "topic", id=tid, strength=str(strength), next="yes" if not i else "no")
        return doc

    def plan(self, d=SATURDAY):
        return planner.plan(self.space, d, self.engine)

    def titles(self, d=SATURDAY):
        return {b.get("id"): b.get("title") for b in self.plan(d).findall("block")}

    def whens(self, name):
        return self.space.load(self.ids[name]).findall("when")

    def test_next_saturday(self):
        self.assertEqual(planner.saturday_ahead(), SATURDAY)
        with patch.object(ts, "today", lambda: SATURDAY):
            self.assertEqual(planner.saturday_ahead(), SATURDAY)
        with self.assertRaises(Refused):
            planner.check_day("2026-12-19")

    def test_blocks_are_the_work_of_the_day(self):
        self.assertEqual([(b["id"], b["stream"], len(b["parts"])) for b in planner.blocks(SATURDAY)],
                         [("10:00", "Singine", 2), ("13:30", "silkpage", 1)])
        self.assertEqual(planner.blocks(date(2026, 12, 27)), [])

    def test_own_stream_first_then_next_in_line_and_parked_waits(self):
        self.assertEqual(self.titles(), {"10:00": "Old", "13:30": "Page"})
        self.assertEqual([len(self.whens(n)) for n in self.ids], [0, 0, 0, 0])      # a proposal keeps nothing

    def test_a_topic_you_put_on_the_day_comes_first(self):
        ts.put(self.space, self.ids["New"], "day", "2026-12-26")
        self.assertEqual(self.titles()["10:00"], "New")
        ts.put(self.space, self.ids["Parked"], "week", "2026-12-28")
        self.assertEqual(self.titles()["10:00"], "Parked")

    def test_daily_and_not_yet_due_do_not_fill(self):
        for tid in list(self.strength):
            self.strength[tid] = 0
        daily = self.topic("Daily", "Inbox", 2, "daily")
        later = self.topic("Later", "singine", 2)
        doc = self.space.load(later)
        doc.set("due", "2027-01-20")
        self.space.save(doc)
        self.assertEqual(set(self.titles().values()), {""})
        doc = self.space.load(daily)
        doc.find("stream").text = "Singine"
        self.space.save(doc)
        self.assertEqual(self.titles()["10:00"], "Daily")

    def test_accept_replace_and_empty(self):
        self.assertEqual(planner.accept(self.space, SATURDAY, {"10:00": self.ids["Old"], "13:30": ""}), 1)
        self.assertEqual(len(self.whens("Old")), 2)                                 # the block and its (cont.)
        self.assertEqual(self.plan().get("accepted"), "yes")
        self.assertEqual(self.titles(), {"10:00": "Old", "13:30": ""})              # what you left empty stays empty
        ts.put(self.space, self.ids["Old"], "day", "2026-12-26")
        planner.accept(self.space, SATURDAY, {"10:00": self.ids["New"]})
        self.assertEqual([w.get("plan") for w in self.whens("Old")], [None])        # your own date is not the plan's
        self.assertEqual(len(self.whens("New")), 2)
        planner.accept(self.space, SATURDAY, {})
        self.assertEqual(self.plan().get("accepted"), "no")

    def test_one_topic_in_two_blocks(self):
        planner.accept(self.space, SATURDAY, {"10:00": self.ids["Old"], "13:30": self.ids["Old"]})
        self.assertEqual(self.titles(), {"10:00": "Old", "13:30": "Old"})
        self.assertEqual(len({w.get("id") for w in self.whens("Old")}), 3)

    def test_refused_before_anything_is_written(self):
        done = self.space.load(self.ids["New"])
        done.set("status", "Done")
        self.space.save(done)
        for bad, error in (({"10:00": self.ids["Old"], "13:30": "0" * 16}, KeyError), ({"11:00": self.ids["Old"]}, Refused),
                           ({"10:00": self.ids["Old"], "13:30": self.ids["New"]}, Refused)):
            with self.assertRaises(error):
                planner.accept(self.space, SATURDAY, bad)
            self.assertEqual(self.whens("Old"), [])

    def test_from_the_page_to_google(self):
        gc.WAKE.clear()
        done = ts.asked(self.space, json.dumps({"plan": "1405-10-05", "block-10:00": self.ids["Old"]}).encode())
        self.assertEqual((done.get("date"), done.get("blocks")), ("2026-12-26", "1"))
        self.assertTrue(gc.WAKE.is_set())                                           # the service looks at once
        events = sorted(gc.wanted(self.space.all()).values(), key=lambda e: e["start"]["dateTime"])
        self.assertEqual([(e["start"]["dateTime"][:16], e["end"]["dateTime"][11:16]) for e in events],
                         [("2026-12-26T10:00", "11:30"), ("2026-12-26T11:45", "12:30")])
        same = json.loads(json.dumps(events[0]))
        moment = gc.moment(same["start"]).astimezone(gc.timespace.timezone.utc)
        same["start"] = {"dateTime": moment.strftime("%Y-%m-%dT%H:%M:%SZ"), "timeZone": "Europe/London"}
        self.assertFalse(gc.differs(same, events[0]))                               # the same moment in another zone
        same["start"]["dateTime"] = "2026-12-26T01:00:00Z"
        self.assertTrue(gc.differs(same, events[0]))
        self.assertIn("10:00 to 11:30", ts.label(self.whens("Old")[0]))
        self.assertEqual(ts.Circle(self.space).day(SATURDAY).find(".//topic").get("start"), "10:00")


if __name__ == "__main__":
    unittest.main()
