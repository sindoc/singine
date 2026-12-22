"""Tests for singine calendar: both calendars, calendar files, and topics on dates, in temporary folders."""

import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch

from singine import message, topicspace
from singine import timespace as ts
from singine.message import Refused

TODAY = date(2026, 12, 20)

ICS = """BEGIN:VCALENDAR
X-WR-CALNAME:Home
BEGIN:VEVENT
UID:a@google.com
DTSTART;TZID=Europe/Brussels:20260105T090000
DTEND;TZID=Europe/Brussels:20260105T100000
RRULE:FREQ=WEEKLY;BYDAY=MO;COUNT=4
EXDATE;TZID=Europe/Brussels:20260112T090000
SUMMARY:Chess: open\\, long
  game
BEGIN:VALARM
SUMMARY:not this
END:VALARM
END:VEVENT
BEGIN:VEVENT
UID:a@google.com
RECURRENCE-ID;TZID=Europe/Brussels:20260119T090000
DTSTART;TZID=Europe/Brussels:20260120T090000
DTEND;TZID=Europe/Brussels:20260120T100000
SUMMARY:Chess: moved
END:VEVENT
BEGIN:VEVENT
UID:b
DTSTART;VALUE=DATE:20200229
SUMMARY:Birthday
RRULE:FREQ=YEARLY
END:VEVENT
BEGIN:VEVENT
UID:c
DTSTART:20260101T000000Z
RRULE:FREQ=MONTHLY;BYDAY=MO,TU;BYSETPOS=-1
SUMMARY:Too clever
END:VEVENT
BEGIN:VEVENT
UID:d
DTSTART:20260101T000000Z
STATUS:CANCELLED
SUMMARY:Off
END:VEVENT
END:VCALENDAR
"""


class Calendars(unittest.TestCase):
    def test_known_days(self):
        for jalali, gregorian in {(1399, 12, 30): date(2021, 3, 20), (1403, 1, 1): date(2024, 3, 20),
                                  (1403, 12, 30): date(2025, 3, 20), (1405, 1, 1): date(2026, 3, 21),
                                  (1405, 9, 30): date(2026, 12, 21), (1408, 12, 30): date(2030, 3, 20)}.items():
            self.assertEqual(ts.from_jalali(*jalali), gregorian)
            self.assertEqual(ts.to_jalali(gregorian), jalali)

    def test_every_day_there_and_back(self):
        for n in range(date(2020, 1, 1).toordinal(), date(2032, 1, 1).toordinal()):
            d = date.fromordinal(n)
            self.assertEqual(ts.from_jalali(*ts.to_jalali(d)), d)

    def test_dates_people_write(self):
        for text in ("2026-12-21", "1405-09-30", "1405/9/30", "۱۴۰۵/۹/۳۰"):
            self.assertEqual(ts.read_date(text), date(2026, 12, 21))
        for text in ("1405-12-30", "2026-02-29", "soon", "0001-01-01", "9999-01-01"):
            with self.assertRaises(Refused):
                ts.read_date(text)

    def test_seasons_and_weeks_turn(self):
        self.assertEqual(ts.turn(1405, 4), (1406, 1))
        self.assertEqual(ts.turn(1405, 1, -1), (1404, 4))
        self.assertEqual(ts.week_number(date(2026, 12, 19)), (1405, 40))
        self.assertEqual(ts.week_number(date(2027, 3, 20)), (1406, 1))      # Nowruz is its Sunday


class Files(unittest.TestCase):
    def days(self, events, first, last):
        return [(a.isoformat(timespec="minutes"), e.get("title")) for a, _, e in
                sorted(ts.occurrences(events, first, last), key=lambda x: x[0])]

    def test_ics(self):
        events, skipped, name = ts.read_ics(ICS.replace("\n", "\r\n"))
        self.assertEqual((name, skipped, len(events)), ("Home", 1, 3))
        with patch.object(ts, "local", lambda at, zone: at):
            self.assertEqual(self.days(events, date(2026, 1, 1), date(2026, 3, 31)), [
                ("2026-01-05T09:00", "Chess: open, long game"), ("2026-01-20T09:00", "Chess: moved"),
                ("2026-01-26T09:00", "Chess: open, long game")])
            self.assertEqual(self.days(events, date(2024, 2, 1), date(2024, 3, 1)), [("2024-02-29T00:00", "Birthday")])

    def test_a_zone_is_turned_into_local_time(self):
        there = datetime(2026, 1, 5, 9, 0)
        self.assertEqual(ts.local(there, ""), there)
        self.assertEqual(ts.local(there, "Europe/Brussels").astimezone().utcoffset() is not None, True)
        self.assertEqual(ts.local(there, "Europe/Brussels"),
                         datetime.fromisoformat("2026-01-05T09:00+01:00").astimezone().replace(tzinfo=None))

    def test_rules(self):
        start = date(2026, 12, 19)
        rule = ts.rule("FREQ=DAILY;INTERVAL=2")
        self.assertEqual([ts.recurs_on(rule, start, date(2026, 12, d)) for d in (18, 19, 20, 21)], [False, True, False, True])
        first_monday = ts.rule("FREQ=MONTHLY;BYDAY=1MO")
        self.assertTrue(ts.recurs_on(first_monday, start, date(2027, 1, 4)))
        self.assertFalse(ts.recurs_on(first_monday, start, date(2027, 1, 11)))
        self.assertEqual(ts.in_words("FREQ=WEEKLY;BYDAY=WE,SA,SU"), "every Saturday, Sunday and Wednesday")


class OnTheCircle(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        for p in (patch.dict(message.HOMES, {"singine": self.root / "state"}), patch.object(ts, "today", lambda: TODAY)):
            p.start()
            self.addCleanup(p.stop)
        self.space = topicspace.Space(self.root / "data")
        self.tid = self.space.add("Write a song", "Music", "self").get("id")

    def where(self, first, last):
        return [(kind, d) for kind, d, _, _ in ts.placed(self.space.all(), first, last)]

    def test_yearly_follows_its_own_calendar(self):
        ts.put(self.space, self.tid, "day", "1403-12-30", "yearly-jalali")          # 20 March 2025, a leap day
        self.assertEqual(self.where(date(2026, 1, 1), date(2027, 12, 31)),
                         [("day", date(2026, 3, 20)), ("day", date(2027, 3, 20))])    # 29 Esfand
        self.assertEqual(self.where(date(2020, 1, 1), date(2025, 1, 1)), [])          # not before it began

    def test_weekly_and_week_and_season(self):
        ts.put(self.space, self.tid, "day", "2026-12-21", "weekly")
        ts.put(self.space, self.tid, "week", "2026-12-24")
        ts.put(self.space, self.tid, "season", "today", "yearly-gregorian")
        self.assertEqual(self.where(date(2026, 12, 19), date(2027, 1, 1)),
                         [("week", date(2026, 12, 19)), ("day", date(2026, 12, 21)), ("day", date(2026, 12, 28))])
        self.assertIn(("season", date(2027, 9, 23)), self.where(date(2027, 9, 1), date(2027, 9, 30)))

    def test_refusals_and_removal(self):
        topic = ts.put(self.space, self.tid, "day", "2026-12-21")
        for bad in (("day", "2026-12-21", ""), ("month", "today", ""), ("week", "today", "weekly"), ("day", "today", "often")):
            with self.assertRaises(Refused):
                ts.put(self.space, self.tid, *bad)
        wid = topic.find("when").get("id")
        self.assertIsNone(ts.take_off(self.space, self.tid, wid).find("when"))
        with self.assertRaises(KeyError):
            ts.take_off(self.space, self.tid, wid)
        with self.assertRaises(Refused):
            ts.asked(self.space, b'{"topic": "%s"}' % self.tid.encode())

    def test_import_replaces_and_newest_counts(self):
        ics, table = self.root / "home.ics", self.root / "routines.csv"
        ics.write_text(ICS)
        table.write_text("Event,Calendar,RRULE,First start (Europe/Brussels),End,Event ID\n"
                         "Chess: old,x,FREQ=WEEKLY;BYDAY=MO,2026-01-05T09:00,10:00,a\nGym,x,FREQ=DAILY,2026-01-05T18:00,19:00,g\n")
        ts.take_in([table])
        ts.take_in([ics])
        ts.take_in([ics])
        titles = [e.get("title") for e in ts.calendar().iter("event")]
        self.assertEqual(sorted(titles), ["Birthday", "Chess: moved", "Chess: open, long game", "Gym"])
        self.assertEqual([s.get("name") for s in ts.calendar().findall("stream")][:2], ["Chess", "Gym"])
        self.assertEqual(ts.store().stat().st_mode & 0o77, 0)

    def test_pages(self):
        ts.put(self.space, self.tid, "day", "2026-12-21")
        year = ts.answer(self.space, "").find("year")
        self.assertEqual(sum(int(s.get("days")) for s in year.findall("season")), 365)
        self.assertEqual(sum(int(m.get("days")) for m in year.findall("month[@calendar='gregorian']")), 365)
        self.assertEqual([w.get("n") for w in year.findall("week") if w.find("topic") is not None], ["40"])
        self.assertEqual(len(ts.answer(self.space, "week/1405-09-30").findall("week/day")), 7)
        self.assertEqual(ts.answer(self.space, "season/1405-4").find("season").get("name"), "Winter")
        for wrong in ("year/1", "season/1405-5", "moon", "year/1405/x"):
            with self.assertRaises(KeyError):
                ts.answer(self.space, wrong)

    def test_events_that_overlap_stand_side_by_side(self):
        table = self.root / "r.csv"
        table.write_text("Event,RRULE,First start (),End,Event ID\nA,,2026-12-20T09:00,11:00,1\nB,,2026-12-20T10:00,12:00,2\nC,,2026-12-20T12:00,13:00,3\n"
                         .replace(" ()", ""))
        ts.take_in([table])
        day = ts.answer(self.space, "day/2026-12-20").find("date/day")
        self.assertEqual([(e.text, e.get("lane"), e.get("lanes")) for e in day.findall("event")],
                         [("A", "0", "2"), ("B", "1", "2"), ("C", "0", "1")])


if __name__ == "__main__":
    unittest.main()
