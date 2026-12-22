"""Occasions: the days that come back each year, from three calendars, on one circle.

  birthdays   the people in your life, each kept in the calendar they remember it by:
              born in Iran, a Jalali date; born elsewhere, a Gregorian one. Kept in
              ~/.singine/governance/time/birthdays.xml, which is yours and never in git.
  iran        days Iran observes by the Jalali calendar: Teachers' Day, Engineers' Day,
              Hafez, Yalda… They sit still on the circle, like the seasons.
  hijri       days Iran observes by the Hijri (lunar) calendar: Father's Day on 13 Rajab,
              Mother's Day on 20 Jumada al-Thani, Ramadan, Muharram, the Eids.
  country     the holidays of another country, such as Belgium, read from one of Google's
              public holiday calendars (en.be#holiday@group.v.calendar.google.com). Its
              public iCal address needs no sign-in; a copy is kept in time/holidays/.

A Hijri year has 354 or 355 days, about 11 fewer than a solar one, so a Hijri day moves
back through the seasons and comes round to the same solar date after about 33 years.
On the circle of the Jalali year it is a spiral, not a point.

The Hijri dates are computed with the arithmetic (tabular) calendar, which agrees with
Iran's official calendar on most days and is a day off on some, since Iran starts a
month when the new moon is seen. A month that starts on another day than computed is
corrected in ~/.singine/governance/time/hijri.xml:

  <hijri><month year="1448" month="7" first="2026-12-11"/></hijri>
"""

from __future__ import annotations

import argparse
import csv
import fcntl
import io
import math
import urllib.parse
import os
import re
import xml.etree.ElementTree as ET
from datetime import date, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import message
from .message import Refused

DAY = timedelta(days=1)
KINDS = {"birthday": "Birthdays", "iran": "Iran, by the Jalali calendar", "hijri": "Iran, by the Hijri calendar",
         "country": "Holidays of another country, from a Google holiday calendar"}

# ── the Hijri calendar ───────────────────────────────────────────────────────

HIJRI_MONTHS = (("Muharram", "محرم"), ("Safar", "صفر"), ("Rabi' al-Awwal", "ربیع‌الاول"),
                ("Rabi' al-Thani", "ربیع‌الثانی"), ("Jumada al-Awwal", "جمادی‌الاول"),
                ("Jumada al-Thani", "جمادی‌الثانی"), ("Rajab", "رجب"), ("Sha'ban", "شعبان"),
                ("Ramadan", "رمضان"), ("Shawwal", "شوال"), ("Dhu al-Qa'dah", "ذی‌القعده"),
                ("Dhu al-Hijjah", "ذی‌الحجه"))
EPOCH = date(622, 7, 19).toordinal()            # 1 Muharram 1 AH in the proleptic Gregorian calendar


def hijri_leap(year: int) -> bool:
    """11 years of each 30 have 355 days: Dhu al-Hijjah has 30 in them."""
    return (14 + 11 * year) % 30 < 11


def _tabular(year: int, month: int) -> int:
    """The ordinal of the first of a Hijri month, by arithmetic alone."""
    return EPOCH + math.ceil(29.5 * (month - 1)) + (year - 1) * 354 + (3 + 11 * year) // 30


def observed() -> Dict[Tuple[int, int], date]:
    """Months whose first day Iran saw on another day than the arithmetic says."""
    try:
        doc = ET.parse(message.home("singine") / "time" / "hijri.xml").getroot()
    except (FileNotFoundError, ET.ParseError):
        return {}
    return {(int(m.get("year")), int(m.get("month"))): date.fromisoformat(m.get("first")) for m in doc.iter("month")}


def month_first(year: int, month: int, seen: Optional[Dict] = None) -> date:
    seen = observed() if seen is None else seen
    if (year, month) in seen:
        return seen[(year, month)]
    return date.fromordinal(_tabular(year, month))


def hijri_month_days(year: int, month: int, seen: Optional[Dict] = None) -> int:
    nxt = (year + 1, 1) if month == 12 else (year, month + 1)
    return (month_first(*nxt, seen=seen) - month_first(year, month, seen=seen)).days


def from_hijri(year: int, month: int, day: int, seen: Optional[Dict] = None) -> date:
    if not (1 <= month <= 12 and 1 <= day <= 30):
        raise Refused(f"There is no {year}-{month:02}-{day:02} in the Hijri calendar.")
    return month_first(year, month, seen) + (day - 1) * DAY


def to_hijri(d: date, seen: Optional[Dict] = None) -> Tuple[int, int, int]:
    seen = observed() if seen is None else seen
    year = (30 * (d.toordinal() - EPOCH) + 10646) // 10631
    for y, m in ((year + 1, 1), (year, 12), (year, 11), (year, 10), (year, 9), (year, 8), (year, 7),
                 (year, 6), (year, 5), (year, 4), (year, 3), (year, 2), (year, 1), (year - 1, 12)):
        first = month_first(y, m, seen)
        if first <= d:
            return y, m, (d - first).days + 1
    raise ValueError(d)


def hijri_text(d: date, seen: Optional[Dict] = None) -> str:
    """A Hijri date in its own script: ۱۳ رجب ۱۴۴۸."""
    from .timespace import persian
    y, m, day = to_hijri(d, seen)
    return f"{persian(day)} {HIJRI_MONTHS[m - 1][1]} {persian(y)}"


# ── what Iran observes ───────────────────────────────────────────────────────
# (month, day, name, Persian name, holiday). A day 0 is the last day of the month.

HIJRI_DAYS = (
    (1, 1, "Hijri new year", "آغاز سال قمری", False),
    (1, 9, "Eve of the mourning for Imam Husayn", "تاسوعا", True),
    (1, 10, "Mourning for Imam Husayn", "عاشورا", True),
    (2, 20, "Fortieth day for Imam Husayn", "اربعین", True),
    (2, 28, "Demise of the Prophet, martyrdom of Imam Hasan", "رحلت پیامبر و شهادت امام حسن", True),
    (2, 0, "Martyrdom of Imam Reza", "شهادت امام رضا", True),
    (3, 8, "Martyrdom of Imam Hasan Askari", "شهادت امام حسن عسکری", True),
    (3, 17, "Birth of the Prophet and of Imam Sadiq", "میلاد پیامبر و امام صادق", True),
    (5, 5, "Nurses' Day: birth of Zeinab", "روز پرستار", False),
    (6, 3, "Martyrdom of Fatima", "شهادت حضرت فاطمه", True),
    (6, 20, "Mother's Day: birth of Fatima", "روز مادر", False),
    (7, 13, "Father's Day: birth of Imam Ali", "روز پدر، میلاد امام علی", True),
    (7, 27, "The Prophet's mission", "مبعث", True),
    (8, 11, "Youth Day: birth of Ali Akbar", "روز جوان", False),
    (8, 15, "Birth of the Mahdi", "نیمه شعبان", True),
    (9, 1, "The fasting month begins", "آغاز رمضان", False),
    (9, 19, "Night of Destiny", "شب قدر", False),
    (9, 21, "Martyrdom of Imam Ali", "شهادت امام علی", True),
    (9, 23, "Night of Destiny", "شب قدر", False),
    (10, 1, "Feast of breaking the fast", "عید فطر", True),
    (10, 2, "Feast of breaking the fast, second day", "تعطیل عید فطر", True),
    (10, 25, "Martyrdom of Imam Sadiq", "شهادت امام صادق", True),
    (11, 1, "Girls' Day: birth of Masumeh", "روز دختر", False),
    (11, 11, "Birth of Imam Reza", "میلاد امام رضا", False),
    (12, 10, "Feast of the Sacrifice", "عید قربان", True),
    (12, 18, "Feast of Ghadir", "عید غدیر", True),
)

JALALI_DAYS = (
    (1, 1, "Nowruz", "نوروز", True),
    (1, 12, "Islamic Republic Day", "روز جمهوری اسلامی", True),
    (1, 13, "Sizdah Bedar", "سیزده‌بدر", True),
    (2, 1, "Saadi Day", "روز سعدی", False),
    (2, 12, "Teachers' Day", "روز معلم", False),
    (2, 25, "Ferdowsi Day: the Persian language", "روز فردوسی", False),
    (2, 28, "Khayyam Day", "روز خیام", False),
    (3, 14, "Demise of Khomeini", "رحلت امام خمینی", True),
    (3, 15, "Uprising of ۱۵ خرداد", "قیام ۱۵ خرداد", True),
    (4, 13, "Tirgan", "تیرگان", False),
    (5, 17, "Journalists' Day", "روز خبرنگار", False),
    (6, 1, "Doctors' Day: Avicenna", "روز پزشک، بزرگداشت ابن‌سینا", False),
    (6, 5, "Pharmacists' Day: Razi", "روز داروساز، بزرگداشت رازی", False),
    (7, 8, "Rumi Day", "روز مولوی", False),
    (7, 16, "Mehregan", "مهرگان", False),
    (7, 20, "Hafez Day", "روز حافظ", False),
    (9, 16, "Students' Day", "روز دانشجو", False),
    (9, 30, "Yalda night", "شب یلدا", False),
    (11, 22, "Revolution Day", "پیروزی انقلاب", True),
    (11, 29, "Sepandarmazgan", "سپندارمذگان", False),
    (12, 5, "Engineers' Day: Khajeh Nasir al-Din Tusi", "روز مهندس، بزرگداشت خواجه نصیرالدین توسی", False),
    (12, 15, "Tree Planting Day", "روز درختکاری", False),
    (12, 29, "Oil Nationalisation Day", "ملی شدن صنعت نفت", True),
)


# ── holidays of other countries: Google's public holiday calendars ───────────

GOOGLE_ICS = "https://calendar.google.com/calendar/ical/{}/public/basic.ics"


def holidays_dir() -> Path:
    return message.home("singine") / "time" / "holidays"


def holiday_calendars() -> List[ET.Element]:
    try:
        return ET.parse(holidays_dir() / "calendars.xml").getroot().findall("calendar")
    except (FileNotFoundError, ET.ParseError):
        return []


def calendar_id(text: str) -> str:
    """'be' or 'en.be' or the whole id, as Google names it: en.be#holiday@group.v.calendar.google.com."""
    text = text.strip()
    if re.fullmatch(r"[a-z]{2}", text):
        text = "en." + text
    if re.fullmatch(r"[a-z]{2,3}\.[a-z_]{2,40}", text):
        text += "#holiday@group.v.calendar.google.com"
    if not re.fullmatch(r"[a-z]{2,3}\.[a-z_]{2,40}#holiday@group\.v\.calendar\.google\.com", text):
        raise Refused(f"“{text}” is not one of Google's holiday calendars, such as en.be#holiday@group.v.calendar.google.com.")
    return text


def read_holidays(text: str) -> List[Dict[str, str]]:
    """The all-day events of a holiday calendar: date, name, and whether it is a public holiday."""
    text = re.sub(r"\r?\n[ \t]", "", text)
    found = []
    for block in re.findall(r"BEGIN:VEVENT(.*?)END:VEVENT", text, re.S):
        fields = {}
        for line in block.strip().splitlines():
            key, _, value = line.partition(":")
            fields[key.split(";")[0].upper()] = value.strip()
        start = re.fullmatch(r"(\d{4})(\d{2})(\d{2})", fields.get("DTSTART", "")[:8])
        if not start or not fields.get("SUMMARY"):
            continue
        name = fields["SUMMARY"].replace("\\,", ",").replace("\\;", ";").replace("’", "'")
        found.append({"date": "-".join(start.groups()), "name": name,
                      "holiday": "yes" if fields.get("DESCRIPTION", "").startswith("Public holiday") else ""})
    return found


def fetch_holidays(cid: str) -> bytes:
    import urllib.request
    url = GOOGLE_ICS.format(urllib.parse.quote(cid, safe=""))
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "singine"}), timeout=30) as r:
        return r.read(5 * 1024 * 1024)


def take_holidays(cid: str, name: str = "", text: Optional[bytes] = None) -> Tuple[ET.Element, int]:
    """Read a holiday calendar (from Google, unless given) and keep it, under the name shown on the page."""
    cid = calendar_id(cid)
    text = fetch_holidays(cid) if text is None else text
    days = read_holidays(text.decode("utf-8", "replace"))
    if not days:
        raise Refused(f"{cid} has no holidays in it.")
    folder = holidays_dir()
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    key = cid.split("#")[0]
    with open(folder / ".lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        (folder / f"{key}.ics").write_bytes(text)
        doc = ET.Element("calendars")
        for c in holiday_calendars():
            if c.get("id") != cid:
                doc.append(c)
            elif not name:
                name = c.get("name")
        name = name or key.split(".")[-1].upper()
        c = ET.SubElement(doc, "calendar", id=cid, key=key, name=name, taken=date.today().isoformat(),
                          first=min(d["date"] for d in days), last=max(d["date"] for d in days))
        ET.indent(doc)
        (folder / "calendars.xml").write_bytes(ET.tostring(doc, encoding="utf-8", xml_declaration=True) + b"\n")
    return c, len(days)


def drop_holidays(name: str) -> None:
    folder = holidays_dir()
    with open(folder / ".lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        keep = [c for c in holiday_calendars() if name.lower() not in (c.get("name").lower(), c.get("key"), c.get("id"))]
        if len(keep) == len(holiday_calendars()):
            raise Refused(f"There is no holiday calendar {name}.")
        doc = ET.Element("calendars")
        doc.extend(keep)
        (folder / "calendars.xml").write_bytes(ET.tostring(doc, encoding="utf-8", xml_declaration=True) + b"\n")


def country_days(first: date, last: date) -> List[Tuple[date, str, str, str]]:
    """(day, name, holiday, country) from every holiday calendar kept."""
    found = []
    for c in holiday_calendars():
        try:
            text = (holidays_dir() / f"{c.get('key')}.ics").read_text(encoding="utf-8", errors="replace")
        except FileNotFoundError:
            continue
        for d in read_holidays(text):
            day = date.fromisoformat(d["date"])
            if first <= day <= last:
                found.append((day, d["name"], d["holiday"], c.get("name")))
    return found


# ── birthdays: yours ─────────────────────────────────────────────────────────

def store() -> Path:
    return message.home("singine") / "time" / "birthdays.xml"


def birthdays() -> ET.Element:
    try:
        doc = ET.parse(store()).getroot()
    except FileNotFoundError:
        return ET.Element("birthdays")
    for p in doc.iter("person"):                        # what was kept as a relation is a note now
        if p.get("relation") is not None:
            p.set("notes", p.attrib.pop("relation"))
    return doc


def _save(doc: ET.Element) -> None:
    path = store()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    ET.indent(doc)
    temporary = path.with_suffix(".tmp")
    with open(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as f:
        f.write(ET.tostring(doc, encoding="utf-8", xml_declaration=True) + b"\n")
    temporary.replace(path)


def read_day(text: str, calendar: str = "") -> Tuple[str, int, int]:
    """(calendar, month, day) of a birthday: '13 Tir', 'Tir 13', 'Dec 31', '31 December', or '4-13' with a calendar."""
    from .timespace import GREGORIAN, MONTHS
    text = text.translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))
    words = re.findall(r"[A-Za-z\u0600-\u06FF\u200c]+|\d+", text)
    numbers = [int(w) for w in words if w.isdigit()]
    names = [w.lower() for w in words if not w.isdigit()]
    if len(names) == 1 and len(numbers) == 1 and len(names[0]) >= 2:
        for cal, months in (("jalali", [m[0] for m in MONTHS]), ("jalali", [m[1] for m in MONTHS]),
                            ("gregorian", GREGORIAN)):
            hits = [i for i, m in enumerate(months, 1)
                    if m.lower().startswith(names[0]) and (len(names[0]) >= 3 or m.lower() == names[0])]
            if hits:
                month, day = hits[0], numbers[0]
                break
        else:
            raise Refused(f"“{text}”: no month in either calendar is called that.")
        if calendar and calendar != cal:
            raise Refused(f"“{text}” is a {cal} date, not a {calendar} one.")
    elif not names and len(numbers) == 2 and calendar:
        cal, (month, day) = calendar, numbers
    else:
        raise Refused(f"“{text}”: say a month and a day, such as 13 Tir or Dec 31.")
    longest = (31,) * 6 + (30,) * 5 + (30,) if cal == "jalali" else (31, 29, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)
    if not (1 <= month <= 12 and 1 <= day <= longest[month - 1]):
        raise Refused(f"There is no {text} in the {cal} calendar.")
    return cal, month, day


def remember(name: str, when: str, calendar: str = "", notes: str = "", was: str = "") -> ET.Element:
    """Keep a birthday; the same name again replaces it, and `was` renames someone already kept."""
    name = " ".join(name.split())
    if not name or len(name) > 80:
        raise Refused("Say whose birthday it is: a name of up to 80 letters.")
    cal, month, day = read_day(when, calendar)
    path = store()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(path.with_name(".birthdays.lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        doc = birthdays()
        for old in doc.findall("person"):
            if old.get("name").lower() in (name.lower(), was.strip().lower()):
                if not was:                             # the CLI, adding again: the notes stay
                    notes = notes or old.get("notes", "")
                doc.remove(old)
        person = ET.SubElement(doc, "person", name=name, calendar=cal, month=str(month), day=str(day))
        if notes.strip():
            person.set("notes", " ".join(notes.split())[:500])
        doc[:] = sorted(doc, key=lambda p: p.get("name").lower())
        _save(doc)
    return person


def forget(name: str) -> None:
    with open(store().with_name(".birthdays.lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        doc = birthdays()
        gone = [p for p in doc.findall("person") if p.get("name").lower() == name.lower()]
        if not gone:
            raise Refused(f"There is no birthday for {name}.")
        for p in gone:
            doc.remove(p)
        _save(doc)


def day_name(p: ET.Element) -> str:
    """How the day is written: a Jalali one in Persian, ۱۳ تیر; a Gregorian one in English, August 9."""
    from .timespace import GREGORIAN, MONTHS, persian
    m, d = int(p.get("month")), int(p.get("day"))
    return f"{persian(d)} {MONTHS[m - 1][1]}" if p.get("calendar") == "jalali" else f"{GREGORIAN[m - 1]} {d}"


# ── all of them, between two days ────────────────────────────────────────────

def between(first: date, last: date) -> List[Dict[str, str]]:
    """Every occasion from first to last, in day order."""
    from .timespace import from_jalali, month_days, to_jalali
    seen, found = observed(), []

    def add(d: date, kind: str, name: str, fa: str, holiday: bool = False, **more) -> None:
        if first <= d <= last:
            found.append(dict(date=d, kind=kind, name=name, fa=fa, holiday="yes" if holiday else "", **more))

    for y in range(to_jalali(first)[0], to_jalali(last)[0] + 1):
        for m, d, name, fa, holiday in JALALI_DAYS:
            add(from_jalali(y, m, d), "iran", name, fa, holiday, kept="jalali")
    for hy in range(to_hijri(first, seen)[0], to_hijri(last, seen)[0] + 1):
        for m, d, name, fa, holiday in HIJRI_DAYS:
            n = hijri_month_days(hy, m, seen)
            add(from_hijri(hy, m, d or n, seen), "hijri", name, fa, holiday, kept="hijri")
    for p in birthdays().findall("person"):
        m, d = int(p.get("month")), int(p.get("day"))
        more = dict(kept=p.get("calendar"), notes=p.get("notes", ""), remembered=day_name(p))
        if p.get("calendar") == "jalali":
            for y in range(to_jalali(first)[0], to_jalali(last)[0] + 1):
                add(from_jalali(y, m, min(d, month_days(y, m))), "birthday", p.get("name"), "", **more)
        else:
            for y in range(first.year, last.year + 1):
                add(date(y, m, d) if (m, d) != (2, 29) or y % 4 == 0 and (y % 100 or y % 400 == 0)
                    else date(y, 2, 28), "birthday", p.get("name"), "", **more)
    for d, name, holiday, country in country_days(first, last):
        add(d, "country", name, "", holiday == "yes", country=country, kept="gregorian")
    order = {"birthday": 0, "hijri": 1, "iran": 2, "country": 3}
    return sorted(found, key=lambda x: (x["date"], order[x["kind"]], x["name"]))


# ── on the page ──────────────────────────────────────────────────────────────

def stamped(e: ET.Element, d: date, seen: Dict) -> ET.Element:
    from .timespace import GREGORIAN, MONTHS, WEEKDAYS, persian, to_jalali, weekday
    y, m, jd = to_jalali(d)
    hy, hm, hd = to_hijri(d, seen)
    e.set("date", d.isoformat())
    e.set("weekday", WEEKDAYS[weekday(d)][0])
    e.set("g", str(d.day))
    e.set("gmonth", GREGORIAN[d.month - 1][:3])
    e.set("gyear", str(d.year))
    e.set("j", str(jd))
    e.set("jmonth", MONTHS[m - 1][0])
    e.set("jmonthfa", MONTHS[m - 1][1])
    e.set("jyear", str(y))
    e.set("jfa", persian(jd))
    e.set("jyearfa", persian(y))
    e.set("h", str(hd))
    e.set("hmonth", HIJRI_MONTHS[hm - 1][0])
    e.set("hmonthfa", HIJRI_MONTHS[hm - 1][1])
    e.set("hyear", str(hy))
    e.set("hfa", persian(hd))
    e.set("hyearfa", persian(hy))
    return e


def ring(year: int, seen: Dict) -> ET.Element:
    """One Jalali year, with where the Hijri months and days of note fall in it."""
    from .timespace import nowruz, persian
    first, last = nowruz(year), nowruz(year + 1) - DAY
    e = ET.Element("ring", year=str(year), persian=persian(year), days=str((last - first).days + 1),
                   hijri=f"{to_hijri(first, seen)[0]}–{to_hijri(last, seen)[0]}")
    for hy in range(to_hijri(first, seen)[0], to_hijri(last, seen)[0] + 1):
        for m, kind, name in ((9, "Ramadan", "رمضان"), (1, "Muharram", "محرم تا عاشورا")):
            a = month_first(hy, m, seen)
            b = a + (10 if m == 1 else hijri_month_days(hy, m, seen)) * DAY - DAY
            a, b = max(a, first), min(b, last)
            if a <= b:
                ET.SubElement(e, "arc", kind=kind, name=name, year=persian(hy),
                              date=a.isoformat(), days=str((b - a).days + 1), **{"from": str((a - first).days)})
        for m, d, name, holiday in ((10, 1, "Feast of breaking the fast", 1), (12, 10, "Feast of the Sacrifice", 1), (7, 13, "Father's Day", 0),
                                    (6, 20, "Mother's Day", 0)):
            x = from_hijri(hy, m, d, seen)
            if first <= x <= last:
                ET.SubElement(e, "mark", name=name, date=x.isoformat(), **{"from": str((x - first).days)})
    return e


def answer(what: str):
    """GET /time/occasions, and the birthdays as birthdays.csv or birthdays.ics to keep."""
    if what == "birthdays.csv":
        return csv_text().encode(), "text/csv"
    if what == "birthdays.ics":
        return ics_text().encode(), "text/calendar"
    if what:
        raise KeyError(f"occasions/{what}")
    from .timespace import MONTHS, from_jalali, month_days, nowruz, to_jalali, today
    seen, now = observed(), today()
    year = to_jalali(now)[0]
    first = nowruz(year)
    doc = ET.Element("occasions", year=str(year), days=str((nowruz(year + 1) - first).days),
                     today=str((now - first).days))
    stamped(ET.SubElement(doc, "now"), now, seen)
    for m in range(1, 13):
        ET.SubElement(doc, "month", name=MONTHS[m - 1][0], fa=MONTHS[m - 1][1], days=str(month_days(year, m)),
                      **{"from": str((from_jalali(year, m, 1) - first).days)})
    for x in between(first, nowruz(year + 1) - DAY):        # this turn, for the circle
        ET.SubElement(doc, "dot", kind=x["kind"], name=x["name"], date=x["date"].isoformat(),
                      holiday=x["holiday"], country=x.get("country", ""), **{"from": str((x["date"] - first).days)})
    for y in range(year - 3, year + 4):                     # the spiral: seven turns, the middle one this
        r = ring(y, seen)
        if y == year:
            r.set("now", "yes")
        doc.append(r)
    ahead = ET.SubElement(doc, "ahead")
    for x in between(now, now + 365 * DAY):
        e = stamped(ET.SubElement(ahead, "occasion", kind=x["kind"], name=x["name"], fa=x["fa"]), x["date"], seen)
        e.set("in", str((x["date"] - now).days))
        for k in ("holiday", "kept", "notes", "remembered", "country"):
            if x.get(k):
                e.set(k, x[k])
    for c in holiday_calendars():
        ET.SubElement(doc, "holidays", name=c.get("name"), id=c.get("id"), taken=c.get("taken"),
                      first=c.get("first"), last=c.get("last"))
    people = ET.SubElement(doc, "people", count=str(len(birthdays())))
    for p in birthdays().findall("person"):
        ET.SubElement(people, "person", name=p.get("name"), calendar=p.get("calendar"), day=day_name(p),
                      notes=p.get("notes", ""))
    return doc


def page() -> ET.Element:
    """GET /time/birthdays: everyone kept, by the next time their day comes round."""
    from .timespace import today
    seen, now = observed(), today()
    nxt = {}
    for x in between(now, now + 366 * DAY):
        if x["kind"] == "birthday":
            nxt.setdefault(x["name"], x["date"])
    doc = ET.Element("birthdays")
    for p in sorted(birthdays().findall("person"), key=lambda p: nxt.get(p.get("name"), date.max)):
        e = ET.SubElement(doc, "person", name=p.get("name"), calendar=p.get("calendar"), day=day_name(p),
                          notes=p.get("notes", ""))
        if p.get("name") in nxt:
            stamped(e, nxt[p.get("name")], seen)
            e.set("in", str((nxt[p.get("name")] - now).days))
    return doc


def asked(ask: Dict[str, str]) -> ET.Element:
    """POST /time: {birthday, day, notes, was} keeps one; {forget} lets one go."""
    if ask.get("forget"):
        forget(ask["forget"])
        return ET.Element("forgotten", name=ask["forget"])
    return remember(ask.get("birthday", ""), ask.get("day", ""), ask.get("calendar", ""), ask.get("notes", ""),
                    ask.get("was", ""))


# ── to keep: CSV and iCalendar ───────────────────────────────────────────────

def csv_text() -> str:
    from .timespace import MONTHS, persian, to_jalali, today
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["Name", "Notes", "Calendar", "Month", "Day", "Remembered as", "Next", "Next, Jalali"])
    soon = {}
    for x in between(today(), today() + 366 * DAY):
        if x["kind"] == "birthday":
            soon.setdefault(x["name"], x["date"])
    for p in birthdays().findall("person"):
        nxt = soon.get(p.get("name"))
        jy, jm, jd = to_jalali(nxt) if nxt else (0, 0, 0)
        w.writerow([p.get("name"), p.get("notes", ""), p.get("calendar"), p.get("month"), p.get("day"),
                    day_name(p), nxt.isoformat() if nxt else "",
                    f"{persian(jd)} {MONTHS[jm - 1][1]} {persian(jy)}" if nxt else ""])
    return out.getvalue()


def ics_text(years: int = 10) -> str:
    """A Gregorian birthday repeats by itself; a Jalali one is written out year by year, as no calendar app knows Jalali."""
    from .timespace import from_jalali, month_days, to_jalali, today
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//singine//occasions//EN", "X-WR-CALNAME:Birthdays"]

    def event(uid: str, d: date, title: str, extra: List[str]) -> None:
        lines.extend(["BEGIN:VEVENT", f"UID:{uid}@singine.local", f"DTSTAMP:{today():%Y%m%d}T000000Z",
                      f"DTSTART;VALUE=DATE:{d:%Y%m%d}", f"DTEND;VALUE=DATE:{d + DAY:%Y%m%d}",
                      "SUMMARY:" + title.replace(",", "\\,").replace(";", "\\;"), *extra, "TRANSP:TRANSPARENT",
                      "END:VEVENT"])

    for p in birthdays().findall("person"):
        key = re.sub(r"[^a-z0-9]+", "-", p.get("name").lower())
        m, d = int(p.get("month")), int(p.get("day"))
        title = f"{p.get('name')}'s birthday ({day_name(p)})"
        if p.get("calendar") == "gregorian":
            start = date(2000, m, d)
            event(key, start, title, ["RRULE:FREQ=YEARLY"])
        else:
            y0 = to_jalali(today())[0]
            for y in range(y0, y0 + years):
                event(f"{key}-{y}", from_jalali(y, m, min(d, month_days(y, m))), title, [])
    lines.append("END:VCALENDAR")
    return "\r\n".join(lines) + "\r\n"


# ── commands ─────────────────────────────────────────────────────────────────

def cmd(args: argparse.Namespace) -> int:
    from .timespace import today
    import sys
    try:
        what = getattr(args, "birthday_command", None) or getattr(args, "holidays_command", None)
        if args.calendar_command == "holidays":
            if what == "add" or what == "refresh":
                names = [args.calendar] if what == "add" else [c.get("id") for c in holiday_calendars()]
                for cid in names:
                    c, n = take_holidays(cid, getattr(args, "name", "") or "")
                    print(f"{c.get('name')}: {n} days, {c.get('first')} to {c.get('last')}")
            elif what == "remove":
                drop_holidays(args.calendar)
                print(f"{args.calendar} is off the circle")
            else:
                for c in holiday_calendars():
                    print(f"{c.get('name')}: {c.get('id')}, read on {c.get('taken')}, {c.get('first')} to {c.get('last')}")
            return 0
        if args.calendar_command == "birthday":
            if what == "add":
                p = remember(args.name, " ".join(args.day), args.calendar or "", args.notes or "")
                print(f"{p.get('name')}: {day_name(p)}, by the {p.get('calendar')} calendar")
            elif what == "remove":
                forget(args.name)
                print(f"{args.name}'s birthday is forgotten")
            elif what == "export":
                text = ics_text() if args.file.endswith(".ics") else csv_text()
                Path(args.file).expanduser().write_text(text, encoding="utf-8")
                print(f"Wrote {args.file}")
            else:
                for p in birthdays().findall("person"):
                    rel = f" ({p.get('notes')})" if p.get("notes") else ""
                    print(f"{p.get('name')}{rel}: {day_name(p)}, {p.get('calendar')}")
        else:
            kinds = args.kind or list(KINDS)
            for x in between(today(), today() + args.days * DAY):
                if x["kind"] in kinds:
                    star = " *" if x["holiday"] else ""
                    print(f"{x['date']}  {hijri_text(x['date']):<28} {x['kind']:<9} {x['name']}{star}")
    except (Refused, OSError, ValueError) as exc:
        print(f"singine: {exc}", file=sys.stderr)
        return 1
    return 0


def add_parsers(commands: argparse._SubParsersAction) -> None:
    c = commands.add_parser("occasions", help="Birthdays, and the days Iran observes by the Jalali and the Hijri calendar")
    c.add_argument("--days", type=int, default=60, help="how far ahead (default 60)")
    c.add_argument("--kind", action="append", choices=list(KINDS))
    c.set_defaults(func=cmd)
    h = commands.add_parser("holidays", help="Holidays of other countries, from Google's public holiday calendars")
    h.set_defaults(func=cmd, holidays_command=None)
    hs = h.add_subparsers(dest="holidays_command")
    a = hs.add_parser("add", help="singine calendar holidays add be --name Belgium")
    a.add_argument("calendar", help="a country code (be), or the calendar's id: en.be#holiday@group.v.calendar.google.com")
    a.add_argument("--name", help="what the page calls it")
    hs.add_parser("refresh", help="Read every holiday calendar again")
    hs.add_parser("list", help="The holiday calendars on the circle")
    r = hs.add_parser("remove", help="Take a holiday calendar off the circle")
    r.add_argument("calendar")
    b = commands.add_parser("birthday", help="The birthdays of the people in your life, each in their own calendar")
    b.set_defaults(func=cmd, birthday_command=None)
    bs = b.add_subparsers(dest="birthday_command")
    a = bs.add_parser("add", help="Remember a birthday: singine calendar birthday add Parisa ۱۳ تیر (or 13 Tir)")
    a.add_argument("name")
    a.add_argument("day", nargs="+", help="۱۳ تیر or 13 Tir, Dec 31, or 4-13 with --calendar")
    a.add_argument("--calendar", choices=("jalali", "gregorian"))
    a.add_argument("--notes", help="anything to remember about them")
    bs.add_parser("list", help="Everyone, and the day they remember")
    r = bs.add_parser("remove", help="Forget a birthday")
    r.add_argument("name")
    e = bs.add_parser("export", help="Write the birthdays to keep: FILE.csv or FILE.ics")
    e.add_argument("file")
