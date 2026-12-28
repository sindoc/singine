"""singine private: content goes to the private repository; secrets never do."""

import os
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from singine import governance, message, private_content as pc
from singine.message import Refused


def git(repo, *args):
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


class PrivateContent(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.repo, self.singine, self.silkpage = root / "private", root / "singine", root / "silkpage"
        self.repo.mkdir()
        git(self.repo, "init", "-q")
        git(self.repo, "config", "user.email", "test@example.org")
        git(self.repo, "config", "user.name", "Test")
        (self.singine / "time").mkdir(parents=True)
        (self.singine / "time" / "birthdays.xml").write_text('<birthdays><person name="Parisa"/></birthdays>')
        (self.singine / "time" / "google.json").write_text('{"address": "secret"}')
        (self.singine / "tls").mkdir()
        (self.singine / "tls" / "root.key").write_text("KEY")
        (self.singine / "people" / "pictures").mkdir(parents=True)
        (self.singine / "people" / "pictures" / "p1.jpg").write_bytes(b"\xff\xd8 one")
        (self.singine / "people" / "pictures" / ".lock").write_text("")
        with sqlite3.connect(self.singine / "people" / "people.db") as db:
            db.execute("create table person (name text)")
            db.execute("insert into person values ('Leila')")
        self.life = root / "life"
        for p in (patch.object(governance, "DATA_DIR", self.life),
                  patch.dict(message.HOMES, {"singine": self.singine, "silkpage": self.silkpage}),
                  patch.dict(os.environ, {"SINGINE_PRIVATE_CONTENT": str(self.repo)})):
            p.start()
            self.addCleanup(p.stop)

    def test_content_is_saved_and_secrets_are_not(self):
        self.assertIn("committed", pc.save())
        saved = {str(p.relative_to(self.repo)) for p in self.repo.rglob("*") if p.is_file() and ".git" not in p.parts}
        self.assertEqual(saved, {"singine/time/birthdays.xml", "singine/people/pictures/p1.jpg", "singine/people/people.db"})
        with sqlite3.connect(self.repo / "singine/people/people.db") as db:
            self.assertEqual(db.execute("select name from person").fetchall(), [("Leila",)])
        (self.singine / "people" / "pictures" / "p1.jpg").unlink()        # a picture taken away is taken away there too
        pc.save()
        self.assertFalse((self.repo / "singine/people/pictures/p1.jpg").exists())

    def test_restore_brings_it_back_privately(self):
        pc.save()
        (self.singine / "time" / "birthdays.xml").unlink()
        pc.restore()
        back = self.singine / "time" / "birthdays.xml"
        self.assertIn("Parisa", back.read_text())
        self.assertEqual(back.stat().st_mode & 0o777, 0o600)

    def test_topics_are_saved_and_restored(self):
        (self.life / "topics").mkdir(parents=True)
        topic, table = self.life / "topics" / "0123456789abcdef.xml", self.life / "topics.csv"
        topic.write_text("<topic>Renew the passport</topic>")
        table.write_text("Topic,Stream\nRenew the passport,Home\n")
        (self.life / "topics" / ".lock").write_text("")
        pc.save()
        self.assertFalse((self.repo / "life-engine/topics/.lock").exists())
        topic.unlink()
        table.unlink()
        pc.restore()
        self.assertIn("Renew the passport", topic.read_text())
        self.assertIn("Home", table.read_text())

    def test_never_into_a_public_code_repository(self):
        (self.repo / "content-policy").write_text("allow **\n")
        with self.assertRaisesRegex(Refused, "public code repository"):
            pc.save()
        (self.repo / "content-policy").unlink()
        git(self.repo, "remote", "add", "origin", "git@github.com:sindoc/singine.git")
        with self.assertRaisesRegex(Refused, "public repositories"):
            pc.save()


if __name__ == "__main__":
    unittest.main()
