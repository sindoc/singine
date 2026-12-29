"""Tests for singine calendar free: which days are meant, what counts as taken, and what is left."""

import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from singine import freetime as ft, google_calendar as gc, message
from singine import timespace as ts
from singine.message import Refused

TUESDAY = date(2026, 12, 29)
NOW = datetime(2026, 12, 29, 6, 2, tzinfo=timezone.utc)                     # 9:32 in Tehran
TEHRAN = ZoneInfo("Asia/Tehran")


def event(start, end, title="Dentist", **more):
    key = "dateTime" if "T" in start else "date"
    return {"summary": title, "status": "confirmed", "start": {key: start}, "end": {key: end}, **more}


class FakeGoogle:
    def __init__(self, *pages):
        self.pages, self.asked = list(pages) or [[]], []

    def call(self, method, path="", body=None, fine=()):
        assert method == "GET" and body is None                             # it never writes
        self.asked.append(path)
        if path.endswith("fields=timeZone"):
            return 200, {"timeZone": "Asia/Tehran"}
        page = self.pages.pop(0)
        return 200, {"items": page, **({"nextPageToken": "more"} if self.pages else {})}


class Days(unittest.TestCase):
    def test_one_day(self):
        for text, day in (("", 29), ("today", 29), (" Tomorrow ", 30), ("in 2 days", 31), ("in two days", 31),
                          ("in 1 day", 30), ("tuesday", 29), ("thu", 31), ("2026-12-30", 30), ("1405-10-09", 30)):
            self.assertEqual(ft.days(text, TUESDAY), (date(2026, 12, day),) * 2, text)
        self.assertEqual(ft.days("in a week", TUESDAY)[0], date(2027, 1, 5))
        self.assertEqual(ft.days("next tuesday", TUESDAY)[0], date(2027, 1, 5))
        self.assertEqual(ft.days("next friday", TUESDAY)[0], date(2027, 1, 1))

    def test_a_few_days(self):
        for text, first, last in (("this week", (2026, 12, 29), (2027, 1, 1)), ("next week", (2027, 1, 2), (2027, 1, 8)),
                                  ("next 3 days", (2026, 12, 29), (2026, 12, 31)),
                                  ("tomorrow to friday", (2026, 12, 30), (2027, 1, 1)),
                                  ("2026-12-30..2027-01-02", (2026, 12, 30), (2027, 1, 2))):
            self.assertEqual(ft.days(text, TUESDAY), (date(*first), date(*last)), text)

    def test_what_is_no_day(self):
        for bad in ("someday", "t", "in many days", "2026-13-01", "tomorrow to today", "today to", "a to b to c",
                    "today to 2028-01-01", "next 0 days", "in 9999 days"):
            with self.assertRaises(Refused, msg=bad):
                ft.days(bad, TUESDAY)

    def test_the_clock(self):
        self.assertEqual([ft.clock(x) for x in ("9", "9:30", "24:00")],
                         [timedelta(hours=9), timedelta(hours=9.5), timedelta(days=1)])
        for bad in ("", "25:00", "24:01", "9:60", "nine"):
            with self.assertRaises(Refused, msg=bad):
                ft.clock(bad)


class Free(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        for p in (patch.dict(message.HOMES, {"singine": Path(folder.name)}),
                  patch.dict("os.environ", {"SINGINE_GOOGLE_CALENDAR_TOKEN": folder.name + "/token.json"})):
            p.start()
            self.addCleanup(p.stop)

    def ask(self, *pages, when="tomorrow", **more):
        gc.keep(calendar="me@example.com")
        gc.keep_token("R")
        self.g = FakeGoogle(*pages)
        with patch.object(gc, "google", lambda: self.g):
            return ft.free(when, now=NOW, **more)

    def spots(self, *pages, **more):
        return [x.split("  ")[1] for x in self.ask(*pages, **more).splitlines() if x.startswith("  ") and "-" in x[:12]]

    def test_between_appointments_on_the_calendars_own_clock(self):
        said = self.ask([event("2026-12-30T07:30:00Z", "2026-12-30T08:30:00Z"),                 # 11:00 in Tehran
                         event("2026-12-30T15:00:00+03:30", "2026-12-30T16:00:00+03:30")])
        self.assertIn("  09:00-11:00  2 h\n  12:00-15:00  3 h\n  16:00-18:00  2 h", said)
        self.assertIn("Asia/Tehran (UTC+03:30)", said)
        self.assertIn("(tomorrow)", said)
        self.assertIn("timeMin=2026-12-30T00%3A00%3A00%2B03%3A30", self.g.asked[-1])

    def test_overlapping_touching_and_outside_the_day(self):
        day = "2026-12-30T{}:00+03:30".format
        self.assertEqual(self.spots([event(day("07:00"), day("09:30")), event(day("10:00"), day("13:00")),
                                     event(day("11:00"), day("12:00")), event(day("13:00"), day("14:00")),
                                     event(day("17:45"), day("20:00"))]), ["09:30-10:00", "14:00-17:45"])

    def test_short_spots_are_left_out(self):
        day = "2026-12-30T{}:00+03:30".format
        busy = [event(day("09:20"), day("17:00"))]
        self.assertEqual(self.spots(busy), ["17:00-18:00"])
        self.assertEqual(self.spots(busy, least=20), ["09:00-09:20", "17:00-18:00"])

    def test_what_does_not_take_time(self):
        at = ("2026-12-30T10:00:00+03:30", "2026-12-30T11:00:00+03:30")
        me = {"self": True, "responseStatus": "declined"}
        self.assertEqual(self.spots([event(*at, transparency="transparent"), event(*at, status="cancelled"),
                                     event(*at, attendees=[me]), event("2026-12-30", "2026-12-31", eventType="birthday"),
                                     event("2026-12-30", "2026-12-31", eventType="workingLocation")]), ["09:00-18:00"])
        self.assertEqual(len(self.spots([event(*at, attendees=[{**me, "responseStatus": "tentative"}])])), 2)

    def test_a_whole_day_away(self):
        said = self.ask([event("2026-12-30", "2026-12-31", "Holiday")], busy_too=True)
        self.assertIn("nothing free\n    busy 00:00-24:00  Holiday", said)

    def test_over_midnight(self):
        party = [event("2026-12-30T22:00:00+03:30", "2026-12-31T10:00:00+03:30")]
        self.assertEqual(self.spots(party, when="tomorrow to thursday", end="24:00"), ["09:00-22:00", "10:00-24:00"])

    def test_today_starts_now(self):
        self.assertEqual(self.spots(when="today"), ["09:35-18:00"])
        self.assertIn("  over", self.ask(when="today", end="9:30"))

    def test_another_zone(self):
        self.assertEqual(self.spots([event("2026-12-30T10:00:00Z", "2026-12-30T11:00:00Z")], where="Europe/Brussels"),
                         ["09:00-11:00", "12:00-18:00"])
        with self.assertRaises(Refused):
            self.ask(where="Mars/Base")

    def test_the_day_it_is_there(self):
        late = datetime(2026, 12, 29, 21, 0, tzinfo=timezone.utc)                               # already the 30th in Tehran
        gc.keep(calendar="me@example.com")
        gc.keep_token("R")
        with patch.object(gc, "google", lambda: FakeGoogle()):
            self.assertIn("30 December 2026", ft.free("today", now=late))

    def test_every_page_is_read(self):
        day = "2026-12-30T{}:00+03:30".format
        self.assertEqual(self.spots([event(day("09:00"), day("12:00"))], [event(day("13:00"), day("18:00"))]),
                         ["12:00-13:00"])

    def test_without_a_sign_in_it_looks_in_the_copy(self):
        with self.assertRaises(Refused):
            ft.free("tomorrow", now=NOW)
        at = datetime(2026, 12, 9, 10)
        ts.take_source("Home", [ts.new_event("k", "Class", at, at + timedelta(hours=1), "Asia/Tehran", "FREQ=WEEKLY"),
                                ts.new_event("f", "Note", at, at + timedelta(hours=9), "Asia/Tehran", "FREQ=WEEKLY", free=True)])
        said = ft.free("tomorrow", where="Asia/Tehran", now=NOW)
        self.assertIn("the copy of Home", said)
        self.assertIn("  09:00-10:00  1 h\n  11:00-18:00  7 h", said)

    def test_impossible_hours(self):
        for more in ({"start": "18:00", "end": "9:00"}, {"least": 0}):
            with self.assertRaises(Refused):
                self.ask(**more)


if __name__ == "__main__":
    unittest.main()
