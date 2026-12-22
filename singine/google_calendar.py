"""Google Calendar and the time space: read what is in it, and write topics' dates to it.

Two separate permissions, because Google has no single one for both:
  reading   the calendar's secret iCal address; its events join the others in calendar.xml
  writing   a sign-in (OAuth, this machine only) that may change events on calendars you own

Singine is the source for topics' dates, so it only ever changes or deletes events it made:
their ids start with “singine” and they carry its mark. Of a topic only the title and the
dates leave this machine, and the events are private, also on a calendar others can see.
The address is kept in google.json, the sign-in in calendar-token.json; both readable by you only.
Who owns the app registration (the Google account and Cloud project) is in calendar-account.json,
beside the client, so the code names no one. See docs/private-data.md.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import fcntl
import getpass
import hashlib
import http.client
import http.server
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time as clock
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date, datetime
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Tuple

from . import message, timespace, topicspace, undo
from .message import Refused

FEEDS = "https://calendar.google.com/calendar/ical/"
API = "https://www.googleapis.com/calendar/v3"
CONSENT = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN = "https://oauth2.googleapis.com/token"
REVOKE = "https://oauth2.googleapis.com/revoke"
SCOPE = "https://www.googleapis.com/auth/calendar.events"
MARK = "singine"                     # the start of our event ids, and the name of the private property
AHEAD = 3                            # years of a yearly date that are written ahead
PAUSE = 1                            # seconds before a dropped connection is tried again
WAKE = threading.Event()             # something changed here: look now
LOOK, READ = 60, 15 * 60             # seconds: how often the service looks for changes here, and reads Google
NOTE = "From singine. Change the title or the date there: singine writes them again."


# ── what is kept ─────────────────────────────────────────────────────────────

def store() -> Path:
    return timespace.store().with_name("google.json")


def state() -> dict:
    try:
        return json.loads(store().read_text())
    except FileNotFoundError:
        return {}


def write(path: Path, what) -> None:
    """Replace a file that only you may read."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_suffix(".new")
    with open(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        json.dump(what, f, indent=1)
    temporary.replace(path)


def keep(**changes) -> dict:
    """Change the state; a value of None is forgotten."""
    now = {k: v for k, v in {**state(), **changes}.items() if v is not None}
    write(store(), now)
    return now


@contextlib.contextmanager
def alone() -> Iterator[None]:
    """One at a time: the service and a command may both want to write."""
    store().parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(store().with_name(".google.lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def which(address: str) -> Tuple[str, Optional[str]]:
    """(calendar id, secret address or None) from a calendar id or one of Google's iCal addresses."""
    address = address.strip()
    found = re.fullmatch(re.escape(FEEDS) + r"([^/?#]+)/(public|private-[0-9a-f]+)/(?:basic|full)\.ics", address)
    cid = urllib.parse.unquote(found.group(1)) if found else address
    if not re.fullmatch(r"[^\s/@?#]+@[^\s/@?#]+", cid):
        raise Refused("Give a calendar id (an e-mail address), or its secret address in iCal format from Google "
                      "Calendar's settings.")
    return cid, address if found and found.group(2) != "public" else None


# ── talking to Google ────────────────────────────────────────────────────────

def fetch(url: str, body: Optional[bytes] = None, headers: Optional[Dict[str, str]] = None,
          method: Optional[str] = None, tries: int = 3) -> Tuple[int, bytes]:
    """(status, body). A dropped connection is tried again: every write names its event, so twice is the same as once.
    Addresses can be secret, so they are never in an error."""
    while True:
        tries -= 1
        try:
            request = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
            with urllib.request.urlopen(request, timeout=30) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()
        except (OSError, ValueError, http.client.HTTPException) as exc:
            if tries < 1 or isinstance(exc, ValueError):
                raise OSError("Google could not be reached: "
                              f"{getattr(exc, 'reason', None) or type(exc).__name__}") from None
            clock.sleep(PAUSE)


def said(body: bytes) -> str:
    """Google's own words for what went wrong."""
    try:
        error = json.loads(body).get("error")
        return (error.get("message") if isinstance(error, dict) else json.loads(body).get("error_description") or error) or ""
    except (ValueError, AttributeError):
        return ""


def settings(name: str, variable: str) -> Path:
    """Calendar's own files; Google Photos has another app registration and its own token."""
    return Path(os.environ.get(variable) or Path.home() / ".config" / "singine" / "google" / name)


def client_file() -> Path:
    return settings("calendar-oauth-client.json", "SINGINE_GOOGLE_CALENDAR_CLIENT")


def token_file() -> Path:
    return settings("calendar-token.json", "SINGINE_GOOGLE_CALENDAR_TOKEN")


def account_file() -> Path:
    return settings("calendar-account.json", "SINGINE_GOOGLE_CALENDAR_ACCOUNT")


def account() -> Dict[str, str]:
    """Who owns the app registration, {"owner": Google account, "project": Cloud project id}: private, so not in the code."""
    try:
        given = json.loads(account_file().read_text())
    except (FileNotFoundError, ValueError):
        given = {}
    return {"owner": str(given.get("owner", "")), "project": str(given.get("project", ""))}


def project_text() -> str:
    who = account()
    if not who["project"]:
        return f"your Google Cloud project (name it in {account_file()})"
    return f"Google Cloud project {who['project']}" + (f", owned by {who['owner']}," if who["owner"] else "")


def client() -> Tuple[str, str]:
    """The app registration: the desktop OAuth client of the project in calendar-account.json."""
    path = client_file()
    try:
        given = json.loads(path.read_text())
    except FileNotFoundError:
        raise Refused(f"There is no OAuth client for the calendar at {path}. In {project_text()} "
                      f"make one for a desktop app, and save its JSON there.") from None
    one = given.get("installed")
    if not one:
        raise Refused(f"{path} is not for a desktop app.")
    project = account()["project"]
    if project and one.get("project_id") != project:
        raise Refused(f"{path} is from the Google Cloud project {one.get('project_id')}; the calendar uses {project}.")
    return one["client_id"], one["client_secret"]


def refresh_token() -> Optional[str]:
    try:
        return json.loads(token_file().read_text()).get("refresh_token")
    except FileNotFoundError:
        return None


def keep_token(refresh: str) -> None:
    write(token_file(), {"refresh_token": refresh, "scope": SCOPE})


def ask_token(**fields) -> dict:
    cid, secret = client()
    status, body = fetch(TOKEN, urllib.parse.urlencode({"client_id": cid, "client_secret": secret, **fields}).encode(),
                         tries=1 if "code" in fields else 3)         # a code from the browser works once
    if status != 200:
        if b"invalid_grant" in body:
            raise Refused("The Google sign-in has ended. Again: singine calendar sign-in")
        raise Refused(f"Google refused the sign-in ({status}): {said(body)}")
    return json.loads(body)


class Google:
    """The events of one calendar."""

    def __init__(self, calendar: str, token: str):
        self.url = f"{API}/calendars/{urllib.parse.quote(calendar, safe='')}/events"
        self.headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

    def call(self, method: str, path: str = "", body: Optional[dict] = None, fine: tuple = ()) -> Tuple[int, dict]:
        status, answer = fetch(self.url + path, json.dumps(body).encode() if body is not None else None, self.headers, method)
        if status >= 300 and status not in fine:
            raise Refused(f"Google Calendar refused ({status}): {said(answer)}")
        return status, json.loads(answer) if answer and status < 300 else {}

    def ours(self) -> Dict[str, dict]:
        """The events singine made, by id."""
        found, page = {}, ""
        while True:
            ask = {"privateExtendedProperty": f"{MARK}=topic", "maxResults": "2500"}
            if page:
                ask["pageToken"] = page
            answer = self.call("GET", "?" + urllib.parse.urlencode(ask))[1]
            for e in answer.get("items", []):
                mark = e.get("extendedProperties", {}).get("private", {}).get(MARK)
                if e["id"].startswith(MARK) and mark == "topic" and "recurringEventId" not in e:
                    found[e["id"]] = e
            page = answer.get("nextPageToken", "")
            if not page:
                return found


def google() -> Google:
    refresh = refresh_token()
    if not refresh:
        raise Refused("singine may not write to Google Calendar yet. First: singine calendar sign-in")
    return Google(state()["calendar"], ask_token(grant_type="refresh_token", refresh_token=refresh)["access_token"])


def sign_in(show=print, browse=lambda url: subprocess.run(["open", url], check=False)) -> None:
    """Ask for permission in the browser; the answer comes back to this machine only."""
    calendar = state().get("calendar")
    if not calendar:
        raise Refused("Which calendar? First: singine calendar connect ADDRESS")
    cid, _ = client()
    expected, verifier, got = secrets.token_urlsafe(24), secrets.token_urlsafe(48), {}

    class Back(http.server.BaseHTTPRequestHandler):
        timeout = 10

        def do_GET(self):
            answer = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(self.path).query))
            ours = secrets.compare_digest(answer.get("state", "").encode(), expected.encode())
            if ours:
                got.update(answer)
            self.send_response(200 if ours else 404)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"singine has Google's answer. You can close this tab." if ours else b"Not here.")

        def log_message(self, *args):
            pass

    with http.server.HTTPServer(("127.0.0.1", 0), Back) as server:
        server.timeout = 5
        back = f"http://127.0.0.1:{server.server_port}"
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        url = CONSENT + "?" + urllib.parse.urlencode({
            "client_id": cid, "redirect_uri": back, "response_type": "code", "scope": SCOPE, "state": expected,
            "code_challenge": challenge, "code_challenge_method": "S256", "access_type": "offline",
            "prompt": "consent", "login_hint": calendar})
        show(f"Sign in as the owner of {calendar}. If no browser opens, open this:\n{url}")
        browse(url)
        end = clock.monotonic() + 300
        while not got and clock.monotonic() < end:
            server.handle_request()
    if "code" not in got:
        raise Refused(f"Google gave no permission: {got.get('error', 'no answer within five minutes')}")
    token = ask_token(grant_type="authorization_code", code=got["code"], code_verifier=verifier, redirect_uri=back)
    if "refresh_token" not in token or SCOPE not in token.get("scope", "").split():
        raise Refused("Google did not give permission to change events. Again, with the box ticked: singine calendar sign-in")
    status, answer = Google(calendar, token["access_token"]).call("GET", "?maxResults=1", fine=(404,))
    if status == 404 or answer.get("accessRole") != "owner":
        raise Refused(f"That Google account does not own {calendar}. Sign in with the one that does.")
    keep_token(token["refresh_token"])
    keep(error=None)


# ── reading ──────────────────────────────────────────────────────────────────

def pull() -> Optional[Tuple[int, int]]:
    """Read the calendar into the time space: (events, left out), or None without a secret address."""
    now = state()
    if not now.get("feed"):
        return None
    status, body = fetch(now["feed"])
    if status != 200 or b"BEGIN:VCALENDAR" not in body[:2000]:
        raise Refused(f"Google no longer gives the calendar at its secret address ({status}). If it was reset, connect "
                      "the new one: singine calendar connect ADDRESS")
    events, skipped, _ = timespace.read_ics(body.decode("utf-8"))
    events = [e for e in events if not e.get("key").startswith(MARK)]       # the topics we wrote there ourselves
    timespace.take_source(now["calendar"], events)
    keep(read=message.stamp())
    return len(events), skipped


# ── writing ──────────────────────────────────────────────────────────────────

def wanted(topics: List[ET.Element]) -> Dict[str, dict]:
    """The events that topics' dates should be, by id."""
    found = {}

    def add(topic: ET.Element, key: str, kind: str, first: date, rrule: str = "", at: tuple = ()) -> None:
        eid = MARK + hashlib.sha256(f"{topic.get('id')}|{key}".encode()).hexdigest()[:32]
        found[eid] = {
            "summary": topic.findtext("title") or "(no title)",
            "start": {"dateTime": at[0]} if at else {"date": first.isoformat()},
            "end": {"dateTime": at[1]} if at else {"date": (timespace.end_of(kind, first) + timespace.DAY).isoformat()},
            "recurrence": [rrule] if rrule else [],
            "visibility": "private", "transparency": "transparent", "status": "confirmed"}

    for topic in topics:
        is_open = topic.get("status") in topicspace.OPEN
        logged = [x.get("at", "")[:10] for x in topic.iter("entry") if x.get("at")]
        last = date.max if is_open else date.fromisoformat(max(logged)) if logged else timespace.today()
        for w in topic.findall("when"):
            kind, first, repeat = w.get("kind"), date.fromisoformat(w.get("date")), w.get("repeat", "")
            if repeat == "weekly":                       # a topic that is done stops coming back
                if is_open or first <= last:
                    add(topic, w.get("id"), kind, first,
                        "RRULE:FREQ=WEEKLY" + ("" if is_open else f";UNTIL={last:%Y%m%d}"))
            elif repeat:                                 # Google knows no Jalali years: each turn is an event
                calendar = repeat.partition("-")[2]
                for n in range(max(0, timespace.today().year - first.year) + AHEAD + 1):
                    d = timespace.start_of(kind, timespace.again(first, n, calendar))
                    if not n or d <= last:
                        add(topic, f"{w.get('id')}|{n}", kind, d)
            else:
                add(topic, w.get("id"), kind, first, at=(precise(w.get("start")), precise(w.get("end"))) if w.get("start") else ())
        if topic.get("due") and is_open:
            add(topic, "due", "day", date.fromisoformat(topic.get("due")))
    return found


def precise(at: str) -> str:
    """Google wants the seconds too."""
    return datetime.fromisoformat(at).isoformat(timespec="seconds")


def digest(want: Dict[str, dict]) -> str:
    return hashlib.sha256(json.dumps(want, sort_keys=True).encode()).hexdigest()


def moment(at: dict):
    """A day, or a moment: Google gives a time back in the calendar's own zone."""
    return at.get("date") or datetime.fromisoformat(at["dateTime"].replace("Z", "+00:00"))


def differs(have: dict, want: dict) -> bool:
    return (any(moment(have[k]) != moment(want[k]) for k in ("start", "end"))
            or any((have.get(k, "default") if k == "visibility" else have.get(k) or type(v)()) != v
                   for k, v in want.items() if k not in ("start", "end")))


def plan(have: Dict[str, dict], want: Dict[str, dict]) -> List[Tuple[str, str, dict]]:
    """What to do: (add, change or remove; event id; event)."""
    return ([("add", i, e) for i, e in want.items() if i not in have]
            + [("change", i, e) for i, e in want.items() if i in have and differs(have[i], e)]
            + [("remove", i, e) for i, e in have.items() if i not in want])


def writes() -> bool:
    """May singine write there, and did you let it begin, with a first sync?"""
    return bool(refresh_token() and state().get("digest"))


def deliver(space: topicspace.Space, dry: bool = False) -> List[Tuple[str, str, dict]]:
    """Make Google as singine is now, and only then say so in the journal of changes."""
    with space.locked():                                 # the dates and the journal of one moment
        topics, sent = space.all(), undo.owed()
    steps = push(wanted(topics), dry)
    if not dry:
        undo.paid(space, sent)
    return steps


def push(want: Dict[str, dict], dry: bool = False) -> List[Tuple[str, str, dict]]:
    g = google()
    steps = plan(g.ours(), want)
    if steps and not dry:
        keep(halfway=True)                               # if it stops now, Google is neither as it was nor as it should be
    for what, eid, event in [] if dry else steps:
        if what == "remove":
            g.call("DELETE", f"/{eid}", fine=(404, 410))
            continue
        full = {**event, "description": NOTE, "extendedProperties": {"private": {MARK: "topic"}}}
        if what == "add" and g.call("POST", "", {"id": eid, **full}, fine=(409,))[0] != 409:
            continue
        g.call("PATCH", f"/{eid}", full if what == "add" else event)    # 409: it was there before, and deleted
    if not dry:
        keep(halfway=None, digest=digest(want), written=message.stamp(), events=len(want))
    return steps


def sync(space: topicspace.Space, dry: bool = False) -> Tuple[Optional[Tuple[int, int]], List[Tuple[str, str, dict]]]:
    with alone():
        read = None if dry else pull()
        steps = deliver(space, dry) if refresh_token() else []
        if not dry:
            keep(error=None)
        return read, steps


def follow(space: topicspace.Space) -> str:
    """After a change by a command: write it to Google now, if singine may. What to say about it."""
    with alone():
        now = state()
        if not writes():
            return "Nothing is written to Google Calendar; for that: singine calendar sign-in, then sync"
        try:
            deliver(space)
        except (Refused, OSError) as exc:
            keep(error=str(exc))
            return (f"It is done in singine, and waits for Google Calendar: {str(exc).rstrip('.')}. While singine is up "
                    "it keeps trying by itself; to try now, run the same command again, or: singine calendar sync.")
        keep(error=None)
        return f"It is in Google Calendar too ({now['calendar']})."


def look(space: topicspace.Space, last_read: float) -> float:
    """One turn of the service: read when it is time, write when a topic's dates changed. When it last read."""
    with alone():
        now = state()
        if writes():                                     # the first time is yours: singine calendar sync
            with space.locked():
                want, owed = digest(wanted(space.all())), undo.owed()
            if owed or now.get("halfway") or want != now["digest"]:
                deliver(space)                           # before reading: reading may fail too
        if now.get("feed") and clock.monotonic() - last_read >= READ:
            pull()
            last_read = clock.monotonic()
        if now.get("error"):
            keep(error=None)
    return last_read


def watch(space: topicspace.Space) -> None:
    """Run inside singine's service. Trouble is shown on the Time page, and tried again later."""
    last_read, wait = -READ, LOOK
    while True:
        try:
            WAKE.clear()
            last_read = look(space, last_read)
            wait = LOOK
            WAKE.wait(LOOK)
        except Exception as exc:                         # whatever it is, the service goes on
            trouble = str(exc) if isinstance(exc, (Refused, OSError)) else type(exc).__name__
            print(f"Google Calendar: {trouble}", file=sys.stderr, flush=True)
            with contextlib.suppress(OSError, ValueError), alone():
                if state():                              # not when it was disconnected meanwhile
                    keep(error=trouble)
            WAKE.wait(wait)                              # a change here is a reason to try sooner
            wait = min(2 * wait, READ)                   # one minute, two, four… at most a quarter of an hour


def start(space: topicspace.Space) -> None:
    threading.Thread(target=watch, args=(space,), daemon=True).start()


def as_xml() -> Optional[ET.Element]:
    """How it stands, for the Time page; without the address and the sign-in."""
    now = state()
    if not now.get("calendar"):
        return None
    e = ET.Element("google", calendar=now["calendar"], writes="yes" if refresh_token() else "no")
    for name in ("read", "written"):
        if now.get(name):
            e.set(name, timespace.datetime.fromisoformat(now[name].replace("Z", "+00:00")).astimezone()
                  .strftime("%Y-%m-%d %H:%M"))
    if "events" in now:
        e.set("events", str(now["events"]))
    if now.get("error"):
        e.text = now["error"]
    return e


# ── commands ─────────────────────────────────────────────────────────────────

def connect(address: str) -> str:
    calendar, feed = which(address)
    with alone():
        old = state()
        if old.get("calendar") not in (None, calendar):
            raise Refused(f"singine is connected to {old['calendar']}. First: singine calendar disconnect")
        keep(calendar=calendar, feed=feed or old.get("feed"), error=None)
        try:
            read = pull()
        except (Refused, OSError):
            keep(feed=old.get("feed"), calendar=old.get("calendar"))
            raise
    return calendar + (f": {read[0]} events read" + (f", {read[1]} left out that singine cannot read" if read[1] else "")
                       if read else ": singine cannot read it without its secret address")


def disconnect(clear: bool) -> str:
    with alone():
        now = state()
        if not now:
            raise Refused("singine is not connected to Google Calendar.")
        if clear:
            push({})
        refresh = refresh_token()
        if refresh:
            fetch(REVOKE, urllib.parse.urlencode({"token": refresh}).encode())
            token_file().unlink()
        timespace.take_source(now["calendar"], [])
        store().unlink()
    return f"singine no longer reads or writes {now['calendar']}" + (
        "; the events it made there are removed" if clear else "; events it made there stay" if now.get("events") else "")


def cmd_google(args: argparse.Namespace) -> int:
    from .governance import SPACE
    what = args.calendar_command
    try:
        if what == "connect":
            print(connect(args.address or getpass.getpass("The calendar's secret address in iCal format: ")))
        elif what == "sign-in":
            sign_in()
            print("singine may now write to it. What it would write: singine calendar sync --dry-run")
        elif what == "disconnect":
            print(disconnect(args.clear))
        else:
            if not state():
                raise Refused("Which calendar? First: singine calendar connect ADDRESS")
            read, steps = sync(SPACE, args.dry_run)
            if read:
                print(f"Read {read[0]} events" + (f", {read[1]} left out that singine cannot read" if read[1] else ""))
            for step, _, e in steps:
                print(f"  {step:<7} {e['start'].get('date') or e['start'].get('dateTime', '')[:16].replace('T', ' ')}  {e.get('summary', '')}"
                      + (", every week" if e.get("recurrence") else ""))
            if not refresh_token():
                print("Nothing is written to Google yet. To allow that: singine calendar sign-in")
            elif not steps:
                print("Topics' dates are as they should be in Google")
            else:
                print(f"{len(steps)} changes " + ("would be made in Google" if args.dry_run else "made in Google"))
    except (Refused, OSError, ValueError, KeyError) as exc:
        print(f"singine: {exc}", file=sys.stderr)
        return 1
    return 0


def add_parsers(commands: argparse._SubParsersAction) -> None:
    c = commands.add_parser("connect", help="Connect a Google calendar, and read it")
    c.add_argument("address", nargs="?", default="", metavar="ADDRESS",
                   help="its secret address in iCal format, or its id; asked for if left out, so it stays out of your shell's history")
    c.set_defaults(func=cmd_google)
    c = commands.add_parser("sign-in", help="Let singine write topics' dates to the connected calendar",
                            description=f"Opens the browser. Sign in as the calendar's owner. The OAuth client is the desktop app "
                                        f"“singine-calendar” in the project named in {account_file()}; its JSON "
                                        f"belongs at {client_file()}. Permission asked for: {SCOPE}")
    c.set_defaults(func=cmd_google)
    c = commands.add_parser("sync", help="Read the connected calendar now, and write topics' dates to it")
    c.add_argument("--dry-run", action="store_true", help="only say what would be written")
    c.set_defaults(func=cmd_google)
    c = commands.add_parser("disconnect", help="Forget the connected calendar and the sign-in")
    c.add_argument("--clear", action="store_true", help="first remove the events singine made there")
    c.set_defaults(func=cmd_google)
