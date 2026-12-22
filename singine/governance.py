"""Governance engine: topics -> mandates -> actions -> results.

singine decides and executes; silkpage prepares the documents people read.

    singine up                      prepare the environment, start the service
    singine down                    stop the service
    singine signal entity 2         give every "entity" topic strength 2 (0 parks)
    singine topics                  topics as XML
    singine topic list              topics as text: live, parked, waiting
    singine mandate < request.xml   signed mandate, if the topic is live
    singine act     < mandate.xml   run the mandated action, print its result

    silkpage request TOPIC ACTION | singine mandate | singine act | silkpage render

The service offers the same steps over HTTPS on localhost, and the Decision
Hub's messages (message.py) as JSON. Both ends show a certificate (certs.py):

    any party            GET /topics, POST /watermarks, /inbox, /address
    singine, silkpage    GET /desk, /results/ID, /people, /time, POST /mandates, /actions, /people, /time
    singine              GET /inbox, /inbox/KEY, POST /outbox

There is deliberately no signal endpoint: a content server may ask for a
mandate but can never make a topic legitimate by itself.

The rules for what is live belong to the life engine (Racket, in Docker).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import shutil
import signal as signals
import ssl
import subprocess
import sys
import threading
import time
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable, Dict, List, Optional

from . import certs, dropbox_bridge, dropbox_feed, google_calendar, kafka_reader, message, people, timespace, topicspace
from .message import PARTY, Refused, openssl

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKSPACE = Path(os.environ.get("SINGINE_WORKSPACE", REPO_ROOT.parents[2]))
ENGINE_DIR = Path(os.environ.get("SINGINE_LIFE_ENGINE", WORKSPACE / "life-engine"))
DATA_DIR = Path(os.environ.get("SINGINE_LIFE_DATA", ENGINE_DIR / "data"))
IMAGE = "life-engine"
DEFAULT_PORT = 8451
MANDATE_MINUTES = 15
MAX_BODY = 64 * 1024
ID = re.compile(r"[0-9a-f]{16}")
SPACE = topicspace.Space(DATA_DIR)


def state(name: str) -> Path:
    return message.home("singine") / name


def now() -> datetime:
    return datetime.now(timezone.utc)


def stamp(t: datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def run(cmd: List[str], **kw) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


def record(event: str, /, **fields) -> None:
    message.record("singine", event, **fields)


def to_bytes(doc: ET.Element) -> bytes:
    ET.indent(doc)
    return ET.tostring(doc, encoding="utf-8", xml_declaration=True) + b"\n"


def parse(body: bytes, tag: str) -> ET.Element:
    if b"<!DOCTYPE" in body or b"<!ENTITY" in body:
        raise Refused("Document type declarations are not accepted.")
    try:
        doc = ET.fromstring(body)
    except ET.ParseError as exc:
        raise Refused(f"Not well-formed XML: {exc}")
    if doc.tag != tag:
        raise Refused(f"Expected a <{tag}> document, got <{doc.tag}>.")
    return doc


# ── topics: the life engine decides what is live ─────────────────────────────

def engine(*args: str, write: bool = False, stdin: Optional[str] = None) -> str:
    mount = f"{DATA_DIR}:/engine/data" + ("" if write else ":ro")
    r = run(["docker", "run", "--rm", "-i", "--network", "none", "-v", mount, IMAGE, *args], input=stdin)
    if r.returncode != 0:
        raise RuntimeError(f"life engine failed: {r.stderr.strip()[-400:]}")
    return r.stdout


def topics() -> ET.Element:
    """What the life engine says about each topic, with what its document adds."""
    SPACE.sync()
    # the CSV goes in on standard input: Docker's view of a file just written can lag behind
    doc = ET.fromstring(engine("xml", "/dev/stdin", "data/signals.rktd",
                              stdin=SPACE.csv.read_text(encoding="utf-8")))
    for t in doc:
        key = f"{t.text}|{t.get('added')}"
        t.set("id", hashlib.sha256(key.encode()).hexdigest()[:16])
        try:
            own = SPACE.load(t.get("id"))
        except KeyError:
            continue
        t.set("status", own.get("status", t.get("status")))
        for name in ("due",):
            if own.get(name):
                t.set(name, own.get(name))
        if topicspace.csv_status(own) == topicspace.SCHEDULED:
            t.set("scheduled", "yes")
        for tag, name in (("next", "nextaction"), ("reviewed", "reviewed")):   # next="yes" is the engine's pick
            if own.findtext(tag):
                t.set(name, own.findtext(tag))
        source = own.find("source")
        if source is not None:
            t.set("source", source.get("kind", ""))
            t.set("sourceref", source.get("ref", ""))
        entries = own.findall("log/entry")
        t.set("notes", str(sum(e.get("kind") == "note" for e in entries)))
        if entries:
            t.set("last", entries[-1].get("at", ""))
    doc.set("read", stamp(now()))
    offered = ET.SubElement(doc, "actions")
    for name, (label, _) in ACTIONS.items():
        ET.SubElement(offered, "action", name=name).text = label
    return doc


def topic_page(topic_id: str) -> ET.Element:
    """One topic: the engine's view (live, strength, next) and its whole document."""
    for t in topics().findall("topic"):
        if t.get("id") == topic_id:
            page = SPACE.load(topic_id)
            for name in ("live", "strength", "scheduled"):
                if t.get(name):
                    page.set(name, t.get(name))
            page.set("pick", t.get("next", "no"))           # the topic the engine says to work on now
            for w in page.findall("when"):
                w.text = timespace.label(w)
            return page
    raise KeyError(f"No topic has the id {topic_id}")


def source_feed(name: str) -> bytes:
    """GET /sources/NAME.atom: Dropbox's intake folder, or a feed another program left in
    the sources folder (state("sources"), private to you): Gmail, RabbitMQ, …"""
    if name == "dropbox.atom":
        return dropbox_feed.atom()
    if not re.fullmatch(r"[a-z0-9-]{1,40}\.atom", name):
        raise KeyError(name)
    try:
        return (state("sources") / name).read_bytes()
    except FileNotFoundError:
        raise KeyError(f"No source feed {name}; put it in {state('sources')}")


def changed_topic(rest: str, body: bytes) -> ET.Element:
    """POST /topics (a new one) or /topics/ID/note or /topics/ID/done; a JSON body."""
    ask = message.parse(body) if body.strip() else {}
    if not all(isinstance(v, (str, dict)) for v in ask.values()):
        raise Refused("Every field must be text.")
    if not rest:
        source = ask.get("source")
        if source is not None and not (isinstance(source, dict) and all(isinstance(v, str) for v in source.values())):
            raise Refused("A source is {kind, ref, href, label}.")
        topic = SPACE.add(ask.get("title", ""), ask.get("stream", ""), ask.get("mandate", ""),
                          ask.get("recurrence", ""), ask.get("next", ""), source)
        record("topic-added", id=topic.get("id"), title=topic.findtext("title"),
               source=(source or {}).get("ref", ""))
        return topic
    tid, _, what = rest.partition("/")
    if what == "note":
        topic = SPACE.note(tid, ask.get("note", ""), ask.get("next"))
    elif what == "done":
        topic = SPACE.done(tid, ask.get("note", ""))
    else:
        raise KeyError(rest)
    record(f"topic-{what}", id=tid, title=topic.findtext("title"), due=topic.get("due", ""))
    return topic


def live_topic(topic_id: str) -> ET.Element:
    for t in topics().findall("topic"):
        if t.get("id") == topic_id:
            if t.get("live") != "yes":
                raise Refused(f"\u201c{t.text}\u201d is not live: its mandate, {t.get('mandate')}, "
                              f"has strength {t.get('strength')} and its status is {t.get('status')}.")
            return t
    raise Refused(f"No topic has the id {topic_id or '(empty)'}.")


# ── actions: read-only, and only these ───────────────────────────────────────
# Each takes the topic and returns (ok, summary, columns, rows).

def repositories() -> List[Path]:
    found = {p.parent for pattern in ("*/.git", "*/main/*/.git") for p in WORKSPACE.glob(pattern)}
    return sorted(found)


def git(repo: Path, *args: str) -> str:
    r = run(["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-C", str(repo), *args], timeout=60)
    if r.returncode != 0:
        raise RuntimeError(f"git failed in {repo}: {r.stderr.strip()[-200:]}")
    return r.stdout.rstrip("\n")


def act_git_status(topic: ET.Element):
    rows, dirty = [], 0
    for repo in repositories():
        lines = git(repo, "status", "--porcelain=v2", "--branch").splitlines()
        info = {line.split()[1]: line.split()[2:] for line in lines if line.startswith("# ")}
        changed = sum(not line.startswith("#") for line in lines)
        dirty += bool(changed)
        ahead, behind = info.get("branch.ab", ["no upstream", "no upstream"])
        rows.append([str(repo.relative_to(WORKSPACE)), " ".join(info.get("branch.head", ["?"])),
                     str(changed), ahead.lstrip("+"), behind.lstrip("-")])
    return True, f"{len(rows)} repositories, {dirty} with uncommitted files.", \
        ["Repository", "Branch", "Uncommitted files", "Ahead", "Behind"], rows


def act_git_log(topic: ET.Element):
    rows = []
    for repo in repositories():
        for line in git(repo, "log", "-5", "--date=short", "--format=%cd%x09%h%x09%s").splitlines():
            date, commit, subject = line.split("\t", 2)
            rows.append([date, str(repo.relative_to(WORKSPACE)), commit, subject])
    rows.sort(key=lambda r: r[0], reverse=True)
    return True, f"The last five commits of each repository, {len(rows)} in all.", \
        ["Date", "Repository", "Commit", "Subject"], rows


def act_collibra_search(topic: ET.Element):
    from . import collibra_rest
    columns = ["Asset", "Type", "Domain", "Status"]
    if not collibra_rest.check_env()["ok"]:
        return False, "Collibra is not connected. Set COLLIBRA_BASE_URL and COLLIBRA_TOKEN, " \
                      "then run singine down and singine up.", columns, []
    found = collibra_rest.search_assets(query=topic.text, limit=25)["data"]

    def name(asset: dict, key: str) -> str:
        return (asset.get(key) or {}).get("name") or ""

    rows = [[a.get("name") or "", name(a, "type"), name(a, "domain"), name(a, "status")] for a in found]
    return True, f"{len(rows)} Collibra assets match this topic\u2019s title.", columns, rows


ACTIONS: Dict[str, tuple] = {
    "git-status": ("Check repositories", act_git_status),
    "git-log": ("Read recent commits", act_git_log),
    "collibra-search": ("Search Collibra", act_collibra_search),
}


# ── mandates: signed, short-lived, used once ─────────────────────────────────

def issue(request: bytes) -> bytes:
    """<request topic=… action=…/> in, signed <mandate> out."""
    req = parse(request, "request")
    action = req.get("action", "")
    if action not in ACTIONS:
        raise Refused(f"There is no action called {action or '(empty)'}.")
    try:
        topic = live_topic(req.get("topic", ""))
    except Refused as no:
        record("refused", topic=req.get("topic"), action=action, reason=str(no))
        raise
    mandate_id, t = secrets.token_hex(8), now()
    doc = ET.Element("mandate", id=mandate_id, action=action, issued=stamp(t),
                     expires=stamp(t + timedelta(minutes=MANDATE_MINUTES)))
    doc.append(topic)
    body = to_bytes(doc)
    state("mandates").mkdir(parents=True, exist_ok=True)
    path = state("mandates") / f"{mandate_id}.xml"
    path.write_bytes(body)
    try:
        openssl("dgst", "-sha256", "-sign", str(message.tls() / "mandate.key"),
                "-out", str(path.with_suffix(".sig")), str(path))
    except RuntimeError:
        path.unlink()
        raise RuntimeError("could not sign the mandate; run: singine up")
    record("mandate", id=mandate_id, topic=topic.text, action=action)
    return body


def check(body: bytes) -> ET.Element:
    """The mandate, if singine signed exactly these bytes and it is still in force."""
    doc = parse(body, "mandate")
    mandate_id = doc.get("id", "")
    sig = state("mandates") / f"{mandate_id}.sig"
    if not ID.fullmatch(mandate_id) or not sig.exists():
        raise Refused("Singine did not issue this mandate.")
    try:
        openssl("dgst", "-sha256", "-verify", str(message.tls() / "mandate.pub"), "-signature", str(sig), body=body)
    except RuntimeError:
        raise Refused("The signature does not match: this mandate was changed after it was issued.")
    if doc.get("expires", "") <= stamp(now()):
        raise Refused("This mandate has expired.")
    live_topic(doc.find("topic").get("id"))     # the topic may have been parked since
    return doc


def act(body: bytes) -> bytes:
    """Signed <mandate> in, <result> out."""
    try:
        mandate = check(body)
        mandate_id = mandate.get("id")
        state("results").mkdir(parents=True, exist_ok=True)
        try:                                    # claiming the file is what makes it single-use
            (state("results") / f"{mandate_id}.claim").touch(exist_ok=False)
        except FileExistsError:
            raise Refused("This mandate has already been used.")
    except Refused as no:
        record("refused", reason=str(no))
        raise
    action = mandate.get("action")
    label, do = ACTIONS[action]
    topic = mandate.find("topic")
    try:
        ok, summary, columns, rows = do(topic)
    except Exception as exc:                    # a failed action is a result too
        ok, summary, columns, rows = False, f"{type(exc).__name__}: {exc}", [], []
    doc = ET.Element("result", mandate=mandate_id, action=action, label=label,
                     ok="yes" if ok else "no", finished=stamp(now()))
    doc.append(topic)
    ET.SubElement(doc, "summary").text = summary
    table = ET.SubElement(doc, "table")
    head = ET.SubElement(table, "head")
    for c in columns:
        ET.SubElement(head, "cell").text = c
    for row in rows:
        tr = ET.SubElement(table, "row")
        for c in row:
            ET.SubElement(tr, "cell").text = c
    out = to_bytes(doc)
    part = state("results") / f"{mandate_id}.part"
    part.write_bytes(out)
    part.rename(state("results") / f"{mandate_id}.xml")
    record("result", id=mandate_id, topic=topic.text, action=action, ok=ok, summary=summary)
    return out


def result(mandate_id: str) -> bytes:
    path = state("results") / f"{mandate_id}.xml"
    if not ID.fullmatch(mandate_id) or not path.exists():
        raise Refused("There is no result for this mandate.")
    return path.read_bytes()


def results(limit: int = 20) -> ET.Element:
    doc = ET.Element("results")
    files = sorted(state("results").glob("*.xml"), key=lambda p: p.stat().st_mtime, reverse=True)
    for path in files[:limit]:
        r = ET.parse(path).getroot()
        r.remove(r.find("table"))
        doc.append(r)
    return doc


def desk() -> bytes:
    doc = ET.Element("desk")
    doc.append(topics())
    doc.append(results())
    return to_bytes(doc)


# ── watermarks: singine vouches for a message ────────────────────────────────

def watermark(event: dict, digest: str) -> str:
    """The signed statement of why this message may exist. Needs a live topic."""
    message.check_attributes(event)
    if not isinstance(digest, str) or not re.fullmatch(r"sha-256:[A-Za-z0-9_-]{43}", digest):
        raise Refused("The payload digest is missing or not valid.")
    try:
        topic = live_topic(event["subject"])
        asset = collibra_asset(event["collibraasset"]) if "collibraasset" in event else None
    except Refused as no:
        record("refused", topic=event["subject"], action="message", reason=str(no))
        raise
    claims = {"id": event["id"], "source": event["source"], "subject": event["subject"], "digest": digest,
              "issued": stamp(now()), "authority": "collibra" if asset else "singine",
              "topic": {"title": topic.text, **{k: topic.get(k) for k in ("stream", "mandate", "strength")}}}
    if asset:
        claims["asset"] = asset
    record("watermark", id=event["id"], source=event["source"], topic=topic.text, authority=claims["authority"])
    return message.sign("singine", message.WATERMARK, claims)


def collibra_asset(asset_id: str) -> dict:
    """What Collibra says about the asset now; singine signs it, as Collibra does not."""
    from . import collibra_rest
    if not re.fullmatch(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", asset_id):
        raise Refused("That is not a Collibra asset id.")
    if not collibra_rest.check_env()["ok"]:
        raise Refused("Collibra is not connected, so it cannot vouch for an asset.")
    try:
        found = collibra_rest._get(f"/assets/{asset_id}")
    except (RuntimeError, OSError) as exc:
        raise Refused(f"Collibra did not confirm the asset: {exc}")
    return {"id": asset_id, "name": found.get("name", ""),
            **{k: (found.get(k) or {}).get("name", "") for k in ("type", "domain", "status")}}


def asked_watermark(party: str, body: bytes) -> dict:
    ask = message.parse(body)
    event = ask.get("event")
    if not isinstance(event, dict) or event.get("source") != PARTY + party:
        raise Refused("A party can only ask for a watermark on its own messages.")
    return {"watermark": watermark(event, ask.get("digest"))}


def asked_send(body: bytes) -> dict:
    """POST /outbox: {to, topic, type?, contenttype?, data or data_base64, correlation?, asset?}."""
    ask = message.parse(body)
    if not all(isinstance(v, str) for v in ask.values()):
        raise Refused("Every field must be text.")
    made = message.pack("singine", ask.get("to", ""), ask.get("type", message.REQUESTED), ask.get("topic", ""),
                        message.payload(ask), ask.get("contenttype", "text/plain"), watermark,
                        ask.get("correlation"), ask.get("asset"))
    return message.send(made)


# ── service ──────────────────────────────────────────────────────────────────

class Handler(BaseHTTPRequestHandler):
    server_version = "singine"

    def _send(self, code: int, body: bytes, kind: str = "application/xml") -> None:
        self.send_response(code)
        self.send_header("Content-Type", kind if kind == "application/octet-stream" else f"{kind}; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _party(self) -> str:
        """Who is calling, from the certificate the handshake has already checked."""
        cert = self.connection.getpeercert()
        names = [v[len(PARTY):] for k, v in cert.get("subjectAltName", ()) if k == "URI" and v.startswith(PARTY)]
        if len(names) != 1 or cert["serialNumber"].upper() in message.registry()["revoked"]:
            return ""
        return names[0]

    def _route(self, routes: dict, code: int) -> None:
        """routes: path -> (parties or None for any, media type, work(party, path, body))."""
        url = urllib.parse.urlsplit(self.path)
        self.query = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
        as_json = url.path.startswith(("/inbox", "/outbox", "/watermarks", "/address", "/kafka/forward"))
        kind = "application/json" if as_json else "application/xml"

        def say(status: int, tag: str, text: str) -> None:
            doc = ET.Element(tag)
            doc.text = text
            self._send(status, json.dumps({"error": text}).encode() if as_json else to_bytes(doc), kind)

        body = b""
        if self.command == "POST":
            length = self.headers.get("Content-Length", "")
            most = message.MAX_MESSAGE if as_json else people.MAX_PICTURE if url.path.endswith("/picture") else MAX_BODY
            if not length.isdigit() or int(length) > most:
                self.close_connection = True
                return say(413, "error", "The document is missing or too large.")
            body = self.rfile.read(int(length))
        path, _, last = url.path.rpartition("/")
        allowed, work = routes.get(url.path) or routes.get(path + "/*") or (None, None)
        for prefix in [] if work else [r[:-3] for r in routes if r.endswith("/**")]:
            if url.path.startswith(prefix + "/"):           # /kafka/** : last is all that follows
                (allowed, work), last = routes[prefix + "/**"], url.path[len(prefix) + 1:]
        party = self._party()
        if not party:
            return say(403, "refusal", "This certificate does not name a party, or has been revoked.")
        if not work:
            return say(404, "error", "Not found")
        if allowed and party not in allowed:
            return say(403, "refusal", f"{party} may not use {self.path}.")
        try:
            out = work(party, last, body)
        except message.Undelivered as exc:
            return say(202, "error", f"Not delivered yet: {exc}. It waits in the outbox.")
        except Refused as no:
            return say(403, "refusal", str(no))
        except (kafka_reader.KafkaDown, dropbox_bridge.ConnectorUnavailable) as exc:
            return say(503, "unavailable", str(exc))
        except KeyError as exc:
            return say(404, "error", f"Not found: {exc.args[0] if exc.args else self.path}")
        except Exception as exc:
            print(f"{type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
            return say(500, "error", str(exc))
        if isinstance(out, tuple):                          # raw bytes and their media type
            out, kind = out
        elif isinstance(out, ET.Element):
            out = to_bytes(out)
        self._send(code, out if isinstance(out, bytes) else json.dumps(out, ensure_ascii=False).encode(), kind)

    def do_GET(self) -> None:
        hub, own = ("singine", "silkpage"), ("singine",)
        self._route({
            "/health": (hub, lambda who, last, body: to_bytes(ET.Element("health", pid=str(os.getpid())))),
            "/topics": (None, lambda who, last, body: to_bytes(topics())),
            "/desk": (hub, lambda who, last, body: desk()),
            "/results/*": (hub, lambda who, last, body: result(last)),
            "/inbox": (own, lambda who, last, body: message.listing("singine")),
            "/inbox/*": (own, lambda who, last, body: message.load("singine", last)[0]),
            "/topics/**": (hub, lambda who, last, body: topic_page(last)),
            "/sources/*": (hub, lambda who, last, body: (source_feed(last), "application/atom+xml")),
            "/kafka": (hub, lambda who, last, body: kafka_reader.answer("", self.query)),
            "/kafka/**": (hub, lambda who, last, body: kafka_reader.answer(last, self.query)),
            "/people": (hub, lambda who, last, body: people.answer("", self.query)),
            "/people/*": (hub, lambda who, last, body: people.answer(last, self.query)),
            "/people/**": (hub, lambda who, last, body: people.picture_answer(last)),
            "/time": (hub, lambda who, last, body: timespace.answer(SPACE, "")),
            "/time/**": (hub, lambda who, last, body: timespace.answer(SPACE, urllib.parse.unquote(last))),
        }, 200)

    def do_POST(self) -> None:
        hub, own = ("singine", "silkpage"), ("singine",)
        self._route({
            "/mandates": (hub, lambda who, last, body: issue(body)),
            "/actions": (hub, lambda who, last, body: act(body)),
            "/watermarks": (None, lambda who, last, body: asked_watermark(who, body)),
            "/inbox": (None, lambda who, last, body: message.receive("singine", body)),
            "/outbox": (own, lambda who, last, body: asked_send(body)),
            "/address": (None, lambda who, last, body: announced(who, body)),
            "/kafka/forward": (hub, lambda who, last, body: kafka_reader.asked_forward(body)),
            "/people": (hub, lambda who, last, body: people.asked_decision(body)),
            "/people/**": (hub, lambda who, last, body: people.asked_picture(last, body)),
            "/time": (hub, lambda who, last, body: timespace.asked(SPACE, body)),
            "/topics": (hub, lambda who, last, body: changed_topic("", body)),
            "/topics/**": (hub, lambda who, last, body: changed_topic(last, body)),
        }, 201)


def announced(party: str, body: bytes) -> dict:
    """A party is up and says where its inbox is: send it what was waiting."""
    certs.announce(party, message.parse(body).get("url"))
    threading.Thread(target=message.retry, args=("singine", party), daemon=True).start()
    return {"ok": True}


class Server(ThreadingHTTPServer):
    """Handshakes happen in each request's thread, so one slow client cannot block the rest."""
    daemon_threads = True

    def __init__(self, port: int):
        super().__init__(("127.0.0.1", port), Handler)
        self.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.tls.load_cert_chain(message.tls() / "singine/cert.pem", message.tls() / "singine/key.pem")
        self.tls.load_verify_locations(message.tls() / "root.crt")
        self.tls.verify_mode = ssl.CERT_REQUIRED

    def finish_request(self, request, client_address):
        request.settimeout(30)
        with self.tls.wrap_socket(request, server_side=True) as secure:
            super().finish_request(secure, client_address)

    def handle_error(self, request, client_address):
        print(f"connection failed: {sys.exc_info()[1]}", file=sys.stderr, flush=True)


def serve(port: int) -> None:
    server = Server(port)
    signals.signal(signals.SIGTERM, lambda *_: threading.Thread(target=server.shutdown).start())
    google_calendar.start(SPACE)
    server.serve_forever()


def health(port: int) -> Optional[int]:
    """The pid of the running service, or None."""
    try:
        status, body = message.call("singine", f"https://localhost:{port}/health")
        return int(ET.fromstring(body).get("pid")) if status == 200 else None
    except (OSError, ValueError, TypeError, ET.ParseError):
        return None


def session() -> dict:
    try:
        return json.loads(state("session.json").read_text())
    except (OSError, ValueError):
        return {}


def running() -> Optional[int]:
    """The pid in session.json if it is still our service, even one started by an older version."""
    pid = session().get("pid")
    if not isinstance(pid, int):
        return None
    return pid if "singine.governance" in run(["ps", "-p", str(pid), "-o", "command="]).stdout else None


def stop(pid: int) -> bool:
    os.kill(pid, signals.SIGTERM)
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.1)
    return False


# ── commands ─────────────────────────────────────────────────────────────────

def say(what: str, text: str) -> None:
    print(f"  {what:<13} {text}", flush=True)


def fail(text: str) -> int:
    print(f"singine: {text}", file=sys.stderr)
    return 1


def ensure_docker() -> Optional[str]:
    """None when Docker answers, else what to tell the user."""
    if not shutil.which("docker"):
        return "docker is not on PATH (is /opt/local/bin on PATH?)"
    if run(["docker", "info"]).returncode == 0:
        return None
    if not shutil.which("colima"):
        return "Docker is not running"
    say("docker", "starting colima\u2026")
    r = run(["colima", "start"])
    return None if r.returncode == 0 else f"colima start failed: {r.stderr.strip()[-400:]}"


def cmd_up(args: argparse.Namespace) -> int:
    print("singine up", flush=True)
    problem = ensure_docker()
    if problem:
        return fail(problem)
    say("docker", "running")
    if not (ENGINE_DIR / "Dockerfile").exists():
        return fail(f"no life engine in {ENGINE_DIR} (set SINGINE_LIFE_ENGINE)")
    r = run(["docker", "build", "-q", "-t", IMAGE, str(ENGINE_DIR)])
    if r.returncode != 0:
        return fail(f"the life engine did not build:\n{r.stderr.strip()[-1500:]}")
    say("life engine", str(ENGINE_DIR))

    pid, port = running(), session().get("port", args.port)
    if pid and (health(port) != pid or not certs.fresh(message.tls() / "singine/cert.pem")):
        say("service", "restarting an older one")
        if not stop(pid):
            return fail(f"process {pid} did not stop")
        pid = None
    if not pid:
        port = args.port
    try:
        changed = certs.ensure()
        certs.announce("singine", f"https://localhost:{port}/inbox")
    except (Refused, RuntimeError, OSError) as exc:
        return fail(f"certificates: {exc}")
    say("certificates", f"{message.tls()}" + (f" ({changed})" if changed else ""))

    if not pid:
        env = {**os.environ, "PYTHONPATH": str(REPO_ROOT)}
        with open(state("service.log"), "a") as log:
            child = subprocess.Popen([sys.executable, "-m", "singine.governance", str(port)], env=env,
                                     cwd=message.home("singine"), stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                     start_new_session=True)
        for _ in range(50):
            pid = health(port)
            if pid or child.poll() is not None:
                break
            time.sleep(0.2)
        if pid != child.pid:
            if child.poll() is None:
                child.terminate()
            return fail(f"the service did not start on port {port}; see {state('service.log')}")
    state("session.json").write_text(json.dumps({
        "url": f"https://localhost:{port}", "port": port, "pid": pid, "tls": str(message.tls()),
        "message": message.__file__}, indent=2) + "\n")
    say("service", f"https://localhost:{port} (pid {pid})")

    try:
        found = topics().findall("topic")
    except (RuntimeError, ET.ParseError) as exc:
        return fail(str(exc))
    live = [t for t in found if t.get("live") == "yes"]
    say("topics", f"{len(live)} live, {len(found) - len(live)} not live")
    sent, waiting = message.retry("singine")
    unread = sum(m["state"] == "new" for m in message.listing("singine"))
    say("inbox", f"{unread} unread" + (f", {waiting} waiting to be sent" if waiting else ""))
    say("git", f"{len(repositories())} repositories")
    from .collibra_rest import check_env
    say("collibra", "configured" if check_env()["ok"] else "not configured (COLLIBRA_BASE_URL, COLLIBRA_TOKEN)")
    if not live:
        names = sorted({t.get("mandate").lower() for t in found if t.get("mandate")})
        print("\n  Nothing has a live mandate yet. Give one strength, for example:\n"
              f"    singine signal {names[0] if names else 'self'} 2")
    return 0


def cmd_down(args: argparse.Namespace) -> int:
    pid = running()
    if not pid:
        print("singine: the service is not running")
        return 0
    if not stop(pid):
        return fail(f"process {pid} did not stop")
    print("singine: service stopped (Docker is left running)")
    return 0


def cmd_signal(args: argparse.Namespace) -> int:
    if not re.fullmatch(r"\d{1,6}(\.\d{1,3})?", args.strength):
        return fail("strength must be a number, 0 or more")
    name = args.mandate.lower()                 # the engine matches lower-case names
    try:
        print(engine("signal", name, args.strength, write=True).strip())
    except RuntimeError as exc:
        return fail(str(exc))
    record("signal", mandate=name, strength=args.strength)
    return 0


def _filter(work: Callable[[], bytes]) -> int:
    try:
        out = work()
    except (Refused, RuntimeError) as exc:
        return fail(str(exc))
    sys.stdout.buffer.write(out)
    return 0


def cmd_topics(args: argparse.Namespace) -> int:
    return _filter(lambda: to_bytes(topics()))


def cmd_mandate(args: argparse.Namespace) -> int:
    return _filter(lambda: issue(sys.stdin.buffer.read()))


def cmd_act(args: argparse.Namespace) -> int:
    return _filter(lambda: act(sys.stdin.buffer.read()))


def add_governance_parsers(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("up", help="Prepare Docker, certificates and the life engine, and start governance")
    p.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"HTTPS port on localhost (default: {DEFAULT_PORT})")
    p.set_defaults(func=cmd_up)
    p = sub.add_parser("down", help="Stop the governance service")
    p.set_defaults(func=cmd_down)
    p = sub.add_parser("signal", help="Give a mandate strength; 0 parks its topics")
    p.add_argument("mandate", help="Mandate name, e.g. entity")
    p.add_argument("strength", help="0 or more")
    p.set_defaults(func=cmd_signal)
    p = sub.add_parser("topics", help="Print the topics and their mandates as XML")
    p.set_defaults(func=cmd_topics)
    p = sub.add_parser("mandate", help="Read a <request> on stdin, print a signed mandate if its topic is live")
    p.set_defaults(func=cmd_mandate)
    p = sub.add_parser("act", help="Read a signed mandate on stdin, run its action, print the result")
    p.set_defaults(func=cmd_act)
    message.add_message_parser(sub, "singine", watermark)
    certs.add_cert_parser(sub)
    kafka_reader.add_kafka_parser(sub)
    add_topic_parser(sub)
    timespace.add_calendar_parser(sub)


def add_topic_parser(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("topic", help="List topics, add one, note progress, or mark it done (or done for now, if it recurs)")
    commands = p.add_subparsers(dest="topic_command", required=True)
    c = commands.add_parser("add", help="A new topic, parked until its mandate has strength")
    c.add_argument("title")
    c.add_argument("--stream", default="Inbox")
    c.add_argument("--mandate", required=True, help="e.g. self, entity, audience")
    c.add_argument("--recurrence", default="", help="daily, weekly, monthly, every 3 days…")
    c.add_argument("--next", default="", help="the next action")
    c = commands.add_parser("note", help="Record progress on a topic")
    c.add_argument("id")
    c.add_argument("text")
    c.add_argument("--next", help="replace the next action")
    c = commands.add_parser("done", help="Done; a recurring topic is done for now and comes back when due")
    c.add_argument("id")
    c.add_argument("text", nargs="?", default="")
    c = commands.add_parser("list", help="The topics with their ids: what needs attention, what is parked or waiting")
    c.add_argument("--all", action="store_true", help="also the topics that are done")
    c.add_argument("--mandate", help="only the topics of this mandate")
    c = commands.add_parser("show", help="A topic's document, with what the engine says about it")
    c.add_argument("id")
    p.set_defaults(func=cmd_topic)


def topic_list(doc: ET.Element, everything: bool = False, mandate: Optional[str] = None) -> str:
    """The topics as text, in the groups of the Decision Hub; the engine's pick comes first, marked *."""
    groups: Dict[str, List[ET.Element]] = {"Needs attention": [], "Parked": [], "Back later": [], "Done": []}
    for t in doc.findall("topic"):
        if mandate and t.get("mandate", "").lower() != mandate.lower():
            continue
        group = ("Back later" if t.get("scheduled") == "yes" else "Needs attention" if t.get("live") == "yes"
                 else "Parked" if t.get("status") in topicspace.OPEN else "Done")
        groups[group].append(t)
    groups["Needs attention"].sort(key=lambda t: t.get("next") != "yes")
    groups["Back later"].sort(key=lambda t: t.get("due", ""))
    done = len(groups["Done"])
    if not everything:
        groups["Done"] = []
    lines: List[str] = []
    for name, found in groups.items():
        if not found:
            continue
        lines += [""] * bool(lines) + [f"{name} ({len(found)})"]
        for t in found:
            about = [f"{t.get('mandate')} {t.get('strength')}", t.get("stream", ""), t.get("recurrence", ""),
                     f"back on {t.get('due')}" if name == "Back later" else ""]
            lines.append(f"{'*' if t.get('next') == 'yes' else ' '} {t.get('id')}  {t.text}")
            lines.append(" " * 20 + " | ".join(a for a in about if a))
            if t.get("nextaction") and name != "Done":
                lines.append(" " * 20 + f"Next: {t.get('nextaction')}")
    if not lines:
        lines = ["No open topics" + (f" under {mandate}" if mandate else "") + "."]
    if done and not everything:
        lines += ["", f"{done} done; show with --all"]
    return "\n".join(lines)


def cmd_topic(args: argparse.Namespace) -> int:
    try:
        if args.topic_command == "list":
            print(topic_list(topics(), args.all, args.mandate))
            return 0
        if args.topic_command == "show":
            sys.stdout.buffer.write(to_bytes(topic_page(args.id)))
            return 0
        if args.topic_command == "add":
            body = {"title": args.title, "stream": args.stream, "mandate": args.mandate,
                    "recurrence": args.recurrence, "next": args.next}
            topic = changed_topic("", json.dumps(body).encode())
        elif args.topic_command == "note":
            body = {"note": args.text, **({"next": args.next} if args.next is not None else {})}
            topic = changed_topic(f"{args.id}/note", json.dumps(body).encode())
        else:
            topic = changed_topic(f"{args.id}/done", json.dumps({"note": args.text}).encode())
    except (Refused, KeyError, RuntimeError) as exc:
        print(f"singine: {exc.args[0] if exc.args else exc}", file=sys.stderr)
        return 1
    state = topic.get("status")
    if topic.get("due"):
        state += f", back on {topic.get('due')}"
    print(f"singine: {topic.get('id')}  {topic.findtext('title')}  ({state})")
    return 0


if __name__ == "__main__":
    serve(int(sys.argv[1]))
