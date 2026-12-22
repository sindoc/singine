"""Fill a day's work blocks with topics: singine proposes, you accept.

The blocks are the weekly routines of that day with a colon in their name (“silkpage: build”),
without Planning. A block and its “(cont.)” are one choice. Each gets a topic of its own stream
if there is one, else the next in line by the life engine's order. Nothing is kept, or written
to Google Calendar, until you accept; then the topics carry the date and the times themselves.
"""

from __future__ import annotations

import argparse
import hashlib
import sys
import xml.etree.ElementTree as ET
from datetime import date, datetime
from typing import Callable, Dict, List, Optional, Tuple

from . import google_calendar, message, timespace, topicspace, undo
from .message import Refused


def saturday_ahead() -> date:
    """Today when it is Saturday, or else the next one."""
    d = timespace.today()
    return timespace.saturday(d) + (7 * timespace.DAY if timespace.weekday(d) else 0 * timespace.DAY)


def blocks(d: date) -> List[dict]:
    """The day's choices: {id: start time, stream, name, parts: [(start, end)]}."""
    found: List[dict] = []
    for a, b, e in sorted(timespace.occurrences(list(timespace.calendar().iter("event")), d, d), key=lambda x: x[0]):
        stream, name = timespace.stream_of(e.get("title"), bool(e.get("rrule")))
        if (a.date() != d or e.get("allday") or not timespace.weekly(e) or not name
                or stream in (timespace.FRAME, "Other")):
            continue
        more = name.endswith("(cont.)")
        before = next((x for x in reversed(found) if more and x["stream"] == stream), None)
        if before:
            before["parts"].append((a, b))
        elif a.strftime("%H:%M") not in (x["id"] for x in found):
            found.append({"id": a.strftime("%H:%M"), "stream": stream, "name": name, "parts": [(a, b)]})
    return found


def accepted(topics: List[ET.Element], d: date) -> Dict[str, str]:
    """{start time: topic id} of the plan that was accepted for this day."""
    return {w.get("block"): t.get("id") for t in topics for w in t.findall("when") if w.get("plan") == d.isoformat()}


def propose(d: date, choices: List[dict], topics: List[ET.Element], engine: ET.Element) -> Dict[str, Tuple[str, str]]:
    """{block: (topic id, why)}. `engine` has the topics in the life engine's order, next="yes" on its pick."""
    own = {t.get("id"): t for t in topics}
    line = sorted((t for t in engine.findall("topic") if t.get("id") in own), key=lambda t: t.get("next") != "yes")
    ready, pinned = [], set()
    for t in line:
        topic = own[t.get("id")]
        if topic.get("status") not in topicspace.OPEN or topic.get("due", "") > d.isoformat():
            continue
        here = any(w.get("kind") in ("day", "week") and not w.get("plan")
                   and date.fromisoformat(w.get("date")) in (d, timespace.saturday(d))
                   and (w.get("kind") == "week" or w.get("date") == d.isoformat()) for w in topic.findall("when"))
        if here:
            pinned.add(t.get("id"))
        if here or float(t.get("strength") or 0) > 0:    # parked topics wait, unless you put them here
            ready.append(topic)
    ready.sort(key=lambda t: t.get("id") not in pinned)
    found: Dict[str, Tuple[str, str]] = {}
    used = set()
    for fits in (True, False):                           # first every block its own stream
        for block in choices:
            if block["id"] in found:
                continue
            for topic in ready:
                tid, same = topic.get("id"), (topic.findtext("stream") or "").lower() == block["stream"].lower()
                daily = topic.get("recurrence", "").lower() == "daily"
                if tid in used or (fits and not same) or (not fits and daily and tid not in pinned):
                    continue                             # what comes back every day does not fill a block by itself
                found[block["id"]] = (tid, "its own stream" if same else
                                      "you put it on this date" if tid in pinned else "next in line")
                used.add(tid)
                break
    return found


def check_day(text: str) -> date:
    d = timespace.read_date(text) if text else saturday_ahead()
    if d < timespace.today():
        raise Refused(f"{timespace.both(d)} is past.")
    return d


def plan(space: topicspace.Space, d: date, engine: Callable[[], ET.Element]) -> ET.Element:
    """The day's blocks with a topic in each: the accepted ones, or else a proposal."""
    live = engine()
    topics, choices = space.snapshot(), blocks(d)
    now, titles = accepted(topics, d), {t.get("id"): t.findtext("title") for t in topics}
    idea = {} if now else propose(d, choices, topics, live)
    e = timespace.day_xml(d, "plan")
    e.set("accepted", "yes" if now else "no")
    for block in choices:
        tid, why = (now.get(block["id"], ""), "") if now else idea.get(block["id"], ("", ""))
        x = ET.SubElement(e, "block", id=block["id"], stream=block["stream"], name=block["name"], topic=tid,
                          title=titles.get(tid) or "", why=why)
        for a, b in block["parts"]:
            ET.SubElement(x, "part", start=a.strftime("%H:%M"), end=b.strftime("%H:%M"))
    return e


def accept(space: topicspace.Space, d: date, chosen: Dict[str, str]) -> int:
    """Keep this plan for the day, in place of an earlier one; a block without a topic stays as it is."""
    choices = {b["id"]: b for b in blocks(d)}
    chosen = {block: tid for block, tid in chosen.items() if tid}
    if not set(chosen) <= set(choices):
        raise Refused("The blocks of that day have changed. Look at the plan again.")
    with space.locked():
        topics = {t.get("id"): t for t in space.all()}
        for tid in chosen.values():                      # everything is checked before anything is written
            if tid not in topics:
                raise KeyError(f"No topic has the id {tid}")
        before = accepted(list(topics.values()), d)
        for block, tid in chosen.items():
            if topics[tid].get("status") not in topicspace.OPEN and before.get(block) != tid:
                raise Refused(f"“{topics[tid].findtext('title')}” is done.")
        with undo.transaction(space, topics.values(), f"Plan for {timespace.both(d)}"):
            for tid, topic in topics.items():
                mine = {block for block, x in chosen.items() if x == tid}
                had = {block for block, x in before.items() if x == tid}
                if not mine and not had:
                    continue
                for w in [w for w in topic.findall("when") if w.get("plan") == d.isoformat()]:
                    topic.remove(w)
                for block in sorted(mine):
                    for a, b in choices[block]["parts"]:
                        wid = hashlib.sha256(f"plan|{d}|{a:%H:%M}".encode()).hexdigest()[:8]
                        ET.SubElement(topic, "when", id=wid, kind="day", date=d.isoformat(), plan=d.isoformat(), block=block,
                                      start=a.astimezone().isoformat(timespec="minutes"),
                                      end=b.astimezone().isoformat(timespec="minutes"))
                for block in sorted(mine - had):
                    topicspace.log(topic, "when", f"Planned for {timespace.both(d)}, {block}, {choices[block]['stream']}")
                for block in sorted(had - mine):
                    topicspace.log(topic, "when", f"Out of the plan for {timespace.both(d)}, {block}")
    message.record("singine", "plan", date=d.isoformat(), blocks=len(chosen))
    google_calendar.WAKE.set()
    return len(chosen)


def asked(space: topicspace.Space, ask: Dict[str, str]) -> ET.Element:
    """POST /time {plan: DATE, "block-10:00": topic id or nothing, …}"""
    d = check_day(ask["plan"])
    n = accept(space, d, {k[6:]: v for k, v in ask.items() if k.startswith("block-")})
    return ET.Element("plan", date=d.isoformat(), blocks=str(n))


# ── command ──────────────────────────────────────────────────────────────────

def as_text(e: ET.Element, changed: Optional[Dict[str, str]] = None) -> str:
    d = date.fromisoformat(e.get("first"))
    lines = [f"{timespace.both(d)}: " + ("accepted" if e.get("accepted") == "yes" else "a proposal")]
    for b in e.findall("block"):
        times = ", ".join(f"{p.get('start')}-{p.get('end')}" for p in b.findall("part"))
        lines += ["", f"  {times}  {b.get('stream')}: {b.get('name')}",
                  f"    {b.get('topic')}  {b.get('title')}" + (f"  ({b.get('why')})" if b.get("why") else "")
                  if b.get("topic") else "    no topic"]
    if not e.findall("block"):
        lines.append("  There are no work blocks on that day.")
    return "\n".join(lines)


def cmd_plan(args: argparse.Namespace) -> int:
    from .governance import SPACE, topics
    try:
        d = check_day(args.date)
        e = plan(SPACE, d, topics)
        titles = {t.get("id"): t.findtext("title") for t in SPACE.all()}
        for given in args.set:
            block, equals, tid = given.partition("=")
            b = next((b for b in e.findall("block") if b.get("id") == block), None)
            if b is None or not equals:
                raise Refused(f"--set is BLOCK=TOPIC, with the block's start time, such as 10:00=none; not {given}")
            tid = "" if tid == "none" else tid
            if tid and tid not in titles:
                raise KeyError(f"No topic has the id {tid}")
            b.set("topic", tid)
            b.set("title", titles.get(tid) or "")
            b.set("why", "your choice" if tid else "")
        if not args.accept:
            print(as_text(e))
            if e.findall("block") and (args.set or e.get("accepted") == "no"):
                print("\nNothing is written yet. To accept it, add --accept; to change a block: --set BLOCK=TOPIC or =none")
            return 0
        n = accept(SPACE, d, {b.get("id"): b.get("topic") for b in e.findall("block")})
        e.set("accepted", "yes")
        print(as_text(e))
        print(f"\n{n} blocks have a topic now.")
        print(google_calendar.follow(SPACE))
    except (Refused, KeyError, ValueError, OSError, RuntimeError) as exc:
        print(f"singine: {exc.args[0] if exc.args else exc}", file=sys.stderr)
        return 1
    return 0


def add_parser(commands: argparse._SubParsersAction) -> None:
    c = commands.add_parser("plan", help="Propose a topic for each work block of a day, next Saturday if you name none")
    c.add_argument("date", nargs="?", default="", metavar="DATE")
    c.add_argument("--set", action="append", default=[], metavar="BLOCK=TOPIC",
                   help="another topic in the block that starts then, or none: 10:00=TOPIC, 13:30=none")
    c.add_argument("--accept", action="store_true", help="keep the plan, and write it to Google Calendar if singine may")
    c.set_defaults(func=cmd_plan)
