"""The message every party of the Decision Hub exchanges, and the inbox that keeps it.

A message is a CloudEvents 1.0 event in JSON. Like a Mule message it has
attributes and one payload with a media type; XML travels as text, anything
else that is not text as base64. Two extension attributes carry signatures,
both compact JWS (ES256, certificate in x5c):

    watermark   singine's statement of the authority behind the message: the
                live topic, its mandate and strength, and the Collibra asset if
                there is one. Bound to this message's id, sender and payload.
    proof       the sender's signature over every other attribute (so the
                watermark too) and the payload's SHA-256 digest.

Certificates come from the Decision Hub root (see certs.py); a party is named
https://singine.local/party/NAME (a name, not an address). This file needs only
the standard library and openssl, and is shared: silkpage loads it from the path
in singine's session.json.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import mimetypes
import os
import re
import ssl
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

HOMES = {
    "singine": Path(os.environ.get("SINGINE_GOVERNANCE", Path.home() / ".singine" / "governance")),
    "silkpage": Path(os.environ.get("SILKPAGE_STATE", Path.home() / ".silkpage")),
}
PARTY = "https://singine.local/party/"
MEDIA_TYPE = "application/cloudevents+json"
MAX_MESSAGE = 10 * 1024 * 1024
REQUESTED = "io.lutino.decision.requested"
MADE = "io.lutino.decision.made"
DECISIONS = ("approve", "reject", "defer")
PROOF, WATERMARK = "hub-message+jwt", "hub-watermark+jwt"

# only this machine: the root vouches for nothing else
ADDRESS = re.compile(r"(https://localhost|https?://127\.0\.0\.1):\d{1,5}/[A-Za-z0-9/_-]*")
KEY = re.compile(r"[0-9a-f]{16}")
REQUIRED = {
    "specversion": re.compile(r"1\.0"),
    "id": re.compile(r"[A-Za-z0-9._:-]{1,64}"),
    "source": re.compile(re.escape(PARTY) + r"[a-z][a-z0-9-]{0,30}"),
    "recipient": re.compile(re.escape(PARTY) + r"[a-z][a-z0-9-]{0,30}"),
    "type": re.compile(r"[a-z0-9]+(\.[a-z0-9-]+){1,9}"),
    "time": re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ"),
    "subject": re.compile(r"[0-9a-f]{16}"),
    "datacontenttype": re.compile(r"[\w.+-]+/[\w.+-]+(; ?[\w-]+=[\w.-]+)*", re.A),
}


class Refused(Exception):
    """The request is understood, and governance says no."""


class Unreachable(RuntimeError):
    """singine, which must give the watermark, is not answering."""


class Undelivered(Exception):
    """The recipient did not answer; the message is in the outbox."""


def home(party: str) -> Path:
    return HOMES[party]


def tls() -> Path:
    return HOMES["singine"] / "tls"


def stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def record(party: str, event: str, /, **fields) -> None:
    home(party).mkdir(parents=True, exist_ok=True)
    with open(home(party) / "ledger.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps({"at": stamp(), "event": event, **fields}, ensure_ascii=False) + "\n")


def registry() -> dict:
    try:
        return json.loads((tls() / "parties.json").read_text())
    except FileNotFoundError:
        return {"parties": {}, "revoked": []}


# ── signatures: compact JWS, ES256 ───────────────────────────────────────────

def b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def unb64u(text: str) -> bytes:
    if not re.fullmatch(r"[A-Za-z0-9_-]*", text):
        raise ValueError("not base64url")
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def openssl(*args: str, body: Optional[bytes] = None) -> bytes:
    r = subprocess.run(["openssl", *args], input=body, capture_output=True)
    if r.returncode != 0:
        raise RuntimeError(f"openssl {args[0]}: {r.stderr.decode(errors='replace').strip()[-300:]}")
    return r.stdout


def raw_signature(der: bytes) -> bytes:
    """openssl's DER pair of integers as the 64 bytes JWS wants."""
    r_end = 4 + der[3]
    r, s = der[4:r_end], der[r_end + 2:r_end + 2 + der[r_end + 1]]
    return b"".join(int.from_bytes(n, "big").to_bytes(32, "big") for n in (r, s))


def der_signature(raw: bytes) -> bytes:
    def integer(n: bytes) -> bytes:
        n = n.lstrip(b"\0") or b"\0"
        if n[0] & 0x80:
            n = b"\0" + n
        return bytes([2, len(n)]) + n
    body = integer(raw[:32]) + integer(raw[32:])
    return bytes([0x30, len(body)]) + body


def sign(party: str, kind: str, claims: dict) -> str:
    folder = tls() / party
    der = ssl.PEM_cert_to_DER_cert((folder / "cert.pem").read_text())
    header = {"alg": "ES256", "typ": kind, "x5c": [base64.b64encode(der).decode()]}
    signed = ".".join(b64u(json.dumps(part, ensure_ascii=False, separators=(",", ":")).encode())
                      for part in (header, claims))
    der_sig = openssl("dgst", "-sha256", "-sign", str(folder / "key.pem"), body=signed.encode())
    return f"{signed}.{b64u(raw_signature(der_sig))}"


def unsign(kind: str, token: str) -> Tuple[str, dict]:
    """(party, claims) of a JWS signed by a party the Decision Hub root vouches for."""
    try:
        head, body, signature = token.split(".")
        header, claims, raw = json.loads(unb64u(head)), json.loads(unb64u(body)), unb64u(signature)
        leaf = ssl.DER_cert_to_PEM_cert(base64.b64decode(header["x5c"][0], validate=True))
        good = header["alg"] == "ES256" and header["typ"] == kind and "crit" not in header \
            and len(raw) == 64 and isinstance(claims, dict)
    except (ValueError, KeyError, TypeError, IndexError, AttributeError):
        good = False
    if not good:
        raise Refused(f"The {kind} signature is malformed.")
    with tempfile.TemporaryDirectory() as tmp:
        cert, key, sig = (Path(tmp) / n for n in ("cert", "key", "sig"))
        cert.write_text(leaf)
        sig.write_bytes(der_signature(raw))
        try:
            openssl("verify", "-x509_strict", "-CAfile", str(tls() / "root.crt"), str(cert))
            facts = openssl("x509", "-in", str(cert), "-noout", "-serial", "-ext", "subjectAltName", "-pubkey").decode()
        except RuntimeError:
            raise Refused("The signer's certificate was not issued by the Decision Hub root, or has expired.")
        names = re.findall(r"URI:" + re.escape(PARTY) + r"([a-z][a-z0-9-]*)", facts)
        serial = re.search(r"serial=([0-9A-F]+)", facts).group(1)
        if len(names) != 1:
            raise Refused("The signer's certificate does not name a party.")
        if serial in registry()["revoked"]:
            raise Refused(f"The certificate of {names[0]} has been revoked.")
        key.write_text(facts[facts.index("-----BEGIN PUBLIC KEY"):])
        try:
            openssl("dgst", "-sha256", "-verify", str(key), "-signature", str(sig), body=f"{head}.{body}".encode())
        except RuntimeError:
            raise Refused(f"The {kind} signature does not match: something was changed after signing.")
    return names[0], claims


# ── the envelope ─────────────────────────────────────────────────────────────

def digest(data: bytes) -> str:
    return "sha-256:" + b64u(hashlib.sha256(data).digest())


def is_text(media_type: str) -> bool:
    kind = media_type.split(";")[0].strip().lower()
    return kind.startswith("text/") or kind == "application/xml" or kind.endswith("+xml")


def payload(message: dict) -> bytes:
    if ("data" in message) == ("data_base64" in message):
        raise Refused("A message needs exactly one of data and data_base64.")
    try:
        if "data" in message:
            return message["data"].encode("utf-8")
        return base64.b64decode(message["data_base64"], validate=True)
    except (ValueError, AttributeError, TypeError):
        raise Refused("The payload is not text, or not valid base64.")


def attributes(message: dict) -> dict:
    """Everything but the payload and the sender's signature: what proof covers."""
    return {k: v for k, v in message.items() if k not in ("data", "data_base64", "proof")}


def check_attributes(event: dict) -> None:
    for name, shape in REQUIRED.items():
        if not isinstance(event.get(name), str) or not shape.fullmatch(event[name]):
            raise Refused(f"The attribute {name} is missing or not valid.")
    for name, value in event.items():
        if not re.fullmatch(r"[a-z0-9]{1,20}", name) or not isinstance(value, str):
            raise Refused(f"The attribute {name} is not a CloudEvents text attribute.")


Stamper = Callable[[dict, str], str]


def pack(party: str, to: str, kind: str, topic: str, data: bytes, media_type: str,
         watermark: Stamper, correlation: Optional[str] = None, asset: Optional[str] = None,
         extensions: Optional[Dict[str, str]] = None) -> dict:
    """A signed message. `watermark` asks singine to vouch for it, and may refuse.

    `extensions` are further CloudEvents attributes, such as kafkarecord."""
    event = {"specversion": "1.0", "id": str(uuid.uuid4()), "source": PARTY + party, "recipient": PARTY + to,
             "type": kind, "time": stamp(), "subject": topic, "datacontenttype": media_type}
    if correlation:
        event["correlationid"] = correlation
    if asset:
        event["collibraasset"] = asset
    for name, value in (extensions or {}).items():
        event.setdefault(name, value)
    check_attributes(event)
    event["watermark"] = watermark(event, digest(data))
    event["proof"] = sign(party, PROOF, {"event": attributes(event), "digest": digest(data)})
    try:
        text = data.decode("utf-8") if is_text(media_type) else None
    except UnicodeDecodeError:
        text = None
    if text is None:
        event["data_base64"] = base64.b64encode(data).decode()
    else:
        event["data"] = text
    return event


def parse(body: bytes) -> dict:
    def once(pairs):
        if len({k for k, _ in pairs}) != len(pairs):
            raise ValueError("repeated key")
        return dict(pairs)
    try:
        message = json.loads(body.decode("utf-8"), object_pairs_hook=once)
    except (ValueError, RecursionError):
        raise Refused("The message is not valid JSON.")
    if not isinstance(message, dict):
        raise Refused("The message is not a JSON object.")
    return message


def verify(message: dict) -> dict:
    """The watermark's claims, if sender, authority and payload all hold; else Refused."""
    event, data = attributes(message), payload(message)
    check_attributes(event)
    for name in ("watermark", "proof"):
        if not isinstance(message.get(name), str):
            raise Refused(f"The message has no {name}.")
    sender, proof = unsign(PROOF, message["proof"])
    if event["source"] != PARTY + sender:
        raise Refused(f"The message says it is from {event['source']}, but {sender} signed it.")
    if proof.get("event") != event or proof.get("digest") != digest(data):
        raise Refused("The message was changed after it was signed.")
    authority, mark = unsign(WATERMARK, message["watermark"])
    if authority != "singine":
        raise Refused("The watermark was not issued by singine.")
    expected = {"id": event["id"], "source": event["source"], "subject": event["subject"], "digest": digest(data)}
    if any(mark.get(k) != v for k, v in expected.items()):
        raise Refused("The watermark belongs to another message.")
    return mark


# ── inbox and outbox ─────────────────────────────────────────────────────────

def key_of(message: dict) -> str:
    return hashlib.sha256(f"{message['source']}|{message['id']}".encode()).hexdigest()[:16]


def box(party: str, name: str) -> Path:
    path = home(party) / name
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def save(folder: Path, key: str, message: dict) -> bool:
    """False when the message is there already."""
    with tempfile.NamedTemporaryFile("w", dir=folder, prefix=".", delete=False, encoding="utf-8") as f:
        json.dump(message, f, ensure_ascii=False, indent=1)
    try:
        os.link(f.name, folder / f"{key}.json")
        return True
    except FileExistsError:
        return False
    finally:
        os.unlink(f.name)


def receive(party: str, body: bytes) -> dict:
    """Verify a message and keep it. Receiving one twice is harmless."""
    try:
        message = parse(body)
        mark = verify(message)
        if message["recipient"] != PARTY + party:
            raise Refused(f"This message is for {message['recipient']}, not {party}.")
    except Refused as no:
        record(party, "message-refused", reason=str(no))
        raise
    key = key_of(message)
    new = not (box(party, "inbox/read") / f"{key}.json").exists() and save(box(party, "inbox/new"), key, message)
    if new:
        record(party, "message-received", key=key, source=message["source"], type=message["type"],
               topic=mark["topic"]["title"])
        if message["type"] == MADE:
            record(party, "decision", key=key, source=message["source"], correlationid=message.get("correlationid"),
                   decision=payload(message).decode("utf-8", "replace")[:200])
    return {"key": key, "id": message["id"], "duplicate": not new}


def load(party: str, key: str) -> Tuple[dict, str]:
    if KEY.fullmatch(key):
        for state in ("new", "read"):
            path = box(party, f"inbox/{state}") / f"{key}.json"
            if path.exists():
                return json.loads(path.read_text(encoding="utf-8")), state
    raise Refused(f"There is no message {key or '(empty)'} in the inbox of {party}.")


def mark_read(party: str, key: str) -> None:
    path = box(party, "inbox/new") / f"{key}.json"
    if KEY.fullmatch(key) and path.exists():
        path.rename(box(party, "inbox/read") / path.name)


def claims(token: str) -> dict:
    """The contents of a JWS already verified on arrival."""
    return json.loads(unb64u(token.split(".")[1]))


def summary(party: str, message: dict, state: str) -> Dict[str, Any]:
    return {"key": key_of(message), "state": state, "from": message["source"][len(PARTY):],
            "topic": claims(message["watermark"])["topic"]["title"],
            **{k: message[k] for k in ("id", "type", "time", "subject", "datacontenttype", "correlationid", "kafkarecord")
               if k in message}}


def listing(party: str) -> List[Dict[str, Any]]:
    found = [summary(party, json.loads(p.read_text(encoding="utf-8")), state)
             for state in ("new", "read") for p in box(party, f"inbox/{state}").glob("[0-9a-f]*.json")]
    return sorted(found, key=lambda m: (m["state"] != "new", [-ord(c) for c in m["time"]]))


# ── transport: JSON over HTTP ────────────────────────────────────────────────

def call(party: str, url: str, body: Optional[bytes] = None, media_type: str = MEDIA_TYPE) -> Tuple[int, bytes]:
    """(status, body). Shows this party's certificate, and accepts only the hub root's."""
    context = ssl.create_default_context(cafile=str(tls() / "root.crt"))
    context.load_cert_chain(str(tls() / party / "cert.pem"), str(tls() / party / "key.pem"))
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=context))
    request = urllib.request.Request(url, data=body, headers={"Content-Type": media_type})
    try:
        with opener.open(request, timeout=180) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def reason(body: bytes) -> str:
    try:
        return json.loads(body)["error"]
    except (ValueError, KeyError, TypeError):
        return body.decode("utf-8", "replace")[:300]


def deliver(message: dict) -> dict:
    sender, to = (message[k][len(PARTY):] for k in ("source", "recipient"))
    url = registry()["parties"].get(to, {}).get("url")
    if not url:
        raise Undelivered(f"{to} has not announced an address")
    try:
        status, body = call(sender, url, json.dumps(message, ensure_ascii=False).encode())
    except OSError as exc:
        raise Undelivered(f"{to} is not answering at {url} ({exc})")
    if status >= 500:
        raise Undelivered(f"{to} answered {status}")
    if status >= 300:
        raise Refused(f"{to} refused the message: {reason(body)}")
    try:
        return json.loads(body)
    except ValueError:
        return {}


def send(message: dict) -> dict:
    party = message["source"][len(PARTY):]
    facts = {"id": message["id"], "to": message["recipient"], "type": message["type"]}
    try:
        answer = deliver(message)
    except Undelivered as exc:
        save(box(party, "outbox"), key_of(message), message)
        record(party, "message-waiting", **facts, reason=str(exc))
        raise
    record(party, "message-sent", **facts)
    return {"id": message["id"], "key": key_of(message), "duplicate": answer.get("duplicate", False)}


def retry(party: str, to: Optional[str] = None) -> Tuple[int, int]:
    """Send what waits in the outbox; (sent, still waiting)."""
    sent = waiting = 0
    for path in sorted(box(party, "outbox").glob("[0-9a-f]*.json"), key=lambda p: p.stat().st_mtime):
        message = json.loads(path.read_text(encoding="utf-8"))
        if to and message["recipient"] != PARTY + to:
            continue
        facts = {"id": message["id"], "to": message["recipient"], "type": message["type"]}
        try:
            deliver(message)
            record(party, "message-sent", **facts)
        except Undelivered:
            waiting += 1
            continue
        except Refused as no:           # it will never be accepted: keep it out of the way, but keep it
            record(party, "message-rejected", **facts, reason=str(no))
            path.rename(box(party, "outbox/rejected") / path.name)
            continue
        path.unlink(missing_ok=True)
        sent += 1
    return sent, waiting


def remote_watermark(party: str, singine_url: str) -> Stamper:
    """For every party but singine: ask singine's service."""
    def ask(event: dict, payload_digest: str) -> str:
        body = json.dumps({"event": event, "digest": payload_digest}).encode()
        try:
            status, answer = call(party, singine_url + "/watermarks", body, "application/json")
        except OSError as exc:
            raise Unreachable(f"singine is not answering ({exc}); run: singine up")
        if status != 201:
            raise Refused(reason(answer))
        return json.loads(answer)["watermark"]
    return ask


# ── command line, the same for singine and silkpage ──────────────────────────

def media_type_of(path: Optional[Path]) -> str:
    guess = mimetypes.guess_type(path.name)[0] if path else None
    return {"text/xml": "application/xml", None: "text/plain" if not path else "application/octet-stream"}.get(guess, guess)


def add_message_parser(sub, party: str, watermark: Stamper) -> None:
    def safely(work):
        def run(args) -> int:
            try:
                return work(args) or 0
            except Undelivered as exc:
                print(f"{party}: not delivered yet: {exc}. It waits in the outbox; "
                      f"to try again: {party} message retry", file=sys.stderr)
                return 75                # EX_TEMPFAIL
            except (Refused, RuntimeError, OSError) as exc:
                print(f"{party}: {exc}", file=sys.stderr)
                return 1
        return run

    def cmd_send(args):
        path = None if args.file in (None, "-") else Path(args.file)
        data = path.read_bytes() if path else sys.stdin.buffer.read()
        message = pack(party, args.to, args.type, args.topic, data, args.content_type or media_type_of(path),
                       watermark, args.correlation, args.asset)
        if args.pack:
            print(json.dumps(message, ensure_ascii=False, indent=1))
        else:
            print(f"{party}: sent {send(message)['id']} to {args.to}")

    def cmd_receive(args):
        got = receive(party, sys.stdin.buffer.read())
        print(f"{party}: {'already had' if got['duplicate'] else 'received'} {got['key']}")

    def cmd_verify(args):
        print(json.dumps(verify(parse(sys.stdin.buffer.read())), ensure_ascii=False, indent=1))

    def cmd_list(args):
        found = listing(party)
        if args.json:
            print(json.dumps(found, ensure_ascii=False, indent=1))
        for m in [] if args.json else found:
            print(f"{m['key']}  {m['state']:<4}  {m['time']}  {m['from']:<10} {m['type']:<30} {m['topic']}")

    def cmd_read(args):
        message, _ = load(party, args.key)
        if args.data:
            sys.stdout.buffer.write(payload(message))
        else:
            print(json.dumps(message, ensure_ascii=False, indent=1))
        if message["type"] != REQUESTED:                # a request stays open until it is decided
            mark_read(party, args.key)

    def cmd_retry(args):
        sent, waiting = retry(party)
        print(f"{party}: {sent} sent, {waiting} still waiting")

    top = sub.add_parser("message", help=f"Send signed messages and read the inbox of {party}")
    cmds = top.add_subparsers(dest="message_command", required=True)
    p = cmds.add_parser("send", help="Send a file, or standard input, to another party")
    p.add_argument("--to", required=True, help="Party, e.g. singine, silkpage, mule")
    p.add_argument("--topic", required=True, help="Live topic that justifies it (id, from: singine topics)")
    p.add_argument("--type", default=REQUESTED, help=f"Default: {REQUESTED}")
    p.add_argument("--content-type", help="Media type of the payload (default: from the file name)")
    p.add_argument("--correlation", help="Id of the message this one answers")
    p.add_argument("--asset", help="Collibra asset id to put in the watermark")
    p.add_argument("--pack", action="store_true", help="Print the signed message instead of sending it")
    p.add_argument("file", nargs="?")
    p.set_defaults(func=safely(cmd_send))
    p = cmds.add_parser("receive", help="Put the message on standard input in the inbox, if it verifies")
    p.set_defaults(func=safely(cmd_receive))
    p = cmds.add_parser("verify", help="Check the message on standard input and print its watermark")
    p.set_defaults(func=safely(cmd_verify))
    p = cmds.add_parser("list", help="List the inbox, unread first")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=safely(cmd_list))
    p = cmds.add_parser("read", help="Print a message and mark it read (decision requests stay unread until decided)")
    p.add_argument("key")
    p.add_argument("--data", action="store_true", help="Print only the payload, byte for byte")
    p.set_defaults(func=safely(cmd_read))
    p = cmds.add_parser("retry", help="Send what waits in the outbox")
    p.set_defaults(func=safely(cmd_retry))
