"""Tests for singine.topicspace: XML topics, topics.csv for the life engine, done and recurring."""

import csv
import io
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

from singine import topicspace as ts
from singine.message import Refused

CSV = """Topic,Stream,Status,Mandate (source of legitimacy),Next action,Last reviewed,Added,Recurrence
Rename the display name,Lutino Institute,To do,audience,,,2026-12-17T10:00,
"Entity, management",Admin,To do,entity,Weekly sync,,2026-12-17T10:05,weekly
"""


def rows(space):
    return list(csv.DictReader(io.StringIO(space.csv.read_text())))


class SpaceTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name)
        (self.data / "topics.csv").write_text(CSV)
        self.space = ts.Space(self.data)
        self.space.sync()
        self.ids = {t.findtext("title"): t.get("id") for t in self.space.all()}

    def test_first_sync_turns_the_csv_into_documents(self):
        self.assertEqual(len(self.space.all()), 2)
        self.assertEqual((self.data / "topics.csv.before-xml").read_text(), CSV)
        self.assertEqual([r["Topic"] for r in rows(self.space)], ["Rename the display name", "Entity, management"])
        weekly = self.space.load(self.ids["Entity, management"])
        self.assertEqual((weekly.get("recurrence"), weekly.findtext("next"), weekly.findtext("mandate")),
                         ("weekly", "Weekly sync", "entity"))
        self.assertEqual(weekly.get("id"), ts.topic_id("Entity, management", "2026-12-17T10:05"))

    def test_what_the_life_engine_writes_is_taken_in(self):
        text = self.space.csv.read_text().replace("Rename the display name,Lutino Institute,To do",
                                                  "Rename the display name,Lutino Institute,Done")
        self.space.csv.write_text(text + "From a feed,Podcast,To do,audience,,,2026-12-18T09:00,\n")
        self.space.sync()
        self.assertEqual(self.space.load(self.ids["Rename the display name"]).get("status"), "Done")
        added = self.space.load(ts.topic_id("From a feed", "2026-12-18T09:00"))
        self.assertEqual(added.find("source").get("kind"), "life-engine")
        self.space.sync()                                       # nothing new: nothing changes
        self.assertEqual(len(self.space.all()), 3)

    def test_one_off_topic_is_done(self):
        tid = self.ids["Rename the display name"]
        self.space.note(tid, "Asked the designer", next_action="Check the new name")
        topic = self.space.done(tid)
        self.assertEqual(topic.get("status"), "Done")
        self.assertEqual([e.get("kind") for e in topic.findall("log/entry")], ["created", "note", "next", "done"])
        self.assertEqual(rows(self.space)[0]["Status"], "Done")
        with self.assertRaises(Refused):
            self.space.done(tid)

    def test_recurring_topic_comes_back(self):
        tid = self.ids["Entity, management"]
        topic = self.space.done(tid, "Synced")
        due = (date.today() + timedelta(days=7)).isoformat()
        self.assertEqual((topic.get("status"), topic.get("due")), ("To do", due))
        self.assertEqual(rows(self.space)[1]["Status"], "Scheduled")        # not live for the engine
        with self.assertRaises(Refused):
            self.space.done(tid)                                            # not due yet
        with patch.object(ts, "today", return_value=date.today() + timedelta(days=7)):
            self.space.write_csv()
            self.assertEqual(rows(self.space)[1]["Status"], "To do")       # due: live again
            self.assertEqual(self.space.done(tid).get("due"), (date.today() + timedelta(days=14)).isoformat())

    def test_recurrences(self):
        d = date(2026, 1, 31)
        for words, expected in (("daily", date(2026, 2, 1)), ("weekly", date(2026, 2, 7)),
                                ("monthly", date(2026, 2, 28)), ("quarterly", date(2026, 4, 30)),
                                ("yearly", date(2027, 1, 31)), ("every 3 days", date(2026, 2, 3)),
                                ("every 2 weeks", date(2026, 2, 14)), ("every 2 months", date(2026, 3, 31))):
            with self.subTest(words):
                self.assertEqual(ts.next_due(words, d), expected)
        with self.assertRaises(Refused):
            ts.next_due("when I feel like it", d)

    def test_adding_from_a_source(self):
        source = {"kind": "feed", "ref": "feed:abc/def", "href": "https://x.example/p/1", "label": "Episode 1"}
        topic = self.space.add("Listen to episode 1", "Podcast", "Audience", source=source)
        self.assertEqual((topic.findtext("mandate"), topic.find("source").get("href")), ("audience", source["href"]))
        for again in ({"title": "Other title", "source": source}, {"title": "Listen to episode 1", "source": None}):
            with self.subTest(again), self.assertRaises(Refused):
                self.space.add(again["title"], "Podcast", "audience", source=again["source"])
        bad = {**source, "ref": "feed:x", "href": "javascript:alert(1)"}
        self.assertEqual(self.space.add("Another", "P", "self", source=bad).find("source").get("href"), "")
        for title, mandate, recurrence in (("", "self", ""), ("t", "two words!", ""), ("t", "self", "sometimes")):
            with self.subTest(title=title, mandate=mandate), self.assertRaises(Refused):
                self.space.add(title, "S", mandate, recurrence)

    def test_ids_are_checked(self):
        for bad in ("../x", "", "ABCDEF0123456789"):
            with self.subTest(bad), self.assertRaises(Refused):
                self.space.load(bad)
        with self.assertRaises(KeyError):
            self.space.load("0" * 16)


if __name__ == "__main__":
    unittest.main()
