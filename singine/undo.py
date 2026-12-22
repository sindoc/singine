"""Undo: every change to topics' dates is one transaction, and can be taken back as a whole.

Singine is the transaction manager. A change is committed here, topics and journal as one
(topicspace.Space.commit), and from then on it is owed to Google Calendar: it says so in the
journal until Google has all of it. Google has no transactions to take part in, so singine
keeps sending, and sending twice does no harm. A repeated undo finishes the one that is
waiting before it takes back another.

A transaction has the dates of each topic it touched, before and after. Undoing one puts the
topics' own documents back; Google Calendar follows, since singine is its source. When a date
has changed again since, undoing refuses and changes nothing: the later change goes first.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import secrets
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Dict, Iterable, Iterator, List, Optional, Tuple

from . import google_calendar, message, timespace, topicspace
from .message import Refused

WAITING = "waiting"                  # what a change says about Google until Google has it
MOST = 200                           # transactions that are kept
When = Dict[str, str]


def store() -> Path:
    return topicspace.journal()


def changes() -> List[dict]:
    """The transactions, the oldest first."""
    try:
        return json.loads(store().read_text())
    except FileNotFoundError:
        return []


def whens(topic: ET.Element) -> List[When]:
    return [dict(w.attrib) for w in topic.findall("when")]


def number(one: dict) -> int:
    """Its place in the order of everything done and undone; times are too coarse for that."""
    return one.get("n", 0)


def following() -> int:
    return max(map(number, changes()), default=0) + 1


@contextlib.contextmanager
def transaction(space: topicspace.Space, topics: Iterable[ET.Element], what: str) -> Iterator[None]:
    """What happens to these topics' dates in here is saved at the end, as one. Inside space.locked()."""
    topics = list(topics)
    before = {t.get("id"): whens(t) for t in topics}
    yield
    touched = {}
    for t in topics:
        old, new = before[t.get("id")], whens(t)
        gone, came = [w for w in old if w not in new], [w for w in new if w not in old]
        if gone or came:
            touched[t.get("id")] = {"title": t.findtext("title") or "", "gone": gone, "came": came}
    if touched:
        one = {"id": secrets.token_hex(4), "n": following(), "at": message.stamp(), "what": what, "google": WAITING, "topics": touched}
        space.commit([t for t in topics if t.get("id") in touched], (changes() + [one])[-MOST:])


def owed() -> Dict[str, int]:
    """{id: number} of the changes Google does not have yet. Inside space.locked()."""
    return {one["id"]: number(one) for one in changes() if one.get("google") == WAITING}


def paid(space: topicspace.Space, sent: Dict[str, int]) -> None:
    """Google has these now, unless they were changed again while they were on their way."""
    if sent:
        with space.locked():
            space.commit([], [{**one, "google": message.stamp()} if one.get("google") == WAITING
                              and sent.get(one["id"]) == number(one) else one for one in changes()])


def unfinished() -> Optional[dict]:
    """The last undo, if Google does not have it yet and nothing was changed after it."""
    last = max(changes(), key=number, default=None)
    return last if last and last.get("undone") and last.get("google") == WAITING else None


def find(cid: str = "") -> dict:
    """The transaction with this id, or the last one that still stands."""
    for one in reversed(changes()):
        if one["id"] == cid or (not cid and not one.get("undone")):
            if one.get("undone"):
                raise Refused(f"That is undone already: {one['what']}.")
            return one
    raise Refused(f"There is no change {cid}." if cid else "There is nothing to undo.")


def undo(space: topicspace.Space, cid: str = "", dry: bool = False) -> dict:
    with space.locked():
        one = find(cid)
        topics = {t.get("id"): t for t in space.all()}
        later = Refused(f"The dates of “{one['what']}” have changed since. Undo the later change first: "
                        "singine calendar history")
        for tid, change in one["topics"].items():        # all of it is checked before any of it is written
            if tid not in topics:
                raise Refused(f"The topic “{change['title']}” is gone.")
            now = whens(topics[tid])
            if any(w not in now for w in change["came"]) or any(w["id"] in {x["id"] for x in now} for w in change["gone"]):
                raise later
            for w in change["gone"]:                     # is a block it goes back to still free?
                for other, t in topics.items():
                    leaves = one["topics"].get(other, {}).get("came", [])
                    if w.get("plan") and any(x["id"] == w["id"] and x.get("plan") == w["plan"] and x not in leaves
                                             for x in whens(t)):
                        raise later
        if dry:
            return one
        for tid, change in one["topics"].items():
            topic = topics[tid]
            for w in topic.findall("when"):
                if dict(w.attrib) in change["came"]:
                    topic.remove(w)
            for w in change["gone"]:
                ET.SubElement(topic, "when", **w)
            topicspace.log(topic, "when", f"Undone: {one['what']}")
        space.commit([topics[tid] for tid in one["topics"]],
                     [{**x, "n": following(), "undone": message.stamp(), "google": WAITING} if x["id"] == one["id"] else x for x in changes()])
    message.record("singine", "undo", id=one["id"], what=one["what"])
    google_calendar.WAKE.set()
    return one


def effect(one: dict) -> List[Tuple[str, str, str]]:
    """What undoing does: (off or back on, topic, date in words)."""
    return [(how, change["title"], timespace.label(ET.Element("when", w))) for change in one["topics"].values()
            for how, key in (("off", "came"), ("back on", "gone")) for w in change[key]]


def here(at: str) -> str:
    return timespace.datetime.fromisoformat(at.replace("Z", "+00:00")).astimezone().strftime("%Y-%m-%d %H:%M")


def as_xml(most: int = 5) -> Optional[ET.Element]:
    """The last changes, for the Time page."""
    last = changes()[-most:][::-1]
    if not last:
        return None
    e = ET.Element("changes")
    for one in last:
        x = ET.SubElement(e, "change", id=one["id"], at=here(one["at"]))
        if one.get("undone"):
            x.set("undone", here(one["undone"]))
        if one.get("google") == WAITING and google_calendar.writes():
            x.set("waiting", "yes")
        x.text = one["what"]
    return e


# ── commands ─────────────────────────────────────────────────────────────────

def cmd_undo(args: argparse.Namespace) -> int:
    from .governance import SPACE
    try:
        if args.calendar_command == "history":
            for one in changes()[-args.number:][::-1]:
                print(f"{one['id']}  {here(one['at'])}  {one['what']}"
                      + (f"  (undone {here(one['undone'])})" if one.get("undone") else "")
                      + ("  (waiting for Google)" if one.get("google") == WAITING and google_calendar.writes() else ""))
            if not changes():
                print("There are no changes yet.")
            return 0
        waits = unfinished() if google_calendar.writes() else None
        if waits and args.change in ("", waits["id"]):
            print(f"Already undone, but Google Calendar did not have it yet: {waits['what']}")
            print("Nothing else would be undone; first this one is sent" if args.dry_run else
                  google_calendar.follow(SPACE) + " Nothing else was undone.")
            return 0
        one = undo(SPACE, args.change, args.dry_run)
        print(("Would undo: " if args.dry_run else "Undone: ") + one["what"])
        for how, title, when in effect(one):
            print(f"  {how:<8}{when}: {title}")
        if not args.dry_run:
            print(google_calendar.follow(SPACE))
    except (Refused, KeyError, ValueError, OSError) as exc:
        print(f"singine: {exc.args[0] if exc.args else exc}", file=sys.stderr)
        return 1
    return 0


def add_parsers(commands: argparse._SubParsersAction) -> None:
    c = commands.add_parser("undo", help="Take back the last change to topics' dates, here and in Google Calendar")
    c.add_argument("change", nargs="?", default="", metavar="CHANGE", help="another one; ids are in: singine calendar history")
    c.add_argument("--dry-run", action="store_true", help="only say what it would take back")
    c.set_defaults(func=cmd_undo)
    c = commands.add_parser("history", help="The changes to topics' dates, the last one first")
    c.add_argument("-n", "--number", type=int, default=20)
    c.set_defaults(func=cmd_undo)
