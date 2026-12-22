"""Tests for singine calendar connect, sign-in, sync and disconnect, against a stand-in for Google on this machine."""

import argparse
import base64
import contextlib
import hashlib
import http.server
import io
import json
import re
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from datetime import date
from pathlib import Path
from unittest.mock import patch

from singine import google_calendar as gc, message, topicspace, undo
from singine import timespace as ts
from singine.message import Refused

TODAY = date(2026, 12, 20)
ME = "me@example.com"


class FakeGoogle(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, body):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def handle_one(self):
        g = self.server
        if g.drops:                                      # hang up without an answer
            g.drops -= 1
            self.close_connection = True
            return self.connection.close()
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        path, _, query = self.path.partition("?")
        q = dict(urllib.parse.parse_qsl(query))
        if path == "/token":
            f = dict(urllib.parse.parse_qsl(raw.decode()))
            if f.get("refresh_token") == "dead":
                return self.reply(400, {"error": "invalid_grant"})
            g.tokens.append(f)
            return self.reply(200, {"access_token": "T", "refresh_token": "R", "scope": g.scope})
        if path == "/revoke":
            g.revoked.append(raw)
            return self.reply(200, {})
        if path.startswith("/ical/"):
            return self.reply(g.ics_status, g.ics.encode())
        if self.headers.get("Authorization") != "Bearer T":
            return self.reply(401, {"error": {"message": "Who?"}})
        g.calls.append(self.command)
        if self.command != "GET":
            if not g.writes:                             # Google fails halfway
                return self.reply(503, {"error": {"message": "Backend Error"}})
            g.writes -= 1
        base = "/api/calendars/" + urllib.parse.quote(ME, safe="") + "/events"
        if not path.startswith(base):
            return self.reply(404, {"error": {"message": "Not Found"}})
        eid = path[len(base) + 1:]
        if self.command == "GET":
            live = [e for e in g.events.values() if e["status"] != "cancelled"]
            if "privateExtendedProperty" in q:
                live = [e for e in live if e.get("extendedProperties", {}).get("private", {}).get("singine") == "topic"]
            n = int(q.get("pageToken", 0))               # two a page
            page = {"items": live[n:n + 2], "accessRole": g.role}
            if n + 2 < len(live):
                page["nextPageToken"] = str(n + 2)
            return self.reply(200, page)
        if self.command == "DELETE":
            if g.events.get(eid, {}).get("status") in (None, "cancelled"):
                return self.reply(410, {"error": {"message": "Gone"}})
            g.events[eid]["status"] = "cancelled"
            return self.reply(204, b"")
        body = json.loads(raw)
        for at in (body.get("start"), body.get("end")):
            if at and not re.fullmatch(r"\d{4}-\d\d-\d\d(T\d\d:\d\d:\d\d(Z|[+-]\d\d:\d\d))?", *at.values()):
                return self.reply(400, {"error": {"message": "Bad Request"}})
        if self.command == "POST":
            if body["id"] in g.events:
                return self.reply(409, {"error": {"message": "Duplicate"}})
            g.events[body["id"]] = body
        else:
            g.events[eid].update(body)
        self.reply(200, body)

    do_GET = do_POST = do_PATCH = do_DELETE = handle_one


ICS = """BEGIN:VCALENDAR
X-WR-CALNAME:Me
BEGIN:VEVENT
UID:a@google.com
DTSTART;VALUE=DATE:20261221
SUMMARY:Dentist
END:VEVENT
BEGIN:VEVENT
UID:singineabc@google.com
DTSTART;VALUE=DATE:20261221
SUMMARY:A topic that came from here
END:VEVENT
END:VCALENDAR
"""


class GoogleCalendar(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        (self.folder / "client.json").write_text(json.dumps({"installed": {
            "client_id": "C", "client_secret": "S", "project_id": "calendar-project"}}))
        (self.folder / "account.json").write_text(json.dumps({"owner": "someone@example.org", "project": "calendar-project"}))
        self.g = g = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeGoogle)
        g.drops, g.writes = 0, 999
        g.events, g.calls, g.tokens, g.revoked = {}, [], [], []
        g.scope, g.role, g.ics, g.ics_status = gc.SCOPE, "owner", ICS, 200
        threading.Thread(target=g.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(g.server_close)
        self.addCleanup(g.shutdown)
        url = f"http://127.0.0.1:{g.server_port}"
        for p in (patch.dict(message.HOMES, {"singine": self.folder / "home"}),
                  patch.dict("os.environ", {
                      "SINGINE_GOOGLE_CALENDAR_CLIENT": str(self.folder / "client.json"),
                      "SINGINE_GOOGLE_CALENDAR_ACCOUNT": str(self.folder / "account.json"),
                      "SINGINE_GOOGLE_CALENDAR_TOKEN": str(self.folder / "own/token.json")}),
                  patch.multiple(gc, FEEDS=url + "/ical/", API=url + "/api", TOKEN=url + "/token", REVOKE=url + "/revoke"),
                  patch.object(ts, "today", lambda: TODAY), patch.object(gc, "PAUSE", 0)):
            p.start()
            self.addCleanup(p.stop)
        self.secret = url + "/ical/me%40example.com/private-0a1b/basic.ics"
        self.space = topicspace.Space(self.folder / "data")
        self.tid = self.topic("Chess")

    def topic(self, title):
        return self.space.add(title, "Play", "self").get("id")

    def ready(self):
        gc.connect(self.secret)
        gc.keep_token("R")

    def live(self):
        return {e["summary"]: e for e in self.g.events.values() if e["status"] != "cancelled"}

    def test_addresses(self):
        self.assertEqual(gc.which(self.secret), (ME, self.secret))
        self.assertEqual(gc.which(gc.FEEDS + "me%40example.com/public/basic.ics"), (ME, None))
        self.assertEqual(gc.which(" me@example.com "), (ME, None))
        for bad in ("", "me", "https://evil.example/ical/me%40example.com/private-0a1b/basic.ics",
                    gc.FEEDS + "me%40example.com/private-0a1b/../x"):
            with self.assertRaises(Refused):
                gc.which(bad)

    def test_connect_reads_and_leaves_out_our_own(self):
        self.assertIn("1 events read", gc.connect(self.secret))
        self.assertEqual([e.get("title") for e in ts.calendar().iter("event")], ["Dentist"])
        self.assertEqual(gc.store().stat().st_mode & 0o777, 0o600)
        with self.assertRaises(Refused):
            gc.connect("other@example.com")

    def test_a_failed_read_keeps_what_was_there_and_the_address_to_itself(self):
        gc.connect(self.secret)
        self.g.ics_status = 404
        with self.assertRaises(Refused) as caught:
            gc.pull()
        self.assertNotIn("0a1b", str(caught.exception))
        self.assertEqual(len(list(ts.calendar().iter("event"))), 1)

    def test_a_first_connection_that_fails_leaves_nothing(self):
        self.g.ics_status = 404
        with self.assertRaises(Refused):
            gc.connect(self.secret)
        self.assertEqual(gc.state(), {})

    def test_write_change_and_remove(self):
        self.ready()
        mine = {"id": "theirs", "summary": "Not singine's", "status": "confirmed"}
        copied = {"id": "copy", "summary": "Copy", "status": "confirmed",
                  "extendedProperties": {"private": {"singine": "topic"}}}
        self.g.events.update(theirs=mine, copy=copied)
        ts.put(self.space, self.tid, "day", "1405-10-01")
        ts.put(self.space, self.tid, "week", "2026-12-22")
        self.assertEqual(len(gc.sync(self.space, dry=True)[1]), 2)
        self.assertEqual(len(self.g.events), 2)                             # a dry run writes nothing
        self.assertEqual([s[0] for s in gc.sync(self.space)[1]], ["add", "add"])
        spans = sorted((e["start"]["date"], e["end"]["date"]) for e in self.g.events.values() if "start" in e)
        self.assertEqual(spans, [("2026-12-19", "2026-12-26"), ("2026-12-22", "2026-12-23")])
        self.assertTrue(all(e["visibility"] == "private" for e in self.g.events.values() if "start" in e))
        self.g.calls.clear()
        self.assertEqual(gc.sync(self.space)[1], [])
        self.assertEqual(set(self.g.calls), {"GET"})                        # nothing to do, nothing written
        topic = self.space.load(self.tid)
        topic.find("title").text = "Chess club"
        self.space.save(topic)
        self.assertEqual([s[0] for s in gc.sync(self.space)[1]], ["change", "change"])
        for w in topic.findall("when"):
            ts.take_off(self.space, self.tid, w.get("id"))
        self.assertEqual([s[0] for s in gc.sync(self.space)[1]], ["remove", "remove"])
        self.assertEqual(set(self.live()), {"Not singine's", "Copy"})
        ts.put(self.space, self.tid, "day", "1405-10-01")                   # back again: Google kept the id
        self.assertEqual([s[0] for s in gc.sync(self.space)[1]], ["add"])
        self.assertIn("Chess club", self.live())

    def test_a_planned_block_is_written_with_its_times(self):
        self.ready()
        topic = self.space.load(self.tid)
        ts.ET.SubElement(topic, "when", id="p", kind="day", date="2026-12-26", plan="2026-12-26", block="10:00",
                         start="2026-12-26T10:00+03:30", end="2026-12-26T11:30+03:30")
        self.space.save(topic)
        gc.sync(self.space)
        self.assertEqual(self.live()["Chess"]["start"], {"dateTime": "2026-12-26T10:00:00+03:30"})
        self.assertEqual(gc.sync(self.space)[1], [])

    def test_a_dropped_connection_is_tried_again_but_not_for_ever(self):
        self.ready()
        ts.put(self.space, self.tid, "day", "2026-12-22")
        self.g.drops = 2
        gc.sync(self.space)
        self.assertEqual(set(self.live()), {"Chess"})
        self.g.drops = 99
        with self.assertRaisesRegex(OSError, "could not be reached"):
            gc.google()
        self.assertEqual(self.g.drops, 96)

    def command(self, *words):
        """(exit code, what it prints) of singine calendar …"""
        parser = argparse.ArgumentParser()
        ts.add_calendar_parser(parser.add_subparsers())
        out = io.StringIO()
        with patch("singine.governance.SPACE", self.space), contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            args = parser.parse_args(["calendar", *words])
            return args.func(args), out.getvalue()

    def two_changes(self):
        self.ready()
        gc.sync(self.space)
        for day in ("2026-12-22", "2026-12-23"):
            ts.put(self.space, self.tid, "day", day)
        gc.sync(self.space)
        self.assertEqual(undo.owed(), {})

    def days(self):
        return sorted(e["start"]["date"] for e in self.g.events.values() if e["status"] != "cancelled")

    def test_undo_again_after_a_network_problem_finishes_the_same_undo(self):
        self.two_changes()
        self.g.drops = 99
        code, said = self.command("undo")
        self.assertEqual(code, 0)
        self.assertIn("waits for Google", said)
        self.assertIn("waiting for Google", self.command("history")[1])
        self.assertIn("waiting", undo.as_xml()[0].attrib)
        self.assertIn("waits for Google", self.command("undo")[1])                  # still no network: still the same one
        self.assertEqual(len(self.space.load(self.tid).findall("when")), 1)
        self.g.drops = 0
        self.assertIn("Nothing else was undone", self.command("undo")[1])
        self.assertEqual((self.days(), len(undo.owed())), (["2026-12-22"], 0))
        self.command("undo")                                                        # now the one before it
        self.assertEqual(self.days(), [])
        self.assertIn("nothing to undo", self.command("undo")[1])

    def test_the_service_sends_what_waits(self):
        self.two_changes()
        self.g.drops = 99
        self.command("undo")
        self.g.drops = 0
        self.g.ics_status = 500                                                     # reading fails; sending comes first
        with self.assertRaises(Refused):
            gc.look(self.space, -gc.READ)
        self.assertEqual((self.days(), undo.owed()), (["2026-12-22"], {}))

    def test_stopped_halfway_and_then_undone_is_still_put_right(self):
        self.ready()
        gc.sync(self.space)
        before = gc.state()["digest"]
        with self.space.locked():
            topic = self.space.load(self.tid)
            with undo.transaction(self.space, [topic], "Two at once"):
                for n in ("22", "23"):
                    ts.ET.SubElement(topic, "when", id=n, kind="day", date=f"2026-12-{n}")
        self.g.writes = 1
        self.assertIn("waits for Google", gc.follow(self.space))
        self.assertEqual(len(self.days()), 1)
        undo.undo(self.space)
        self.assertEqual(gc.digest(gc.wanted(self.space.all())), before)            # looks as if nothing is to be done
        self.g.writes = 999
        gc.look(self.space, gc.clock.monotonic())
        self.assertEqual((self.days(), undo.owed(), gc.state().get("halfway")), ([], {}, None))

    def test_a_change_made_while_sending_is_still_owed(self):
        self.two_changes()
        ts.put(self.space, self.tid, "day", "2026-12-24")
        push = gc.push

        def meanwhile(*given):
            done = push(*given)
            undo.undo(self.space)
            return done
        with patch.object(gc, "push", meanwhile):
            gc.deliver(self.space)
        self.assertEqual(len(undo.owed()), 1)
        gc.deliver(self.space)
        self.assertEqual((len(self.days()), undo.owed()), (2, {}))

    def test_repeats(self):
        ts.put(self.space, self.tid, "day", "1405-09-30", "yearly-jalali")
        ts.put(self.space, self.tid, "day", "2026-12-21", "weekly")
        events = gc.wanted(self.space.all()).values()
        self.assertEqual(sorted(e["start"]["date"] for e in events if not e["recurrence"]),
                         [ts.from_jalali(y, 9, 30).isoformat() for y in range(1405, 1409)])
        self.assertEqual([e["recurrence"] for e in events if e["recurrence"]], [["RRULE:FREQ=WEEKLY"]])

    def test_a_season_ends_with_the_season(self):
        ts.put(self.space, self.tid, "season", "1405-10-15")
        (e,) = gc.wanted(self.space.all()).values()
        self.assertEqual((e["start"]["date"], e["end"]["date"]), ("2026-12-22", "2027-03-21"))

    def test_done_stops_the_repeats(self):
        for repeat in ("weekly", "yearly-gregorian"):
            ts.put(self.space, self.tid, "day", "2026-12-14", repeat)
        topic = self.space.load(self.tid)
        topic.set("status", "Done")
        for entry in topic.iter("entry"):
            entry.set("at", "2026-12-20T10:00:00Z")
        events = list(gc.wanted([topic]).values())
        self.assertEqual({e["start"]["date"] for e in events}, {"2026-12-14"})
        self.assertIn(["RRULE:FREQ=WEEKLY;UNTIL=20261220"], [e["recurrence"] for e in events])

    def test_the_service_waits_for_the_first_sync_and_then_follows(self):
        self.ready()
        ts.put(self.space, self.tid, "day", "2026-12-22")
        read = gc.look(self.space, -gc.READ)
        self.assertEqual(self.g.events, {})
        gc.sync(self.space)
        ts.put(self.space, self.tid, "day", "2026-12-23")
        self.assertEqual(gc.look(self.space, read), read)
        self.assertEqual(len(self.g.events), 2)
        self.g.calls.clear()
        gc.look(self.space, read)
        self.assertEqual(self.g.calls, [])                                  # no change here: Google is left alone

    def browser(self, changed=None):
        def go(url):
            q = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(url).query))
            self.asked = q
            back = {"code": "K", "state": q["state"], **(changed or {})}

            def visit():
                with self.assertRaises(urllib.error.HTTPError):             # somebody else's answer is not taken
                    urllib.request.urlopen(q["redirect_uri"] + "/?code=evil&state=no")
                urllib.request.urlopen(q["redirect_uri"] + "/?" + urllib.parse.urlencode(back)).read()
            threading.Thread(target=visit, daemon=True).start()
        return go

    def test_sign_in(self):
        gc.connect(self.secret)
        gc.sign_in(lambda text: None, self.browser())
        self.assertEqual(gc.refresh_token(), "R")
        self.assertEqual(gc.token_file().stat().st_mode & 0o777, 0o600)
        self.assertNotIn('"R"', gc.store().read_text())
        self.assertEqual(self.asked["scope"], "https://www.googleapis.com/auth/calendar.events")
        given = self.g.tokens[0]
        self.assertEqual(given["code"], "K")
        challenge = base64.urlsafe_b64encode(hashlib.sha256(given["code_verifier"].encode()).digest()).rstrip(b"=").decode()
        self.assertEqual(self.asked["code_challenge"], challenge)

    def test_sign_in_refused(self):
        gc.connect(self.secret)
        for setup, changed in ((lambda: None, {"code": "", "error": "access_denied"}),
                               (lambda: setattr(self.g, "scope", "openid"), None),
                               (lambda: (setattr(self.g, "scope", gc.SCOPE), setattr(self.g, "role", "reader")), None)):
            setup()
            with self.assertRaises(Refused):
                gc.sign_in(lambda text: None, self.browser(changed))
            self.assertIsNone(gc.refresh_token())

    def test_ended_sign_in_says_so(self):
        self.ready()
        gc.keep_token("dead")
        with self.assertRaisesRegex(Refused, "sign-in has ended"):
            gc.push({})

    def test_disconnect(self):
        self.ready()
        ts.put(self.space, self.tid, "day", "2026-12-22")
        gc.sync(self.space)
        gc.disconnect(clear=True)
        self.assertEqual((self.live(), gc.state(), list(ts.calendar().iter("event"))), ({}, {}, []))
        self.assertEqual(self.g.revoked, [b"token=R"])
        self.assertIsNone(gc.as_xml())
        self.assertFalse(gc.token_file().exists())

    def test_the_client_is_the_calendars_own(self):
        photos = self.folder / "photos.json"
        photos.write_text(json.dumps({"installed": {"client_id": "P", "client_secret": "P", "project_id": "photos"}}))
        with patch.dict("os.environ", {"SINGINE_GOOGLE_CREDENTIALS": str(photos)}):
            self.assertEqual(gc.client(), ("C", "S"))                       # Photos' variable means nothing here
        with patch.dict("os.environ", {"SINGINE_GOOGLE_CALENDAR_CLIENT": str(photos)}):
            with self.assertRaisesRegex(Refused, "calendar-project"):
                gc.client()
        with patch.dict("os.environ", {"SINGINE_GOOGLE_CALENDAR_CLIENT": str(self.folder / "none.json")}):
            with self.assertRaisesRegex(Refused, "calendar-project"):
                gc.client()

    def test_status_shows_no_secrets(self):
        self.ready()
        shown = ts.ET.tostring(ts.answer(self.space, "").find("google")).decode()
        self.assertIn(ME, shown)
        self.assertNotIn("0a1b", shown)


if __name__ == "__main__":
    unittest.main()
