"""The topic space: one XML document per topic, the source of truth.

DATA_DIR/topics/ID.xml holds a topic: its title, stream, mandate, status,
recurrence, next action, where it came from (a feed item, a file in Dropbox,
a Kafka record, the life engine) and its log of progress. The life engine
(Racket) still decides what is live: it reads topics.csv, which singine writes
from these documents every time it reads topics.

A topic moves forward by progress notes, and ends in one of two ways: a one-off
topic is done; a recurring one is done for now and comes back when it is due.
Until then it is written to topics.csv as Scheduled, which the engine does not
count as live.

Changes the life engine makes to topics.csv itself (import, choose) are taken
back into the documents before topics.csv is written again.
"""

from __future__ import annotations

import calendar
import csv
import fcntl
import hashlib
import io
import json
import os
import re
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional

from . import message
from .message import Refused

COLUMNS = ["Topic", "Stream", "Status", "Mandate (source of legitimacy)", "Next action", "Last reviewed",
           "Added", "Recurrence"]
OPEN = ("To do", "Active")
STATUSES = ("To do", "Active", "Done")
SCHEDULED = "Scheduled"
DAYS = {"daily": 1, "weekly": 7, "fortnightly": 14, "biweekly": 14}
MONTHS = {"monthly": 1, "quarterly": 3, "yearly": 12, "annually": 12}
SOURCES = ("feed", "dropbox", "kafka", "rabbitmq", "life-engine", "singine", "person")
NAME = re.compile(r"[A-Za-z][A-Za-z0-9 _.-]{0,39}")
DOCBOOK = "http://docbook.org/ns/docbook"
ET.register_namespace("db", DOCBOOK)          # a topic's <content> is DocBook, written as db:


def topic_id(title: str, added: str) -> str:
    return hashlib.sha256(f"{title}|{added}".encode()).hexdigest()[:16]


def now() -> datetime:
    return datetime.now(timezone.utc)


def stamp(t: Optional[datetime] = None) -> str:
    return (t or now()).strftime("%Y-%m-%dT%H:%M:%SZ")


def today() -> date:
    return datetime.now().date()                    # due dates are days where you live


def next_due(recurrence: str, after: date) -> date:
    """The day a recurring topic comes back; 'every 3 days' and 'every 2 weeks' work too."""
    words = recurrence.strip().lower()
    every = re.fullmatch(r"every (\d{1,3}) (day|week|month)s?", words)
    if every:
        n, unit = int(every.group(1)), every.group(2)
        days = {"day": n, "week": 7 * n}.get(unit, 0)
        months = n if unit == "month" else 0
    else:
        days, months = DAYS.get(words, 0), MONTHS.get(words, 0)
    if months:
        month = after.month - 1 + months
        year, month = after.year + month // 12, month % 12 + 1
        return date(year, month, min(after.day, calendar.monthrange(year, month)[1]))
    if days:
        return after + timedelta(days=days)
    raise Refused(f"singine does not know when “{recurrence}” comes back. Use daily, weekly, fortnightly, "
                  "monthly, quarterly, yearly, or every N days/weeks/months.")


# ── storage ──────────────────────────────────────────────────────────────────

def replace(path: Path, body: bytes, mode: int = 0o644, sure: bool = False) -> None:
    """Write a file whole or not at all; `sure`: it is on the disk before this returns."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_suffix(".tmp")
    with open(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode), "wb") as f:
        f.write(body)
        if sure:
            f.flush()
            os.fsync(f.fileno())
    temporary.replace(path)


def journal() -> Path:
    """The changes to topics' dates: undo.py."""
    return message.home("singine") / "time" / "changes.json"


class Space:
    def __init__(self, data_dir: Path):
        self.data = Path(data_dir)
        self.folder = self.data / "topics"
        self.csv = self.data / "topics.csv"
        self.intent = self.folder / ".commit.json"       # a transaction that is being written
        self.mark = self.folder / ".topics.csv.sha256"   # what singine last wrote

    @contextmanager
    def locked(self):
        self.folder.mkdir(parents=True, exist_ok=True)
        with open(self.folder / ".lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                self.finish()
                yield
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def snapshot(self) -> List[ET.Element]:
        """All topics as they are between two changes, never halfway one. Not inside locked()."""
        with self.locked():
            return self.all()

    def path(self, tid: str) -> Path:
        if not re.fullmatch(r"[0-9a-f]{16}", tid or ""):
            raise Refused("That is not a topic id.")
        return self.folder / f"{tid}.xml"

    def load(self, tid: str) -> ET.Element:
        try:
            return ET.parse(self.path(tid)).getroot()
        except FileNotFoundError:
            raise KeyError(f"No topic has the id {tid}")

    def all(self) -> List[ET.Element]:
        return [ET.parse(p).getroot() for p in sorted(self.folder.glob("[0-9a-f]*.xml"))]

    def save(self, topic: ET.Element) -> None:
        replace(self.path(topic.get("id")), self.written_as(topic).encode())

    @staticmethod
    def written_as(topic: ET.Element) -> str:
        ET.indent(topic)
        return ET.tostring(topic, encoding="utf-8", xml_declaration=True).decode() + "\n"

    def commit(self, topics: List[ET.Element], changes: list) -> None:
        """Save these topics and the journal as one, inside locked(). Once the intent is on the disk the change
        is made: if this stops halfway, whoever takes the lock next finishes it. Before that, nothing happened."""
        for topic in topics:
            self.path(topic.get("id"))                   # refuses an id that is none
        replace(self.intent, json.dumps({"topics": {t.get("id"): self.written_as(t) for t in topics},
                                         "changes": changes}).encode(), 0o600, sure=True)
        self.finish()

    def finish(self) -> None:
        try:
            intent = json.loads(self.intent.read_bytes())
        except FileNotFoundError:
            return
        for tid, text in intent["topics"].items():
            replace(self.path(tid), text.encode(), sure=True)
        replace(journal(), json.dumps(intent["changes"], indent=1).encode(), 0o600, sure=True)
        self.intent.unlink()

    # ── topics.csv, for the life engine ──────────────────────────────────────

    def sync(self) -> None:
        """Take in what the life engine wrote to topics.csv, then write it again from the documents."""
        with self.locked():
            rows = self.read_csv()
            if not self.written():                  # the first time: the CSV's topics become XML
                if self.csv.exists() and not (self.data / "topics.csv.before-xml").exists():
                    (self.data / "topics.csv.before-xml").write_bytes(self.csv.read_bytes())
                known = {t.get("id") for t in self.all()}   # topics already written as XML stay as they are
                for row in rows:
                    if topic_id(row["Topic"], row.get("Added", "")) not in known:
                        self.save(from_row(row, "Imported from topics.csv"))
            elif self.csv.exists() and self.digest(self.csv.read_bytes()) != self.written():
                self.take_in(rows)
            self.write_csv()

    def read_csv(self) -> List[Dict[str, str]]:
        if not self.csv.exists():
            return []
        return [{k.strip(): (v or "").strip() for k, v in row.items() if k}
                for row in csv.DictReader(io.StringIO(self.csv.read_text(encoding="utf-8")))
                if (row.get("Topic") or "").strip()]

    def take_in(self, rows: List[Dict[str, str]]) -> None:
        """New rows and changed statuses that came from the life engine, not from singine."""
        known = {t.get("id"): t for t in self.all()}
        for row in rows:
            tid = topic_id(row["Topic"], row.get("Added", ""))
            topic = known.get(tid)
            if topic is None:
                self.save(from_row(row, "Added by the life engine"))
                continue
            changed = False
            status = row.get("Status", "")
            if status in STATUSES and status != topic.get("status"):
                log(topic, "status", f"Status set to {status} in topics.csv", status=status)
                topic.set("status", status)
                changed = True
            for column, tag in (("Next action", "next"), ("Last reviewed", "reviewed")):
                if row.get(column, "") != (topic.findtext(tag) or ""):
                    text_of(topic, tag, row.get(column, ""))
                    changed = True
            if changed:
                self.save(topic)

    def write_csv(self) -> None:
        out = io.StringIO()
        writer = csv.writer(out, lineterminator="\n")
        writer.writerow(COLUMNS)
        for topic in sorted(self.all(), key=lambda t: t.get("added", "")):
            writer.writerow([topic.findtext("title"), topic.findtext("stream") or "", csv_status(topic),
                             topic.findtext("mandate") or "", topic.findtext("next") or "",
                             topic.findtext("reviewed") or "", topic.get("added", ""),
                             topic.get("recurrence", "")])
        body = out.getvalue().encode("utf-8")
        temporary = self.csv.with_suffix(".tmp")
        temporary.write_bytes(body)
        temporary.replace(self.csv)
        self.mark.write_text(self.digest(body))

    def written(self) -> str:
        try:
            return self.mark.read_text().strip()
        except OSError:
            return ""

    @staticmethod
    def digest(body: bytes) -> str:
        return hashlib.sha256(body).hexdigest()

    # ── changes ──────────────────────────────────────────────────────────────

    def add(self, title: str, stream: str, mandate: str, recurrence: str = "", next_action: str = "",
            source: Optional[Dict[str, str]] = None) -> ET.Element:
        title, stream, mandate = " ".join(title.split()), " ".join(stream.split()), mandate.strip().lower()
        if not 0 < len(title) <= 200:
            raise Refused("A topic needs a title of at most 200 characters.")
        if not NAME.fullmatch(mandate):
            raise Refused("A mandate is a short name, such as self, entity or audience.")
        if recurrence:
            next_due(recurrence, today())                      # refuses what it cannot schedule
        with self.locked():
            for t in self.all():
                same_source = source and t.find("source") is not None and \
                    t.find("source").get("ref") == source.get("ref")
                if same_source or (t.findtext("title") == title and t.get("status") in OPEN):
                    raise Refused(f"“{t.findtext('title')}” is already a topic.")
            added = datetime.now().strftime("%Y-%m-%dT%H:%M")
            topic = new_topic(title, stream or "Inbox", "To do", mandate, added, recurrence, next_action)
            if source:
                kind = source.get("kind", "")
                if kind not in SOURCES:
                    raise Refused(f"Unknown source kind {kind}.")
                s = ET.SubElement(topic, "source", kind=kind, ref=source.get("ref", "")[:500],
                                  href=safe_link(source.get("href", "")))
                s.text = (source.get("label") or "")[:300]
            log(topic, "created", f"Made a topic from {source.get('label') or kind}" if source else "Created")
            self.save(topic)
            self.write_csv()
        return topic

    def note(self, tid: str, text: str, next_action: Optional[str] = None) -> ET.Element:
        text = text.strip()
        if not text and next_action is None:
            raise Refused("Write what moved, or the next action.")
        if len(text) > 4000 or (next_action and len(next_action) > 300):
            raise Refused("That is too long for a progress note.")
        with self.locked():
            topic = self.load(tid)
            if text:
                log(topic, "note", text)
            if next_action is not None and next_action.strip() != (topic.findtext("next") or ""):
                text_of(topic, "next", next_action.strip())
                log(topic, "next", f"Next action: {next_action.strip() or '(none)'}")
            text_of(topic, "reviewed", datetime.now().strftime("%Y-%m-%d"))
            self.save(topic)
            self.write_csv()
        return topic

    def done(self, tid: str, note: str = "") -> ET.Element:
        """One-off: done. Recurring: done for now, and due again after its recurrence."""
        with self.locked():
            topic = self.load(tid)
            if topic.get("status") not in OPEN:
                raise Refused(f"“{topic.findtext('title')}” is already {topic.get('status', '').lower()}.")
            if topic.get("due") and topic.get("due") > today().isoformat():
                raise Refused(f"“{topic.findtext('title')}” is not due until {topic.get('due')}.")
            text = note.strip()[:4000]
            if topic.get("recurrence"):
                due = next_due(topic.get("recurrence"), today()).isoformat()
                topic.set("due", due)
                log(topic, "done", text or f"Done for now; back on {due}", due=due)
            else:
                topic.set("status", "Done")
                topic.attrib.pop("due", None)
                log(topic, "done", text or "Done")
            text_of(topic, "reviewed", datetime.now().strftime("%Y-%m-%d"))
            self.save(topic)
            self.write_csv()
        return topic


# ── one topic ────────────────────────────────────────────────────────────────

def new_topic(title, stream, status, mandate, added, recurrence, next_action) -> ET.Element:
    topic = ET.Element("topic", id=topic_id(title, added), added=added, status=status)
    if recurrence:
        topic.set("recurrence", recurrence)
    for tag, value in (("title", title), ("stream", stream), ("mandate", mandate), ("next", next_action)):
        text_of(topic, tag, value)
    return topic


def from_row(row: Dict[str, str], why: str) -> ET.Element:
    status = row.get("Status", "") if row.get("Status", "") in STATUSES else "To do"
    topic = new_topic(row["Topic"], row.get("Stream", ""), status, row.get("Mandate (source of legitimacy)", ""),
                      row.get("Added", ""), row.get("Recurrence", ""), row.get("Next action", ""))
    if row.get("Last reviewed"):
        text_of(topic, "reviewed", row["Last reviewed"])
    ET.SubElement(topic, "source", kind="life-engine", ref="topics.csv").text = "topics.csv"
    log(topic, "created", why)
    return topic


def text_of(topic: ET.Element, tag: str, value: str) -> None:
    found = topic.find(tag)
    if not value:
        if found is not None and tag in ("next", "reviewed"):
            topic.remove(found)
        return
    if found is None:
        found = ET.Element(tag)
        topic.insert(len([c for c in topic if c.tag in ("title", "stream", "mandate", "next", "reviewed")]), found)
    found.text = value


def log(topic: ET.Element, kind: str, text: str, **more) -> None:
    entries = topic.find("log")
    if entries is None:
        entries = ET.SubElement(topic, "log")
    entry = ET.SubElement(entries, "entry", at=stamp(), kind=kind, **more)
    entry.text = text


def csv_status(topic: ET.Element) -> str:
    """What the life engine sees: a recurring topic waits as Scheduled until it is due."""
    status = topic.get("status", "To do")
    if status in OPEN and topic.get("due", "") > today().isoformat():
        return SCHEDULED
    return status


def safe_link(href: str) -> str:
    return href if re.match(r"https?://", href or "") and len(href) <= 2000 else ""
