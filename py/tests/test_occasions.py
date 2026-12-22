"""Tests for singine calendar occasions: the Hijri calendar, Iran's days, and birthdays kept in either calendar."""

import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from singine import message, topicspace
from singine import occasions as oc
from singine import timespace as ts
from singine.message import Refused


class HijriTest(unittest.TestCase):
    def test_known_days(self):
        # Iran's official calendar: Father's Day 1405 is 2 Dey, 13 Rajab 1448, 23 December 2026
        self.assertEqual(oc.from_hijri(1448, 7, 13, {}), date(2026, 12, 23))
        self.assertEqual(oc.to_hijri(date(2026, 12, 21), {}), (1448, 7, 11))
        self.assertEqual(oc.from_hijri(1, 1, 1, {}), date(622, 7, 19))

    def test_round_trip_and_month_lengths(self):
        d = date(2020, 1, 1)
        while d < date(2032, 1, 1):
            self.assertEqual(oc.from_hijri(*oc.to_hijri(d, {}), seen={}), d)
            d += 13 * oc.DAY
        for y in (1445, 1446, 1447):
            self.assertEqual(sum(oc.hijri_month_days(y, m, {}) for m in range(1, 13)), 355 if oc.hijri_leap(y) else 354)

    def test_an_observed_month_moves_its_days(self):
        seen = {(1448, 7): date(2026, 12, 12)}
        self.assertEqual(oc.from_hijri(1448, 7, 13, seen), date(2026, 12, 24))
        self.assertEqual(oc.to_hijri(date(2026, 12, 11), seen), (1448, 6, 30))


class BirthdayTest(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.TemporaryDirectory()
        self.patch = patch.dict(message.HOMES, {"singine": Path(self.home.name)})
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.home.cleanup()

    def test_read_day(self):
        self.assertEqual(oc.read_day("13 Tir"), ("jalali", 4, 13))
        self.assertEqual(oc.read_day("Dec 31"), ("gregorian", 12, 31))
        self.assertEqual(oc.read_day("Shahrivar 15"), ("jalali", 6, 15))
        self.assertEqual(oc.read_day("4-13", "jalali"), ("jalali", 4, 13))
        for bad in ("31 Mehr", "Feb 30", "13", "13 Moon"):
            with self.assertRaises(Refused):
                oc.read_day(bad)
        with self.assertRaises(Refused):
            oc.read_day("13 Tir", "gregorian")

    def test_each_birthday_keeps_its_own_calendar(self):
        oc.remember("Parisa", "13 Tir", notes="a friend")
        oc.remember("Leila", "March 31")
        oc.remember("parisa", "13 Tir")                     # the same person again: replaced, notes kept
        people = oc.birthdays().findall("person")
        self.assertEqual([p.get("name") for p in people], ["Leila", "parisa"])
        self.assertEqual(people[1].get("notes"), "a friend")
        found = {(x["name"], x["date"]) for x in oc.between(date(2027, 1, 1), date(2028, 12, 31)) if x["kind"] == "birthday"}
        # 13 Tir is 4 July in 1406 and 3 July in 1407 (2028 has 29 February before it)
        self.assertEqual(found, {("parisa", date(2027, 7, 4)), ("parisa", date(2028, 7, 3)),
                                 ("Leila", date(2027, 3, 31)), ("Leila", date(2028, 3, 31))})
        oc.forget("Leila")
        old = oc.store().read_text().replace('notes="a friend"', 'relation="a friend"')
        oc.store().write_text(old)                         # kept before there were notes
        self.assertEqual(oc.birthdays().find("person").get("notes"), "a friend")
        with self.assertRaises(Refused):
            oc.forget("Leila")

    def test_occasions_are_on_the_circle_and_to_keep(self):
        oc.remember("Bijan", "Dec 31")
        oc.remember("Mina", "20 Dey")
        with patch.object(ts, "today", return_value=date(2026, 12, 21)):
            doc = oc.answer("")
            soon = [(o.get("name"), o.get("in")) for o in doc.find("ahead")][:4]
            self.assertIn(("Father's Day: birth of Imam Ali", "2"), soon)
            self.assertIn(("Bijan", "10"), soon)
            self.assertEqual(len(doc.findall("ring")), 7)
            names = [s[1] for s in ts.stations(date(2026, 12, 23), date(2026, 12, 23))]
            self.assertIn("Father's Day: birth of Imam Ali", names)
            text, kind = oc.answer("birthdays.csv")
            self.assertIn("Mina,,jalali,10,20,۲۰ دی,2027-01-10,۲۰ دی ۱۴۰۵".encode(), text)
            ics, kind = oc.answer("birthdays.ics")
            self.assertEqual(kind, "text/calendar")
            self.assertIn(b"RRULE:FREQ=YEARLY", ics)
            self.assertEqual(ics.count(b"BEGIN:VEVENT"), 11)  # Bijan repeats; Mina written out for 10 years

    def test_the_page_and_its_form(self):
        oc.asked({"birthday": "Brother-in-law", "day": "Aug 9", "notes": ""})
        oc.asked({"birthday": "Reza", "day": "Aug 9", "notes": "Sara's husband", "was": "Brother-in-law"})
        oc.asked({"birthday": "Sara", "day": "۱۳ تیر"})
        self.assertEqual([(p.get("name"), p.get("calendar"), oc.day_name(p), p.get("notes"))
                          for p in oc.birthdays().findall("person")],
                         [("Reza", "gregorian", "August 9", "Sara's husband"), ("Sara", "jalali", "۱۳ تیر", None)])
        with patch.object(ts, "today", return_value=date(2026, 12, 21)):
            page = ts.answer(topicspace.Space(Path(self.home.name) / "data"), "birthdays").find("birthdays")
        self.assertEqual([(p.get("name"), p.get("in")) for p in page], [("Sara", "195"), ("Reza", "231")])
        for bad in ({"birthday": " ", "day": "Aug 9"}, {"birthday": "X", "day": "Aug 32"}):
            with self.assertRaises(Refused):
                oc.asked(bad)
        oc.asked({"forget": "Sara"})
        self.assertEqual(len(oc.birthdays()), 1)


    def test_holidays_of_another_country(self):
        ics = (b"BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nDTSTART;VALUE=DATE:20270721\r\nSUMMARY:Belgian National Day\r\n"
               b"DESCRIPTION:Public holiday\r\nEND:VEVENT\r\nBEGIN:VEVENT\r\nDTSTART;VALUE=DATE:20270509\r\n"
               b"SUMMARY:Mother\xe2\x80\x99s Day\r\nDESCRIPTION:Observance\\nTo hide observances\\, go\r\n  to settings\r\n"
               b"END:VEVENT\r\nEND:VCALENDAR\r\n")
        self.assertEqual(oc.calendar_id("be"), "en.be#holiday@group.v.calendar.google.com")
        with self.assertRaises(Refused):
            oc.calendar_id("https://example.com/x.ics")
        c, n = oc.take_holidays("be", "Belgium", ics)
        self.assertEqual((c.get("name"), n, c.get("first"), c.get("last")), ("Belgium", 2, "2027-05-09", "2027-07-21"))
        oc.take_holidays("en.be", text=ics)                 # read again: the name stays
        self.assertEqual([c.get("name") for c in oc.holiday_calendars()], ["Belgium"])
        days = [(x["name"], x["holiday"], x["country"]) for x in oc.between(date(2027, 1, 1), date(2027, 12, 31))
                if x["kind"] == "country"]
        self.assertEqual(days, [("Mother's Day", "", "Belgium"), ("Belgian National Day", "yes", "Belgium")])
        names = [x[1] for x in ts.stations(date(2027, 1, 1), date(2027, 1, 1))]
        self.assertNotIn("New Year", names)                 # Google's calendar has its own
        oc.drop_holidays("Belgium")
        self.assertEqual(oc.holiday_calendars(), [])


if __name__ == "__main__":
    unittest.main()
