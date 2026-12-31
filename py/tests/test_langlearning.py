"""Tests for singine tools langlearning: students.db, who may change it, and start/stop."""

import argparse
import contextlib
import http.client
import io
import json
import socket
import sqlite3
import tempfile
import threading
import time
import unittest
import warnings
from pathlib import Path

from singine import langlearning as ll

ADA = {"name": "Ada", "lv": {"L": "B1", "R": "B1+", "S": "A2+", "W": "Pre-A1"}, "ok": {"320": 1, "7": 1}, "updated": 5}


class Folder(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name).resolve()
        (self.folder / "site").mkdir()
        (self.folder / "site" / "index.html").write_text("<title>Planner</title>")


class Database(Folder):
    def setUp(self):
        super().setUp()
        self.db = ll.Students(self.folder / "students.db")

    def test_a_student_comes_back_as_it_was_saved(self):
        self.db.put("s1", ADA)
        self.assertEqual(ll.Students(self.db.path).all(), {"s1": ADA})

    def test_an_unticked_goal_goes(self):
        self.db.put("s1", ADA)
        self.db.put("s1", {**ADA, "ok": {"7": 1}})
        self.assertEqual(self.db.all()["s1"]["ok"], {"7": 1})

    def test_only_new_leaves_a_student_alone(self):
        self.db.put("s1", ADA)
        self.assertFalse(self.db.put("s1", {**ADA, "name": "Old"}, only_new=True))
        self.assertEqual(self.db.all()["s1"], ADA)

    def test_delete_takes_the_goals_too(self):
        self.db.put("s1", ADA)
        self.db.delete("s1")
        with contextlib.closing(sqlite3.connect(self.db.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM goals").fetchone(), (0,))

    def test_bad_students_are_refused(self):
        for change in ({"name": 1}, {"lv": {"L": "B1"}}, {"lv": {**ADA["lv"], "L": "Z9"}}, {"ok": {"x": 1}},
                       {"ok": []}, {"updated": "now"}):
            with self.subTest(change), self.assertRaises(ValueError):
                self.db.put("s1", {**ADA, **change})
        self.assertEqual(self.db.all(), {})


class Web(Folder):
    def setUp(self):
        super().setUp()
        self.server = ll.Server(self.folder, 0, "secret")
        self.port = self.server.server_port
        thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def ask(self, method, path, body=None, **headers):
        headers = {"Host": f"localhost:{self.port}", **{k.replace("_", "-"): v for k, v in headers.items()}}
        with contextlib.closing(http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)) as http_:
            http_.request(method, path, json.dumps(body) if body is not None else None, headers)
            answer = http_.getresponse()
            return answer.status, answer.read()

    def test_the_page_saves_lists_and_deletes(self):
        ours = f"http://localhost:{self.port}"
        self.assertEqual(self.ask("PUT", "/api/students/s1", ADA, Origin=ours)[0], 200)
        self.assertEqual(json.loads(self.ask("GET", "/api/students")[1]), {"s1": ADA})
        self.assertEqual(self.ask("DELETE", "/api/students/s1", Origin=ours)[0], 200)
        self.assertEqual(json.loads(self.ask("GET", "/api/students")[1]), {})

    def test_others_are_refused(self):
        for name, asked in {
            "another site": ("PUT", {"Origin": "https://example.org"}),
            "no origin": ("PUT", {}),
            "another site deletes": ("DELETE", {"Origin": "https://example.org"}),
            "another name for this PC": ("GET", {"Host": f"example.org:{self.port}"}),
        }.items():
            with self.subTest(name):
                path = "/api/students" if asked[0] == "GET" else "/api/students/s1"
                self.assertEqual(self.ask(asked[0], path, ADA if asked[0] == "PUT" else None, **asked[1])[0], 403)
        self.assertEqual(self.ask("POST", "/api/stop", Authorization="Bearer wrong")[0], 403)
        self.assertEqual(self.server.students.all(), {})

    def test_the_database_is_not_served(self):
        self.assertEqual(self.ask("GET", "/")[0], 200)
        for path in ("/students.db", "/../students.db", "/%2e%2e/students.db", "/..%5cstudents.db"):
            with self.subTest(path):
                status, data = self.ask("GET", path)
                self.assertIn(status, (301, 404))       # Python ignores a part like ..\\x: that leaves /
                self.assertNotIn(b"SQLite", data)

    def test_a_bad_student_is_a_bad_request(self):
        self.assertEqual(self.ask("PUT", "/api/students/s1", {}, Origin=f"http://localhost:{self.port}")[0], 400)


class Commands(Folder):
    def gone(self):
        """Windows frees the log a moment after the server has stopped."""
        for _ in range(100):
            with contextlib.suppress(PermissionError):
                return (self.folder / "langlearning.log").unlink(missing_ok=True)
            time.sleep(0.05)

    def run_(self, *words):
        parser = argparse.ArgumentParser()
        ll.add_tools_parser(parser.add_subparsers())
        args = parser.parse_args(["tools", "langlearning", *words, "--dir", str(self.folder)])
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(out), \
                warnings.catch_warnings():
            warnings.simplefilter("ignore", ResourceWarning)    # the server is meant to outlive `start`
            return args.func(args), out.getvalue()

    def test_start_twice_status_stop(self):
        self.addCleanup(self.gone)
        self.addCleanup(self.run_, "stop")
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = str(s.getsockname()[1])
        self.assertEqual(self.run_("status")[0], 1)
        code, first = self.run_("start", "--no-browser", "--port", port)
        self.assertEqual((code, port in first), (0, True), first)
        self.assertEqual(self.run_("start", "--no-browser", "--port", port), (0, first))
        self.assertEqual(self.run_("status"), (0, first))
        self.assertEqual(self.run_("stop")[0], 0)
        self.assertEqual(self.run_("status")[0], 1)
        self.assertTrue((self.folder / "students.db").is_file())

    def test_a_port_in_use_is_said(self):
        self.addCleanup(self.gone)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            s.listen()
            code, said = self.run_("start", "--no-browser", "--port", str(s.getsockname()[1]))
        self.assertEqual(code, 1)
        self.assertIn("cannot serve on port", said)


if __name__ == "__main__":
    unittest.main()
