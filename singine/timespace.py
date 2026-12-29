"""The time space: years, seasons, months, weeks and days, in the Gregorian and the Jalali calendar.

Time is a circle: a year has four seasons, the next year has them again. The
Jalali year is the circle here, since it starts at the spring equinox and its
quarters are the seasons. Weeks start on Saturday.

Three things sit on the circle:
  stations   what the calendars themselves bring back: Nowruz, Yalda night, a new season
  routines   events from your calendar, read from an export (.ics, or the life engine's CSV)
  topics     a topic's <when> elements, kept in its own document (topicspace.py): on a day,
             a week or a season, once or again on every turn

Of calendar events only the title, the times and the recurrence are kept; notes,
guests and places are not.
"""

from __future__ import annotations

import argparse
import csv
import fcntl
import hashlib
import io
import os
import re
import sys
import xml.etree.ElementTree as ET
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Tuple
from zoneinfo import ZoneInfo

from . import message, topicspace
from .message import Refused

DAY = timedelta(days=1)
SEASONS = (("Spring", "Bahar", "بهار"), ("Summer", "Tabestan", "تابستان"),
           ("Autumn", "Paeez", "پاییز"), ("Winter", "Zemestan", "زمستان"))
MONTHS = (("Farvardin", "فروردین"), ("Ordibehesht", "اردیبهشت"), ("Khordad", "خرداد"), ("Tir", "تیر"),
          ("Mordad", "مرداد"), ("Shahrivar", "شهریور"), ("Mehr", "مهر"), ("Aban", "آبان"), ("Azar", "آذر"),
          ("Dey", "دی"), ("Bahman", "بهمن"), ("Esfand", "اسفند"))
GREGORIAN = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
             "November", "December")
WEEKDAYS = (("Saturday", "شنبه"), ("Sunday", "یکشنبه"), ("Monday", "دوشنبه"), ("Tuesday", "سه‌شنبه"),
            ("Wednesday", "چهارشنبه"), ("Thursday", "پنجشنبه"), ("Friday", "جمعه"))
KINDS = ("day", "week", "season")
REPEATS = {"": "once", "weekly": "every week", "yearly-jalali": "every year, by the Jalali date",
           "yearly-gregorian": "every year, by the Gregorian date"}
YEARS = range(1300, 1473)       # where the 33-year rule below agrees with the calendar in use
FRAME = "Planning"              # the stream around the others; it gets no colour
SLOTS = 8                       # colours there are


# ── the Jalali calendar ──────────────────────────────────────────────────────

LEAP = (1, 5, 9, 13, 17, 22, 26, 30)            # years of a 33-year round that have 366 days


def _days_before(year: int) -> int:
    rounds, rest = divmod(year, 33)
    return 365 * year + 8 * rounds + sum(r < rest for r in LEAP)


EPOCH = date(2026, 3, 21).toordinal() - _days_before(1405)


def nowruz(year: int) -> date:
    if year not in YEARS:
        raise Refused(f"singine knows the Jalali years {YEARS[0]} to {YEARS[-1]}.")
    return date.fromordinal(EPOCH + _days_before(year))


def is_leap(year: int) -> bool:
    return year % 33 in LEAP


def month_days(year: int, month: int) -> int:
    return 31 if month <= 6 else 30 if month < 12 or is_leap(year) else 29


def from_jalali(year: int, month: int, day: int) -> date:
    if not (1 <= month <= 12 and 1 <= day <= month_days(year, month)):
        raise Refused(f"There is no {year}-{month:02}-{day:02} in the Jalali calendar.")
    return nowruz(year) + timedelta(days=31 * (month - 1) - max(0, month - 7) + day - 1)


def to_jalali(d: date) -> Tuple[int, int, int]:
    year = d.year - 621
    if d < nowruz(year):
        year -= 1
    n = (d - nowruz(year)).days
    return (year, n // 31 + 1, n % 31 + 1) if n < 186 else (year, (n - 186) // 30 + 7, (n - 186) % 30 + 1)


def persian(n) -> str:
    return str(n).translate({ord("0") + i: 0x06F0 + i for i in range(10)})


def read_date(text: str) -> date:
    """A day in either calendar: 2026-12-21, 1405-09-30, ۱۴۰۵/۹/۳۰, today, tomorrow."""
    words = "".join(str(ord(c) - 0x06F0) if "۰" <= c <= "۹" else str(ord(c) - 0x0660) if "٠" <= c <= "٩" else c
                    for c in text.strip().lower())
    if words in ("", "today", "tomorrow"):
        return today() + (DAY if words == "tomorrow" else timedelta())
    found = re.fullmatch(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", words)
    if not found:
        raise Refused(f"“{text[:40]}” is not a date. Write year-month-day, such as 2026-12-21 or 1405-09-30.")
    y, m, d = map(int, found.groups())
    if y < 1700:
        return from_jalali(y, m, d)
    try:
        found = date(y, m, d)
    except ValueError:
        raise Refused(f"There is no {y}-{m:02}-{d:02}.")
    if not nowruz(YEARS[1]) <= found < nowruz(YEARS[-2]):
        raise Refused("That date is too far away.")
    return found


def today() -> date:
    return topicspace.today()


# ── time entities: where a day belongs ───────────────────────────────────────

def weekday(d: date) -> int:
    """0 is Saturday."""
    return (d.weekday() + 2) % 7


def saturday(d: date) -> date:
    return d - weekday(d) * DAY


def season_of(d: date) -> Tuple[int, int]:
    year, month, _ = to_jalali(d)
    return year, (month - 1) // 3 + 1


def season_first(year: int, n: int) -> date:
    return from_jalali(year, 3 * n - 2, 1)


def turn(year: int, n: int, by: int = 1) -> Tuple[int, int]:
    """The season `by` seasons further on the circle."""
    years, rest = divmod(n - 1 + by, 4)
    return year + years, rest + 1


def start_of(kind: str, d: date) -> date:
    return d if kind == "day" else saturday(d) if kind == "week" else season_first(*season_of(d))


def end_of(kind: str, first: date) -> date:
    if kind == "season":
        return season_first(*turn(*season_of(first))) - DAY
    return first + (6 if kind == "week" else 0) * DAY


def again(d: date, years: int, calendar: str) -> date:
    """The same date in another year; the 30th of Esfand and 29 February move back a day when there is none."""
    if calendar == "jalali":
        y, m, day = to_jalali(d)
        return from_jalali(y + years, m, min(day, month_days(y + years, m)))
    try:
        return d.replace(year=d.year + years)
    except ValueError:
        return d.replace(year=d.year + years, day=28)


def stations(first: date, last: date) -> List[Tuple[date, str, str, str]]:
    """(day, name, Persian name, kind) of the fixed points on the circle, and the occasions (occasions.py)."""
    found = []
    for y in range(to_jalali(first)[0], to_jalali(last)[0] + 1):
        esfand = from_jalali(y, 12, month_days(y, 12))
        wednesday = esfand - (weekday(esfand) - 4) % 7 * DAY
        found.append((wednesday - DAY, "Chaharshanbe Suri", "چهارشنبه‌سوری", "iran"))
    for y in range(first.year, last.year + 1) if not occasions.holiday_calendars() else ():
        found += [(date(y, 1, 1), "New Year", "", "gregorian"), (date(y, 12, 25), "Christmas", "", "gregorian")]
    found += [(x["date"], x["name"], x["fa"], x["kind"]) for x in occasions.between(first, last)]
    return sorted(x for x in found if first <= x[0] <= last)


# ── routines and appointments: what your calendar holds ──────────────────────

def store() -> Path:
    return message.home("singine") / "time" / "calendar.xml"


def calendar() -> ET.Element:
    try:
        return ET.parse(store()).getroot()
    except FileNotFoundError:
        return ET.Element("calendar")


def rule(text: str) -> Dict[str, str]:
    return dict(part.split("=", 1) for part in text.upper().split(";") if "=" in part)


KNOWN = {"FREQ", "INTERVAL", "BYDAY", "UNTIL", "COUNT", "WKST", "BYMONTHDAY", "BYMONTH"}
ICS_DAYS = ("MO", "TU", "WE", "TH", "FR", "SA", "SU")


def understood(r: Dict[str, str]) -> bool:
    if not r:
        return True
    freq, by = r.get("FREQ"), r.get("BYDAY", "")
    plain = all(x in ICS_DAYS for x in by.split(",")) if by else True
    return (set(r) <= KNOWN and freq in ("DAILY", "WEEKLY", "MONTHLY", "YEARLY")
            and r.get("INTERVAL", "1").isdigit() and int(r.get("INTERVAL", "1")) > 0
            and ("BYMONTH" not in r or (freq == "YEARLY" and r["BYMONTH"].isdigit()))
            and (not by or (freq in ("DAILY", "WEEKLY") and plain)
                 or (freq == "MONTHLY" and "BYMONTHDAY" not in r
                     and all(re.fullmatch(r"(-?[1-5])?(MO|TU|WE|TH|FR|SA|SU)", x) for x in by.split(","))))
            and (r.get("BYMONTHDAY", "1").lstrip("-").isdigit()
                 and ("BYMONTHDAY" not in r or freq in ("MONTHLY", "YEARLY"))))


def recurs_on(r: Dict[str, str], start: date, d: date) -> bool:
    """Does the rule, starting on `start`, name day `d`? UNTIL and COUNT are settled at import."""
    if d < start:
        return False
    if not r:
        return d == start
    n, freq, by = int(r.get("INTERVAL", "1")), r["FREQ"], [x for x in r.get("BYDAY", "").split(",") if x]
    code = ICS_DAYS[d.weekday()]
    if freq == "DAILY":
        return (d - start).days % n == 0 and (not by or code in by)
    if freq == "WEEKLY":
        first = ICS_DAYS.index(r.get("WKST", "MO"))
        monday = [x - (x.weekday() - first) % 7 * DAY for x in (start, d)]
        return (monday[1] - monday[0]).days // 7 % n == 0 and code in (by or [ICS_DAYS[start.weekday()]])
    length = ((d.replace(day=1) + 31 * DAY).replace(day=1) - DAY).day
    wanted = int(r.get("BYMONTHDAY", start.day))
    on_day = d.day == (wanted if wanted > 0 else length + 1 + wanted)
    if freq == "YEARLY":
        return (d.year - start.year) % n == 0 and d.month == int(r.get("BYMONTH", start.month)) and on_day
    if ((d.year - start.year) * 12 + d.month - start.month) % n:
        return False
    if by:
        places = {code, f"{(d.day - 1) // 7 + 1}{code}", f"-{(length - d.day) // 7 + 1}{code}"}
        return bool(places & set(by))
    return on_day


def stream_of(title: str, recurs: bool) -> Tuple[str, str]:
    """“Podcast: recording” is the stream Podcast; a routine without a colon is its own stream."""
    stream, colon, rest = title.partition(": ")
    if colon and 0 < len(stream) <= 30 and rest.strip():
        return stream.strip(), rest.strip()
    return (title, "") if recurs and len(title) <= 30 else ("Other", title)


def local(at: datetime, zone: str) -> datetime:
    """The time on this machine's clock; a time without a zone is already that."""
    return at.replace(tzinfo=ZoneInfo(zone)).astimezone().replace(tzinfo=None) if zone else at


def occurrences(events: List[ET.Element], first: date, last: date) -> Iterator[Tuple[datetime, datetime, ET.Element]]:
    """(start, end, event) of everything that touches first..last, on this machine's clock."""
    for e in events:
        start, end = datetime.fromisoformat(e.get("start")), datetime.fromisoformat(e.get("end"))
        r, length = rule(e.get("rrule", "")), end - start
        until = date.fromisoformat(e.get("until")) if e.get("until") else date.max
        except_for = set(e.get("except", "").split())
        # the event's own zone may be a day off from here, and a long event starts before it touches
        d = max(first - DAY - timedelta(days=length.days + 1), start.date())
        while d <= min(last + DAY, until if r else start.date()):
            if recurs_on(r, start.date(), d) and d.isoformat() not in except_for:
                a = local(datetime.combine(d, start.time()), e.get("zone", ""))
                if a.date() <= last and a + length > datetime.combine(first, time()):
                    yield a, a + length, e
            d += DAY


def new_event(key: str, title: str, start: datetime, end: datetime, zone: str = "", rrule: str = "",
              skip: Optional[set] = None, allday: bool = False, free: bool = False) -> Optional[ET.Element]:
    r = rule(rrule)
    if not understood(r):
        return None
    if end < start:
        end = start
    e = ET.Element("event", key=key, title=" ".join(title.split())[:300] or "(no title)",
                   start=start.isoformat(timespec="minutes"), end=end.isoformat(timespec="minutes"))
    if zone:
        e.set("zone", zone)
    if r:
        e.set("rrule", ";".join(f"{k}={v}" for k, v in r.items() if k not in ("UNTIL", "COUNT")))
        if "UNTIL" in r:
            u = r["UNTIL"]
            last = datetime.strptime(u[:8], "%Y%m%d")
            if "T" in u:
                last = datetime.strptime(u[:15], "%Y%m%dT%H%M%S")
                if u.endswith("Z"):
                    last = last.replace(tzinfo=timezone.utc).astimezone(ZoneInfo(zone) if zone else None).replace(tzinfo=None)
                if last.time() < start.time():
                    last -= DAY
            e.set("until", last.date().isoformat())
        elif "COUNT" in r:
            left, d = int(r["COUNT"]), start.date()
            for _ in range(366 * 60):
                left -= recurs_on(r, start.date(), d)
                if left <= 0:
                    break
                d += DAY
            e.set("until", d.isoformat())
    if skip:
        e.set("except", " ".join(sorted(skip)))
    if allday:
        e.set("allday", "yes")
    if free:
        e.set("free", "yes")
    return e


def read_csv(text: str) -> Tuple[List[ET.Element], int]:
    """The life engine's calendar-events.csv: Event, Calendar, RRULE, First start (ZONE), End, Event ID."""
    found, skipped = [], 0
    for row in csv.DictReader(io.StringIO(text)):
        at = next((k for k in row if k and k.startswith("First start")), None)
        if not at or not row.get("Event"):
            raise Refused("That CSV has no columns Event and First start.")
        start = datetime.fromisoformat(row[at])
        end = datetime.combine(start.date(), time.fromisoformat(row["End"]))
        zone = re.search(r"\((.+)\)", at)
        e = new_event(key_of(row.get("Event ID") or row["Event"] + row[at]), row["Event"], start, end,
                      zone.group(1) if zone else "", row.get("RRULE") or "")
        found += [e] if e is not None else []
        skipped += e is None
    return found, skipped


def key_of(uid: str) -> str:
    return uid.strip().removesuffix("@google.com")


def read_ics(text: str) -> Tuple[List[ET.Element], int, str]:
    """An iCalendar file, as Apple and Google Calendar export it."""
    lines = re.sub(r"\r?\n[ \t]", "", text).splitlines()
    name, blocks, block, depth = "", [], None, 0
    for line in lines:
        head, _, value = line.partition(":")
        while head.count('"') % 2:                      # a colon inside a quoted parameter
            more, _, value = value.partition(":")
            head += ":" + more
        tag, *given = head.split(";")
        tag = tag.upper()
        params = dict(g.upper().split("=", 1)[:1] + g.split("=", 1)[1:] for g in given if "=" in g)
        if tag == "BEGIN":
            if block is not None:
                depth += 1                              # an alarm inside the event
            elif value.upper() == "VEVENT":
                block = []
        elif tag == "END" and block is not None:
            if depth:
                depth -= 1
            else:
                blocks.append(block)
                block = None
        elif block is not None and not depth:
            block.append((tag, params, value))
        elif tag == "X-WR-CALNAME":
            name = value

    def when(params, value) -> Tuple[datetime, str, bool]:
        if len(value) == 8:
            return datetime.strptime(value, "%Y%m%d"), "", True
        at = datetime.strptime(value[:15], "%Y%m%dT%H%M%S")
        if value.endswith("Z"):
            return at, "UTC", False
        zone = params.get("TZID", "").strip('"')
        try:
            ZoneInfo(zone) if zone else None
        except (KeyError, ValueError, OSError):
            raise Refused(f"singine does not know the time zone {zone}.")
        return at, zone, False

    def in_zone(given: Tuple[datetime, str, bool], zone: str) -> str:
        at, own, allday = given
        if own and zone and own != zone:
            at = at.replace(tzinfo=ZoneInfo(own)).astimezone(ZoneInfo(zone))
        return at.date().isoformat()

    found, skipped, changed = [], 0, {}
    masters = []
    for b in blocks:
        one = {tag: (params, value) for tag, params, value in b}
        if "DTSTART" not in one:
            skipped += 1
            continue
        uid = key_of(one.get("UID", ({}, hashlib.sha256(repr(b).encode()).hexdigest()[:16]))[1])
        try:
            start, zone, allday = when(*one["DTSTART"])
            if "DTEND" in one:
                at, own, _ = when(*one["DTEND"])
                end = at if own == zone or not (own and zone) else \
                    at.replace(tzinfo=ZoneInfo(own)).astimezone(ZoneInfo(zone)).replace(tzinfo=None)
            else:
                end = start + (duration(one["DURATION"][1]) if "DURATION" in one else DAY if allday else timedelta())
            moved = when(*one["RECURRENCE-ID"]) if "RECURRENCE-ID" in one else None
            skip = [when(params, v) for tag, params, value in b if tag == "EXDATE" for v in value.split(",")]
        except (Refused, ValueError):
            skipped += 1
            continue
        if moved:
            changed.setdefault(uid, []).append(moved)
            uid += "/" + in_zone(moved, zone)
        if one.get("STATUS", ({}, ""))[1].upper() == "CANCELLED":
            continue
        title = re.sub(r"\\([,;\\nN])", lambda m: " " if m.group(1) in "nN" else m.group(1),
                       one.get("SUMMARY", ({}, ""))[1])
        masters.append((uid, title, start, end, zone, "" if moved else one.get("RRULE", ({}, ""))[1], skip, allday,
                        one.get("TRANSP", ({}, ""))[1].upper() == "TRANSPARENT"))
    for uid, title, start, end, zone, rrule, skip, allday, free in masters:
        without = {in_zone(x, zone) for x in skip + changed.get(uid, [])}
        try:
            e = new_event(uid, title, start, end, zone, rrule, without, allday, free)
        except ValueError:
            e = None
        found += [e] if e is not None else []
        skipped += e is None
    return found, skipped, name.strip()


def duration(text: str) -> timedelta:
    found = re.fullmatch(r"\+?P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?", text.strip())
    if not found:
        raise ValueError(text)
    w, d, h, m, s = (int(x or 0) for x in found.groups())
    return timedelta(weeks=w, days=d, hours=h, minutes=m, seconds=s)


def take_in(files: List[Path]) -> List[Tuple[str, int, int]]:
    """Read calendar files; each replaces what an earlier import of the same name brought."""
    said = []
    for file in files:
        text = file.read_text(encoding="utf-8-sig")
        if "BEGIN:VCALENDAR" in text[:2000].upper():
            events, skipped, name = read_ics(text)
        elif file.suffix.lower() == ".csv":
            (events, skipped), name = read_csv(text), ""
        else:
            raise Refused(f"{file.name} is neither an .ics calendar nor a .csv.")
        name = name or file.stem
        take_source(name, events)
        said.append((name, len(events), skipped))
    return said


def take_source(name: str, events: List[ET.Element]) -> None:
    """These are now the events of the calendar `name`; none takes the calendar away."""
    path = store()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(path.with_name(".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        doc = calendar()
        keys = {e.get("key").partition("/")[0] for e in events}
        for old in doc.findall("source"):
            for e in [e for e in old if e.get("key").partition("/")[0] in keys]:
                old.remove(e)                           # the same event from another file: the newest counts
            if old.get("name") == name or not len(old):
                doc.remove(old)
        if events:
            ET.SubElement(doc, "source", name=name, taken=topicspace.stamp()).extend(events)
        known = [s.get("name") for s in doc.iter("stream")]
        for e in doc.iter("event"):                     # a stream keeps its place, and so its colour
            stream = stream_of(e.get("title"), bool(e.get("rrule")))[0]
            if e.get("rrule") and stream not in known + [FRAME, "Other"]:
                known.append(stream)
                ET.SubElement(doc, "stream", name=stream)
        ET.indent(doc)
        temporary = path.with_suffix(".tmp")
        with open(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as f:
            f.write(ET.tostring(doc, encoding="utf-8", xml_declaration=True) + b"\n")
        temporary.replace(path)


def in_words(rrule: str) -> str:
    r = rule(rrule)
    if not r:
        return "once"
    n, freq = int(r.get("INTERVAL", "1")), r["FREQ"]
    unit = {"DAILY": "day", "WEEKLY": "week", "MONTHLY": "month", "YEARLY": "year"}[freq]
    often = f"every {unit}" if n == 1 else f"every other {unit}" if n == 2 else f"every {n} {unit}s"
    names = {c: WEEKDAYS[(i + 2) % 7][0] for i, c in enumerate(ICS_DAYS)}
    days = sorted((x for x in r.get("BYDAY", "").split(",") if x in names), key=lambda x: (ICS_DAYS.index(x) + 2) % 7)
    if freq == "WEEKLY" and days:
        listed = " and ".join([", ".join(names[x] for x in days[:-1])] * (len(days) > 1) + [names[days[-1]]])
        return f"every {listed}" if n == 1 else f"{often}, {listed}"
    return often


# ── topics on the circle ─────────────────────────────────────────────────────

def put(space: topicspace.Space, tid: str, kind: str, day: str, repeat: str = "") -> ET.Element:
    """Assign a topic to a day, a week or a season."""
    if kind not in KINDS:
        raise Refused("A topic goes on a day, a week or a season.")
    if repeat not in REPEATS:
        raise Refused(f"A topic repeats {', '.join(x for x in REPEATS if x)}, or not at all.")
    if repeat == "weekly" and kind != "day":
        raise Refused("Only a day can come back every week.")
    if kind == "season" and repeat:
        repeat = "yearly-jalali"                        # a season is the same one in both calendars
    first = start_of(kind, read_date(day))
    wid = hashlib.sha256(f"{kind}|{first}|{repeat}".encode()).hexdigest()[:8]
    with space.locked():
        topic = space.load(tid)
        if topic.get("status") not in topicspace.OPEN:
            raise Refused(f"“{topic.findtext('title')}” is done.")
        if any(w.get("id") == wid for w in topic.findall("when")):
            raise Refused(f"“{topic.findtext('title')}” is already there.")
        w = ET.Element("when", id=wid, kind=kind, date=first.isoformat())
        if repeat:
            w.set("repeat", repeat)
        with undo.transaction(space, [topic], f"{topic.findtext('title')}: put on {label(w)}"):
            topic.append(w)
            topicspace.log(topic, "when", f"Put on {label(w)}")
    return topic


def take_off(space: topicspace.Space, tid: str, wid: str) -> ET.Element:
    with space.locked():
        topic = space.load(tid)
        w = next((w for w in topic.findall("when") if w.get("id") == wid), None)
        if w is None:
            raise KeyError(f"That topic has no date {wid}")
        with undo.transaction(space, [topic], f"{topic.findtext('title')}: taken off {label(w)}"):
            topicspace.log(topic, "when", f"Taken off {label(w)}")
            topic.remove(w)
    return topic


def both(d: date) -> str:
    y, m, day = to_jalali(d)
    return f"{WEEKDAYS[weekday(d)][0]} {d.day} {GREGORIAN[d.month - 1]} {d.year}, {persian(day)} {MONTHS[m - 1][1]} {persian(y)}"


def often(w: ET.Element) -> str:
    """How a topic's <when> comes back; a season is the same one in both calendars."""
    return "every year" if w.get("kind") == "season" else REPEATS[w.get("repeat")]


def clock(at: str) -> str:
    """10:00, on this machine's clock."""
    return datetime.fromisoformat(at).astimezone().strftime("%H:%M")


def label(w: ET.Element) -> str:
    """A topic's <when> in words."""
    first = date.fromisoformat(w.get("date"))
    if w.get("kind") == "season":
        y, n = season_of(first)
        text = f"{SEASONS[n - 1][0]} {y}"
    else:
        text = ("the week of " if w.get("kind") == "week" else "") + both(first)
        text += f", {clock(w.get('start'))} to {clock(w.get('end'))}" if w.get("start") else ""
    return text + (f", and {often(w)}" if w.get("repeat") else "")


def placed(topics: List[ET.Element], first: date, last: date) -> List[Tuple[str, date, ET.Element, ET.Element]]:
    """(kind, first day, topic, when) of every topic on a day, week or season that begins in first..last."""
    found = []
    for topic in topics:
        whens = topic.findall("when")
        if topic.get("due") and topic.get("status") in topicspace.OPEN:     # a recurring topic that comes back
            whens.append(ET.Element("when", id="due", kind="day", date=topic.get("due")))
        for w in whens:
            kind, start, repeat = w.get("kind"), date.fromisoformat(w.get("date")), w.get("repeat", "")
            if repeat == "weekly":
                d = max(start, first + (weekday(start) - weekday(first)) % 7 * DAY)
                days = [d + 7 * i * DAY for i in range(max(0, (last - d).days // 7 + 1))]
            elif repeat:
                name = repeat.partition("-")[2]
                days = [start_of(kind, again(start, y, name))
                        for y in range(max(0, first.year - start.year - 1), last.year - start.year + 2)]
            else:
                days = [start]
            found += [(kind, d, topic, w) for d in dict.fromkeys(days) if first <= d <= last]
    return sorted(found, key=lambda x: (x[1], x[3].get("start", ""), x[2].findtext("title") or ""))


# ── XML: what silkpage draws ─────────────────────────────────────────────────

def entity(tag: str, kind: str, first: date, last: date) -> ET.Element:
    """A time entity with its name in both calendars and its place on the circle, in days from Nowruz."""
    y, m, d = to_jalali(first)
    y2, m2, d2 = to_jalali(last)
    now = today()
    key = {"day": first.isoformat(), "week": first.isoformat(), "year": str(y)}.get(kind) or \
        "%d-%d" % season_of(first)
    e = ET.Element(tag, kind=kind, id=key, uri=f"singine:time/{kind}/{key}", first=first.isoformat(),
                   last=last.isoformat(), days=str((last - first).days + 1),
                   **{"from": str((first - nowruz(y)).days)})
    same = f"{first.day} {GREGORIAN[first.month - 1][:3]}" + (f" {first.year}" if first.year != last.year else "")
    e.set("gregorian", f"{first.day} {GREGORIAN[first.month - 1]} {first.year}" if first == last else
          f"{same} to {last.day} {GREGORIAN[last.month - 1][:3]} {last.year}")
    e.set("fa", f"{persian(d)} {MONTHS[m - 1][1]} {persian(y)}" if first == last else
          f"{persian(d)} {MONTHS[m - 1][1]}{f' {persian(y)}' if y != y2 else ''} تا "
          f"{persian(d2)} {MONTHS[m2 - 1][1]} {persian(y2)}")
    e.set("jalali", e.get("fa"))                        # a Jalali date is written in Persian
    e.set("tense", "past" if last < now else "future" if first > now else "now")
    return e


def season_xml(year: int, n: int, tag: str = "season") -> ET.Element:
    first = season_first(year, n)
    e = entity(tag, "season", first, end_of("season", first))
    e.set("n", str(n))
    e.set("year", str(year))
    e.set("name", SEASONS[n - 1][0])
    e.set("latin", SEASONS[n - 1][1])
    e.set("persian", SEASONS[n - 1][2])
    if e.get("tense") == "now":
        e.set("day", str((today() - first).days + 1))
    return e


def week_number(first: date) -> Tuple[int, int]:
    """(Jalali year, n): week 1 is the one with Nowruz in it."""
    year = to_jalali(first + 6 * DAY)[0]
    return year, (first - saturday(nowruz(year))).days // 7 + 1


def week_xml(first: date, tag: str = "week") -> ET.Element:
    e = entity(tag, "week", first, first + 6 * DAY)
    year, n = week_number(first)
    e.set("n", str(n))
    e.set("year", str(year))
    e.set("iso", str((first + 2 * DAY).isocalendar()[1]))       # the ISO week that starts on its Monday
    e.set("season", str(season_of(first + 3 * DAY)[1]))
    return e


def day_xml(d: date, tag: str = "day") -> ET.Element:
    e = entity(tag, "day", d, d)
    y, m, jd = to_jalali(d)
    e.set("weekday", WEEKDAYS[weekday(d)][0])
    e.set("weekdayfa", WEEKDAYS[weekday(d)][1])
    e.set("g", str(d.day))
    e.set("gmonth", GREGORIAN[d.month - 1][:3])
    e.set("j", str(jd))
    e.set("jfa", persian(jd))
    e.set("jmonth", MONTHS[m - 1][0])
    e.set("jmonthfa", MONTHS[m - 1][1])
    e.set("season", "%d-%d" % season_of(d))
    if weekday(d) == 6:
        e.set("rest", "yes")
    for at, name, fa, kind in stations(d, d):
        ET.SubElement(e, "station", name=name, fa=fa, kind=kind)
    n = season_of(d)[1]
    if n > 1 and d == season_first(*season_of(d)):          # spring begins with Nowruz
        ET.SubElement(e, "station", name=f"{SEASONS[n - 1][0]} begins", fa=SEASONS[n - 1][2], season=str(n))
    return e


def topic_xml(parent: ET.Element, kind: str, d: date, topic: ET.Element, w: ET.Element) -> ET.Element:
    e = ET.SubElement(parent, "topic", id=topic.get("id"), when=w.get("id"), kind=kind, date=d.isoformat(),
                      status=topic.get("status", ""), stream=topic.findtext("stream") or "")
    if w.get("repeat"):
        e.set("repeat", often(w))
    if w.get("start"):                                      # a block of the day: planner.py
        e.set("start", clock(w.get("start")))
        e.set("end", clock(w.get("end")))
    e.text = topic.findtext("title")
    return e


class Circle:
    """What is on the circle now: the topics and the calendar, read once for one page."""

    def __init__(self, space: topicspace.Space):
        self.topics, self.calendar = space.snapshot(), calendar()
        self.events = list(self.calendar.iter("event"))
        self.slots = {s.get("name"): str(i + 1) for i, s in enumerate(self.calendar.iter("stream")) if i < SLOTS}

    def event_xml(self, parent: ET.Element, a: datetime, b: datetime, e: ET.Element) -> ET.Element:
        stream, rest = stream_of(e.get("title"), bool(e.get("rrule")))
        x = ET.SubElement(parent, "event", stream=stream, slot=self.slots.get(stream, "0"),
                          start=a.strftime("%H:%M"), end=b.strftime("%H:%M"))
        for name in ("allday", "free"):
            if e.get(name):
                x.set(name, "yes")
        x.text = rest
        return x

    def fill(self, days: Dict[date, ET.Element]) -> None:
        """Put the topics, routines and appointments on these days, a run without gaps."""
        first, last = min(days), max(days)
        for kind, d, topic, w in placed(self.topics, first, last):
            if kind == "day":
                topic_xml(days[d], kind, d, topic, w)
        timed: Dict[date, list] = {d: [] for d in days}
        for a, b, e in occurrences(self.events, first, last):
            for d in days:
                midnight = datetime.combine(d, time())
                if a < midnight + DAY and (b > midnight or a == b >= midnight):
                    if e.get("allday") or b - a >= DAY:
                        self.event_xml(days[d], a, b, e).set("allday", "yes")
                    else:
                        timed[d].append((max(0, (a - midnight).seconds // 60 if a >= midnight else 0),
                                         min(1440, int((b - midnight).total_seconds()) // 60), a, b, e))
        for d, found in timed.items():
            group: list = []                            # events side by side that overlap each other
            for start, end, a, b, e in sorted(found, key=lambda x: (x[0], -x[1], x[4].get("title"))):
                x = self.event_xml(days[d], a, b, e)
                x.set("from", str(start))
                x.set("minutes", str(max(end - start, 15)))
                if group and start >= max(g[0] for g in group):
                    group = []
                lanes = {g[1] for g in group if g[0] > start}
                lane = next(i for i in range(len(lanes) + 1) if i not in lanes)
                group.append((max(end, start + 15), lane, x))
                for _, its, other in group:
                    other.set("lane", str(its))
                    other.set("lanes", str(max(g[1] for g in group) + 1))

    def on(self, kind: str, first: date, parent: ET.Element) -> None:
        """Topics put on a whole week or season."""
        for k, d, topic, w in placed(self.topics, first, first):
            if k == kind:
                topic_xml(parent, kind, d, topic, w)

    def streams(self, days: List[ET.Element], parent: ET.Element) -> None:
        """Planned minutes by stream."""
        total: Dict[Tuple[str, str], int] = {}
        for x in (x for day in days for x in day.findall("event") if not x.get("allday") and not x.get("free")):
            key = (x.get("stream"), x.get("slot"))
            total[key] = total.get(key, 0) + int(x.get("minutes"))
        for (name, slot), minutes in sorted(total.items(), key=lambda x: (x[0][1] == "0", x[0][1], x[0][0])):
            ET.SubElement(parent, "stream", name=name, slot=slot, minutes=str(minutes),
                          hours=f"{minutes / 60:.1f}".rstrip("0").rstrip(".") + " h")

    # one builder per kind of entity
    def year(self, year: int) -> ET.Element:
        first, last = nowruz(year), nowruz(year + 1) - DAY
        e = entity("year", "year", first, last)
        e.set("before", str(year - 1))
        e.set("after", str(year + 1))
        e.set("persian", persian(year))
        if first <= today() <= last:
            e.set("today", str((today() - first).days))
        topics = [x for x in placed(self.topics, first - 6 * DAY, last) if x[3].get("repeat") != "weekly"]
        for n in range(1, 5):
            season = season_xml(year, n)
            for kind, d, topic, w in topics:
                if kind == "season" and d == season_first(year, n):
                    topic_xml(season, kind, d, topic, w)
            e.append(season)
        for m in range(1, 13):
            a = from_jalali(year, m, 1)
            ET.SubElement(e, "month", calendar="jalali", name=MONTHS[m - 1][0], fa=MONTHS[m - 1][1],
                          days=str(month_days(year, m)), **{"from": str((a - first).days)})
        a = first
        while a <= last:
            b = min(last, (a.replace(day=1) + 31 * DAY).replace(day=1) - DAY)
            ET.SubElement(e, "month", calendar="gregorian", name=GREGORIAN[a.month - 1], year=str(a.year),
                          days=str((b - a).days + 1), **{"from": str((a - first).days)})
            a = b + DAY
        w = saturday(first)
        while week_number(w)[0] == year:                # the week with the next Nowruz in it is next year's first
            week = week_xml(w)
            week.set("from", str((w - first).days))
            for kind, d, topic, when in topics:
                if kind != "season" and w <= d <= w + 6 * DAY:
                    topic_xml(week, kind, d, topic, when)
            e.append(week)
            w += 7 * DAY
        for d, name, fa, kind in stations(first, last):
            ET.SubElement(e, "station", name=name, fa=fa, kind=kind, date=d.isoformat(),
                          **{"from": str((d - first).days)})
        self.discs(e, first, last)
        return e

    def discs(self, e: ET.Element, first: date, last: date) -> None:
        """The same turn in the Hijri calendar, and each occasion on the disc of the calendar it keeps."""
        seen = occasions.observed()
        hy, hm, _ = occasions.to_hijri(first, seen)
        a = occasions.month_first(hy, hm, seen)
        while a <= last:
            n = occasions.hijri_month_days(hy, hm, seen)
            b = min(last, a + (n - 1) * DAY)
            ET.SubElement(e, "month", calendar="hijri", name=occasions.HIJRI_MONTHS[hm - 1][0],
                          fa=occasions.HIJRI_MONTHS[hm - 1][1], year=str(hy), days=str((b - max(a, first)).days + 1),
                          **{"from": str((max(a, first) - first).days), "day1": str((max(a, first) - a).days + 1)})
            hy, hm = (hy + 1, 1) if hm == 12 else (hy, hm + 1)
            a = occasions.month_first(hy, hm, seen)
        kept = {"iran": "jalali", "hijri": "hijri", "country": "gregorian"}
        for x in occasions.between(first, last):
            ET.SubElement(e, "occasion", kind=x["kind"], kept=kept.get(x["kind"], x.get("kept", "gregorian")),
                          name=x["name"], date=x["date"].isoformat(), holiday=x["holiday"],
                          country=x.get("country", ""), **{"from": str((x["date"] - first).days)})

    def season(self, year: int, n: int) -> ET.Element:
        e = season_xml(year, n)
        first, last = date.fromisoformat(e.get("first")), date.fromisoformat(e.get("last"))
        self.on("season", first, e)
        days, w = {}, saturday(first)
        while w <= last:
            week = week_xml(w)
            self.on("week", w, week)
            for i in range(7):
                days[w + i * DAY] = day_xml(w + i * DAY)
                if not first <= w + i * DAY <= last:
                    days[w + i * DAY].set("outside", "yes")
                week.append(days[w + i * DAY])
            e.append(week)
            w += 7 * DAY
        self.fill(days)
        for day in days.values():                       # the weekly rhythm is on the week's page
            for x in day.findall("event"):
                day.remove(x)
        for a, b, x in occurrences([x for x in self.events if not weekly(x)], min(days), max(days)):
            if a.date() in days:
                self.event_xml(days[a.date()], a, b, x)
        for by, tag in ((-1, "before"), (1, "after")):
            e.append(season_xml(*turn(year, n, by), tag=tag))
        for by in (-1, 1):                              # the same season, one turn away
            other = season_xml(year + by, n, "turn")
            a = date.fromisoformat(other.get("first"))
            for kind, d, topic, w in placed(self.topics, a, date.fromisoformat(other.get("last"))):
                if w.get("repeat") != "weekly":
                    topic_xml(other, kind, d, topic, w)
            e.append(other)
        return e

    def week(self, first: date) -> ET.Element:
        e = week_xml(first)
        self.on("week", first, e)
        days = {first + i * DAY: day_xml(first + i * DAY) for i in range(7)}
        self.fill(days)
        e.extend(days.values())
        self.hours(e, list(days.values()))
        y, n = season_of(first + 3 * DAY)
        e.append(season_xml(y, n))
        e.append(week_xml(first - 7 * DAY, "before"))
        e.append(week_xml(first + 7 * DAY, "after"))
        for by in (-1, 1):
            a = saturday(again(first + 3 * DAY, by, "jalali"))
            other = week_xml(a, "turn")
            for kind, d, topic, w in placed(self.topics, a, a + 6 * DAY):
                if kind != "season" and w.get("repeat") != "weekly":
                    topic_xml(other, kind, d, topic, w)
            e.append(other)
        return e

    def hours(self, e: ET.Element, days: List[ET.Element]) -> None:
        """The hours to show, and the planned time by stream."""
        timed = [x for day in days for x in day.findall("event") if x.get("minutes")]
        if timed:
            e.set("opens", str(min(int(x.get("from")) for x in timed) // 60))
            e.set("closes", str(-(-max(int(x.get("from")) + int(x.get("minutes")) for x in timed) // 60)))
            t = datetime.now()
            e.set("clock", str(t.hour * 60 + t.minute))
        self.streams(days, e)

    def day(self, d: date) -> ET.Element:
        e = entity("date", "day", d, d)
        day = day_xml(d)
        self.fill({d: day})
        e.append(day)
        self.hours(e, [day])
        e.append(season_xml(*season_of(d)))
        e.append(week_xml(saturday(d)))
        e.append(day_xml(d - DAY, "before"))
        e.append(day_xml(d + DAY, "after"))
        for by in (-1, 1):
            turns = {name: again(d, by, name) for name in ("jalali", "gregorian")}
            for at in sorted(set(turns.values())):
                other = day_xml(at, "turn")
                other.set("same", " ".join(name for name in turns if turns[name] == at))
                for kind, at, topic, w in placed(self.topics, at, at):
                    if kind == "day" and w.get("repeat") != "weekly":
                        topic_xml(other, kind, at, topic, w)
                e.append(other)
        return e

    def ahead(self, days: int = 100, most: int = 12) -> ET.Element:
        """The next stops: seasons, stations, topics, and appointments outside the weekly rhythm."""
        now, stops = today(), []
        last = now + days * DAY
        for d, name, fa, kind in stations(now, last):
            stops.append((d, 1, ET.Element("station", name=name, fa=fa, kind=kind)))
        y, n = turn(*season_of(now))
        while season_first(y, n) <= last:
            if n > 1:
                stops.append((season_first(y, n), 0, season_xml(y, n)))
            y, n = turn(y, n)
        for kind, d, topic, w in placed(self.topics, now, last):
            if w.get("repeat") != "weekly":
                holder = ET.Element("x")
                stops.append((d, 2, topic_xml(holder, kind, d, topic, w)))
        for a, b, e in occurrences([e for e in self.events if not weekly(e)], now, last):
            holder = ET.Element("x")
            stops.append((max(a.date(), now), 3, self.event_xml(holder, a, b, e)))
        found = ET.Element("ahead")
        for d, _, what in sorted(stops, key=lambda x: x[:2])[:most]:
            stop = day_xml(d, "stop")
            for x in stop.findall("station"):
                stop.remove(x)
            stop.set("in", str((d - now).days))
            stop.append(what)
            found.append(stop)
        return found

    def cycles(self) -> ET.Element:
        """Everything that comes back, by how long its turn takes."""
        found = ET.Element("cycles")
        for e in self.events:
            if e.get("rrule") and e.get("until", "9999") >= today().isoformat():
                start, end = datetime.fromisoformat(e.get("start")), datetime.fromisoformat(e.get("end"))
                a = local(start, e.get("zone", ""))
                x = self.event_xml(found, a, a + (end - start), e)
                x.set("often", in_words(e.get("rrule")))
                x.set("turn", rule(e.get("rrule"))["FREQ"].lower())
        for topic in self.topics:
            if topic.get("status") not in topicspace.OPEN:
                continue
            if topic.get("recurrence"):
                x = ET.SubElement(found, "topic", id=topic.get("id"), often=topic.get("recurrence"),
                                  due=topic.get("due", ""))
                x.text = topic.findtext("title")
            for w in topic.findall("when"):
                if w.get("repeat"):
                    x = topic_xml(found, w.get("kind"), date.fromisoformat(w.get("date")), topic, w)
                    x.set("often", label(w))
        for source in self.calendar.findall("source"):
            ET.SubElement(found, "source", name=source.get("name"), taken=source.get("taken"),
                          events=str(len(source)))
        return found


def weekly(e: ET.Element) -> bool:
    return rule(e.get("rrule", "")).get("FREQ") in ("DAILY", "WEEKLY")


def answer(space: topicspace.Space, what: str) -> ET.Element:
    """GET /time, /time/occasions, /time/birthdays, /time/year/1405, /time/season/1405-4, /time/week/DATE, /time/day/DATE, /time/cycles."""
    kind, _, key = what.partition("/")
    circle, doc = Circle(space), ET.Element("time")
    now = day_xml(today(), "now")
    now.append(season_xml(*season_of(today())))
    now.append(week_xml(saturday(today())))
    doc.append(now)
    if not kind:
        doc.extend([circle.year(to_jalali(today())[0]), circle.ahead(), circle.week(saturday(today()))])
        d = planner.saturday_ahead()
        doc.append(day_xml(d, "saturday"))
        doc[-1].set("accepted", "yes" if planner.accepted(circle.topics, d) else "no")
        doc.extend(x for x in (undo.as_xml(), google_calendar.as_xml()) if x is not None)
    elif kind == "occasions" and key:
        return occasions.answer(key)                    # the birthdays to keep, as a file
    elif kind == "occasions":
        doc.append(occasions.answer(""))
    elif kind == "birthdays" and not key:
        doc.append(occasions.page())
    elif kind == "cycles" and not key:
        doc.append(circle.cycles())
    elif kind == "year" and re.fullmatch(r"\d{4}", key) and YEARS[1] <= int(key) <= YEARS[-3]:
        doc.append(circle.year(int(key)))
    elif kind == "season" and (not key or re.fullmatch(r"\d{4}-[1-4]", key) and YEARS[1] <= int(key[:4]) <= YEARS[-3]):
        doc.append(circle.season(*(map(int, key.split("-")) if key else season_of(today()))))
    elif kind == "plan":
        from .governance import topics
        doc.append(planner.plan(space, planner.check_day(key), topics))
    elif kind in ("week", "day"):
        d = read_date(key)
        doc.append(circle.week(saturday(d)) if kind == "week" else circle.day(d))
    else:
        raise KeyError(f"No time entity {what}")
    offered = ET.SubElement(doc, "choose")
    for topic in sorted(circle.topics, key=lambda t: (t.findtext("title") or "").lower()):
        if topic.get("status") in topicspace.OPEN:
            ET.SubElement(offered, "option", id=topic.get("id")).text = topic.findtext("title")
    return doc


def asked(space: topicspace.Space, body: bytes) -> ET.Element:
    """POST /time: {topic, kind, date, repeat} puts a topic on the circle; {topic, remove} takes it off; {plan, …}: planner.py; {undo}: undo.py;
    {birthday, day, relation, was} or {forget}: occasions.py."""
    ask = message.parse(body)
    if not all(isinstance(v, str) for v in ask.values()):
        raise Refused("Every field must be text.")
    if ask.get("undo"):
        one = undo.undo(space, ask["undo"])
        return ET.Element("undone", id=one["id"])
    if ask.get("plan"):
        return planner.asked(space, ask)
    if "birthday" in ask or "forget" in ask:
        return occasions.asked(ask)
    tid = ask.get("topic", "")
    if ask.get("remove"):
        topic = take_off(space, tid, ask["remove"])
    else:
        if not ask.get("date", "").strip():
            raise Refused("Say which day: year-month-day, such as 2026-12-21 or 1405-09-30.")
        topic = put(space, tid, ask.get("kind", "day"), ask["date"], ask.get("repeat", ""))
    google_calendar.WAKE.set()
    message.record("singine", "topic-when", id=tid, title=topic.findtext("title"), removed=ask.get("remove", ""))
    return topic


# ── commands ─────────────────────────────────────────────────────────────────

def now_text(circle: Circle) -> str:
    d = today()
    y, n = season_of(d)
    s, (_, week) = season_xml(y, n), week_number(saturday(d))
    lines = [both(d), f"{SEASONS[n - 1][0]} {y}, day {s.get('day')} of {s.get('days')}; week {week}", "", "Ahead"]
    for stop in circle.ahead():
        what = stop[0]
        name = {"station": lambda: what.get("name"), "season": lambda: f"{what.get('name')} begins",
                "event": lambda: ": ".join(x for x in (what.get("stream"), what.text) if x)}.get(
                    what.tag, lambda: what.text)()
        away = {"0": "today", "1": "tomorrow"}.get(stop.get("in"), f"in {stop.get('in')} days")
        lines.append(f"  {stop.get('first')}  {stop.get('j'):>2} {stop.get('jmonth'):<12} {away:<12} {name}")
    d = planner.saturday_ahead()
    if not planner.accepted(circle.topics, d) and planner.blocks(d):
        lines += ["", f"{both(d)} has no plan yet: singine calendar plan"]
    return "\n".join(lines)


def week_text(week: ET.Element) -> str:
    lines = [f"Week {week.get('n')} of {week.get('year')}: {week.get('gregorian')}, {week.get('jalali')}"]
    lines += [f"  * {t.text}  ({t.get('id')} {t.get('when')})" for t in week.findall("topic")]
    for day in week.findall("day"):
        lines += ["", f"{day.get('weekday')} {day.get('g')} {day.get('gmonth')}, {day.get('j')} {day.get('jmonth')}"
                  + (" (today)" if day.get("tense") == "now" else "")]
        lines += [f"  {s.get('name')}" for s in day.findall("station")]
        lines += [f"  * {t.get('start') + ' ' if t.get('start') else ''}{t.text}  ({t.get('id')} {t.get('when')})"
                  for t in day.findall("topic")]
        lines += [f"  {'all day' if x.get('allday') else x.get('start') + '-' + x.get('end'):<12} "
                  + ": ".join(y for y in (x.get("stream"), x.text) if y) for x in day.findall("event")]
    return "\n".join(lines)


def cmd_calendar(args: argparse.Namespace) -> int:
    from .governance import SPACE
    try:
        what = args.calendar_command
        if what == "import":
            for name, n, skipped in take_in([Path(f).expanduser() for f in args.files]):
                print(f"{name}: {n} events" + (f", {skipped} left out that singine cannot read" if skipped else ""))
        elif what == "week":
            print(week_text(Circle(SPACE).week(saturday(read_date(args.date)))))
        elif what == "put":
            topic = put(SPACE, args.topic, args.on, args.date, args.repeat)
            print(f"“{topic.findtext('title')}” is on {label(topic.findall('when')[-1])}")
        elif what == "remove":
            print(f"“{take_off(SPACE, args.topic, args.when).findtext('title')}” is off that date")
        elif what == "xml":
            doc = answer(SPACE, args.entity.strip("/"))
            ET.indent(doc)
            sys.stdout.buffer.write(ET.tostring(doc, encoding="utf-8", xml_declaration=True) + b"\n")
        else:
            print(now_text(Circle(SPACE)))
    except (Refused, KeyError, ValueError, OSError) as exc:
        print(f"singine: {exc.args[0] if isinstance(exc, KeyError) else exc}", file=sys.stderr)
        return 1
    return 0


def add_calendar_parser(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("calendar", help="Your weeks and seasons in the Gregorian and the Jalali calendar, and topics on them")
    p.set_defaults(func=cmd_calendar, calendar_command=None)
    commands = p.add_subparsers(dest="calendar_command")
    google_calendar.add_parsers(commands)
    occasions.add_parsers(commands)
    planner.add_parser(commands)
    freetime.add_parser(commands)
    undo.add_parsers(commands)
    c = commands.add_parser("week", help="One week: topics, routines and appointments")
    c.add_argument("date", nargs="?", default="", help="any day in it, in either calendar: 2026-12-21 or 1405-09-30")
    c = commands.add_parser("put", help="Put a topic on a day, a week or a season")
    c.add_argument("topic", metavar="TOPIC", help="topic id, from: singine topic list")
    c.add_argument("date", metavar="DATE", help="in either calendar: 2026-12-21, 1405-09-30, today, tomorrow")
    c.add_argument("--on", choices=KINDS, default="day")
    c.add_argument("--repeat", choices=[r for r in REPEATS if r], default="")
    c = commands.add_parser("remove", help="Take a topic off a date; ids are in: singine calendar week")
    c.add_argument("topic", metavar="TOPIC")
    c.add_argument("when", metavar="WHEN")
    c = commands.add_parser("import", help="Read a calendar: an .ics export, or the life engine's calendar-events.csv")
    c.add_argument("files", nargs="+", metavar="FILE")
    c = commands.add_parser("xml", help="A time entity as XML, as silkpage gets it")
    c.add_argument("entity", nargs="?", default="", help="year/1405, season/1405-4, week/DATE, day/DATE or cycles")


from . import freetime, google_calendar, occasions, planner, undo  # noqa: E402  (they need the names above)
