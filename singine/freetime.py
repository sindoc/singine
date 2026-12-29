"""Where there is room: the free spots between appointments, on a day or over a few.

Asks Google Calendar itself when singine is signed in, so the answer is of this moment; otherwise it looks in the copy
that was read or imported (calendar.xml). Nothing is written, there or here.

What counts as taken is what Google Calendar shows as “Busy”. Birthdays, events marked “Free”, cancelled ones and
invitations you declined leave the time free. Hours are on the calendar's own clock, which need not be this machine's.
"""

from __future__ import annotations

import argparse
import re
import sys
import urllib.parse
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from typing import List, Optional, Tuple
from zoneinfo import ZoneInfo

from . import google_calendar, timespace
from .message import Refused
from .timespace import DAY

MOST = 92                            # days in one question
STEP = 5                             # today starts at the next five minutes
NUMBERS = {w: n for n, w in enumerate("one two three four five six seven eight nine ten".split(), 1)} | {"a": 1}
NAMES = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
WANTED = "timeZone,nextPageToken,items(summary,status,transparency,eventType,start,end,attendees(self,responseStatus))"
Busy = Tuple[datetime, datetime, str]


# ── which days ───────────────────────────────────────────────────────────────

def one_day(text: str, now: date) -> date:
    """today, tomorrow, in 2 days, in a week, friday, next friday, or a date in either calendar."""
    words = " ".join(text.lower().split())
    if words in ("", "today"):
        return now
    if words == "tomorrow":
        return now + DAY
    found = re.fullmatch(r"in (\w+) (day|week)s?", words)
    if found:
        n = NUMBERS.get(found.group(1)) or (int(found.group(1)) if re.fullmatch(r"\d{1,3}", found.group(1)) else None)
        if n is not None:
            return now + n * (7 if found.group(2) == "week" else 1) * DAY
    found = re.fullmatch(r"(next )?([a-z]{3,})", words)
    hits = [i for i, name in enumerate(NAMES) if found and name.startswith(found.group(2))]
    if len(hits) == 1:
        away = (hits[0] - now.weekday()) % 7
        return now + (away or (7 if found.group(1) else 0)) * DAY
    try:
        return timespace.read_date(words)
    except Refused:
        raise Refused(f"“{text[:40]}” is no day I know. Say today, tomorrow, in 2 days, friday, this week, next week, "
                      "next 5 days, 2026-12-21, or two of them with “to” in between.") from None


def days(text: str, now: date) -> Tuple[date, date]:
    """The first and the last day that `text` means."""
    words = " ".join(text.lower().split())
    if words in ("this week", "next week"):
        saturday = timespace.saturday(now) + (7 * DAY if words == "next week" else 0 * DAY)
        return max(saturday, now), saturday + 6 * DAY
    found = re.fullmatch(r"next (\w+) days", words)
    if found and (found.group(1) in NUMBERS or re.fullmatch(r"\d{1,3}", found.group(1))):
        first, last = now, now + (NUMBERS.get(found.group(1)) or int(found.group(1))) * DAY - DAY
    else:
        ends = re.split(r"\s+to\s+|\s*\.\.\s*", words)
        if len(ends) > 2 or (len(ends) == 2 and not all(ends)):
            raise Refused("Give one day, or two with “to” in between.")
        first, last = one_day(ends[0], now), one_day(ends[-1], now)
    if last < first:
        raise Refused(f"{last} is before {first}.")
    if (last - first).days >= MOST:
        raise Refused(f"Ask for {MOST} days at most.")
    return first, last


def clock(text: str) -> timedelta:
    """An hour of the day: 9, 9:30, 18:00; 24:00 is the end of it."""
    found = re.fullmatch(r"(\d{1,2})(?::([0-5]\d))?", text.strip())
    at = timedelta(hours=int(found.group(1)), minutes=int(found.group(2) or 0)) if found else 2 * DAY
    if at > DAY:
        raise Refused(f"“{text[:20]}” is no time of the day. Write 9:00 or 18:30.")
    return at


def zone(name: str) -> tzinfo:
    try:
        return ZoneInfo(name)
    except (KeyError, ValueError, OSError):
        raise Refused(f"I know no time zone “{name[:40]}”. Write it like Europe/Brussels.") from None


# ── what is taken ────────────────────────────────────────────────────────────

def moment(at: dict, where: tzinfo) -> datetime:
    """A start or an end from Google, on that zone's clock."""
    if "date" in at:
        return datetime.combine(date.fromisoformat(at["date"]), time())
    return datetime.fromisoformat(at["dateTime"].replace("Z", "+00:00")).astimezone(where).replace(tzinfo=None)


def takes_time(e: dict) -> bool:
    mine = next((a.get("responseStatus") for a in e.get("attendees", []) if a.get("self")), "")
    return (e.get("status") != "cancelled" and e.get("transparency", "opaque") == "opaque" and mine != "declined"
            and e.get("eventType") not in ("birthday", "workingLocation"))


def from_google(g, first: date, last: date, where: tzinfo) -> List[Busy]:
    ask = {"singleEvents": "true", "maxResults": "2500", "maxAttendees": "1", "fields": WANTED,
           "timeMin": datetime.combine(first, time(), where).isoformat(),
           "timeMax": datetime.combine(last + DAY, time(), where).isoformat()}
    found = []
    while True:
        answer = g.call("GET", "?" + urllib.parse.urlencode(ask))[1]
        found += [(moment(e["start"], where), moment(e["end"], where), e.get("summary") or "(no title)")
                  for e in answer.get("items", []) if takes_time(e)]
        if not answer.get("nextPageToken"):
            return found
        ask["pageToken"] = answer["nextPageToken"]


def from_copy(first: date, last: date, where: Optional[tzinfo]) -> List[Busy]:
    def on(at: datetime) -> datetime:                   # what was read is on this machine's clock
        return at.astimezone(where).replace(tzinfo=None) if where else at
    return [(a, b, e.get("title")) if e.get("allday") else (on(a), on(b), e.get("title"))
            for a, b, e in timespace.occurrences(list(timespace.calendar().iter("event")), first - DAY, last + DAY)
            if not e.get("free")]


def gaps(busy: List[Busy], start: datetime, end: datetime, least: timedelta) -> List[Tuple[datetime, datetime]]:
    """What is left of start..end, in pieces of at least `least`."""
    found, at = [], start
    for a, b, _ in sorted(busy, key=lambda x: x[:2]):
        if min(a, end) - at >= least:
            found.append((at, min(a, end)))
        at = max(at, b)
    if end - at >= least:
        found.append((at, end))
    return [(a, b) for a, b in found if b > a]


# ── the answer ───────────────────────────────────────────────────────────────

def length(d: timedelta) -> str:
    hours, minutes = divmod(int(d.total_seconds()) // 60, 60)
    return " ".join(x for x in (f"{hours} h" if hours else "", f"{minutes} min" if minutes else "") if x)


def span(a: datetime, b: datetime, day: date) -> str:
    midnight = datetime.combine(day, time())
    a, b = max(a, midnight), min(b, midnight + DAY)
    return f"{a:%H:%M}-" + ("24:00" if b == midnight + DAY else f"{b:%H:%M}")


def offset(now: datetime) -> str:
    text = now.strftime("%z")
    return f"UTC{text[:3]}:{text[3:5]}"


def free(when: str = "", start: str = "9:00", end: str = "18:00", least: int = 30, where: str = "",
         busy_too: bool = False, now: Optional[datetime] = None) -> str:
    opens, closes = clock(start), clock(end)
    if closes <= opens:
        raise Refused("The day has to end after it starts: --from 9:00 --to 18:00")
    if least < 1:
        raise Refused("A free spot is at least a minute.")
    now, chosen = now or datetime.now(timezone.utc), zone(where) if where else None
    state = google_calendar.state()
    live = bool(state.get("calendar") and google_calendar.refresh_token())
    if live:
        g, source = google_calendar.google(), f"Google Calendar, {state['calendar']}"
        if not chosen:
            chosen = zone(g.call("GET", "?maxResults=1&fields=timeZone")[1].get("timeZone") or "UTC")
    else:
        sources = [s for s in timespace.calendar().findall("source") if s.find("event") is not None]
        if not sources:
            raise Refused("There are no appointments to look at. First: singine calendar sign-in, or singine calendar import FILE")
        source = "the copy of " + ", ".join(f"{s.get('name')} ({s.get('taken', '')[:10]})" for s in sources)
    here = now.astimezone(chosen)
    first, last = days(when, here.date())
    taken = from_google(g, first, last, chosen) if live else from_copy(first, last, chosen)

    lines = [f"Free between {span(datetime.min + opens, datetime.min + closes, date.min)}, "
             f"{getattr(chosen, 'key', '') or 'on the clock of this machine'} ({offset(here)})", f"From {source}"]
    if here.utcoffset() != now.astimezone().utcoffset():
        lines.append(f"This machine is on another clock: {offset(now.astimezone())}")
    this_minute = here.replace(tzinfo=None, second=0, microsecond=0)
    if this_minute.replace(tzinfo=here.tzinfo) < here:
        this_minute += timedelta(minutes=1)
    this_minute += timedelta(minutes=-this_minute.minute % STEP)
    for n in range((last - first).days + 1):
        d = first + n * DAY
        midnight = datetime.combine(d, time())
        a, b = midnight + opens, midnight + closes
        rest = max(a, this_minute) if d <= here.date() else a
        spots = gaps(taken, rest, b, timedelta(minutes=least))
        lines += ["", timespace.both(d) + {0: " (today)", 1: " (tomorrow)"}.get((d - here.date()).days, "")]
        lines += [f"  {span(x, y, d)}  {length(y - x)}" for x, y in spots]
        if not spots:
            lines.append("  nothing free" if rest < b else "  over")
        if busy_too:
            lines += [f"    busy {span(x, y, d)}  {title}" for x, y, title in sorted(taken) if x < b and y > a]
    return "\n".join(lines)


def cmd(args: argparse.Namespace) -> int:
    try:
        print(free(" ".join(args.when), args.start, args.end, args.at_least, args.zone, args.busy))
    except (Refused, ValueError, OSError) as exc:
        print(f"singine: {exc}", file=sys.stderr)
        return 1
    return 0


def add_parser(commands: argparse._SubParsersAction) -> None:
    c = commands.add_parser("free", help="Where there is room between your appointments: today, tomorrow, in 2 days, next week")
    c.add_argument("when", nargs="*", metavar="WHEN",
                   help="today (or nothing), tomorrow, in 2 days, friday, this week, next week, next 5 days, a date in "
                        "either calendar, or two of them with “to” in between")
    c.add_argument("--from", dest="start", default="9:00", metavar="TIME", help="when your day starts (9:00)")
    c.add_argument("--to", dest="end", default="18:00", metavar="TIME", help="when it ends (18:00)")
    c.add_argument("--at-least", type=int, default=30, metavar="MINUTES", help="leave out shorter spots (30)")
    c.add_argument("--zone", default="", help="another time zone than the calendar's own, such as Europe/Brussels")
    c.add_argument("--busy", action="store_true", help="show what takes the rest of the time too")
    c.set_defaults(func=cmd)
