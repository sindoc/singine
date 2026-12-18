"""singine kafka: read Apache Kafka topics, and bring a record to a decision.

Singine reads; SilkPage shows what singine read (the Kafka page of the Decision
Hub) and may ask singine to forward one record. Forwarding turns the record into
a signed hub message, io.lutino.decision.requested, so it needs a live topic like
any other message: content from Kafka enters decision making only under a mandate.
The message carries the record's coordinates in the attribute kafkarecord
(TOPIC/PARTITION/OFFSET), and its value, byte for byte, as the payload.

Reading uses no consumer group and commits nothing, so it never moves anyone's
offsets. The broker is $SINGINE_KAFKA (default localhost:9093, the external
listener of docker/docker-compose.messaging.yml). Needs kafka-python.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from . import message

BOOTSTRAP = os.environ.get("SINGINE_KAFKA", "localhost:9093")
COMPOSE = Path(__file__).resolve().parent.parent / "docker" / "docker-compose.messaging.yml"
PAGE, MOST = 20, 100
SHOWN = 64 * 1024                       # bytes of a value shown as text
NAME = re.compile(r"[A-Za-z0-9._-]{1,249}")
CONTROL = re.compile("[^\t\n\r\u0020-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")


class KafkaDown(Exception):
    """No broker answers, or the client library is missing."""


def _kafka():
    try:
        import kafka
    except ImportError:
        raise KafkaDown("singine reads Kafka with kafka-python, which is not installed: "
                        "python3 -m pip install --user kafka-python")
    return kafka


def consumer():
    kafka = _kafka()
    try:
        return kafka.KafkaConsumer(bootstrap_servers=BOOTSTRAP, group_id=None, enable_auto_commit=False,
                                   client_id="singine-reader", request_timeout_ms=15000,
                                   bootstrap_timeout_ms=5000, max_partition_fetch_bytes=4 * 1024 * 1024)
    except kafka.errors.KafkaError:
        raise KafkaDown(f"No Kafka broker answers at {BOOTSTRAP}. Start one with: singine kafka up")


def talking(work):
    """Run work(); what goes wrong between singine and the broker is KafkaDown."""
    try:
        return work()
    except _kafka().errors.KafkaError as exc:
        raise KafkaDown(f"Kafka at {BOOTSTRAP} did not answer as expected: {exc}")


def topic_name(name: str) -> str:
    if not NAME.fullmatch(name or "") or name in (".", ".."):
        raise message.Refused("That is not a Kafka topic name.")
    return name


# ── reading ──────────────────────────────────────────────────────────────────

def topics() -> list:
    """Every topic but Kafka's own, with each partition's first and next offset."""
    return talking(_topics)


def _topics() -> list:
    kafka = _kafka()
    c = consumer()
    try:
        found = []
        for name in sorted(t for t in c.topics() if not t.startswith("__")):
            parts = [kafka.TopicPartition(name, p) for p in sorted(c.partitions_for_topic(name) or ())]
            first, end = c.beginning_offsets(parts), c.end_offsets(parts)
            found.append({"name": name, "partitions": [
                {"partition": tp.partition, "begin": first[tp], "end": end[tp]} for tp in parts]})
        return found
    finally:
        c.close()


def read(topic: str, partition: int = 0, offset: Optional[int] = None, limit: int = PAGE) -> dict:
    """Up to `limit` records of one partition from `offset` (default: the latest ones)."""
    return talking(lambda: _read(topic, partition, offset, limit))


def _read(topic: str, partition: int, offset: Optional[int], limit: int) -> dict:
    kafka = _kafka()
    topic, limit = topic_name(topic), max(1, min(int(limit), MOST))
    c = consumer()
    try:
        partitions = sorted(c.partitions_for_topic(topic) or ())
        if not partitions:
            raise KeyError(f"There is no topic {topic} at {BOOTSTRAP}")
        if partition not in partitions:
            raise KeyError(f"{topic} has no partition {partition}")
        tp = kafka.TopicPartition(topic, partition)
        begin, end = c.beginning_offsets([tp])[tp], c.end_offsets([tp])[tp]
        start = max(begin, end - limit) if offset is None else min(max(int(offset), begin), end)
        records = []
        if start < end:
            c.assign([tp])
            c.seek(tp, start)
            deadline = time.monotonic() + 10
            while len(records) < limit and time.monotonic() < deadline:
                for batch in c.poll(timeout_ms=1000, max_records=limit - len(records)).values():
                    records.extend(r for r in batch if r.offset < end)
                if c.position(tp) >= end:
                    break
        return {"topic": topic, "partition": partition, "partitions": len(partitions), "begin": begin, "end": end,
                "offset": start, "records": [describe(r) for r in records[:limit]]}
    finally:
        c.close()


def record(topic: str, partition: int, offset: int) -> dict:
    found = read(topic, partition, offset, 1)
    if not found["records"] or found["records"][0]["offset"] != offset:
        raise KeyError(f"{topic}/{partition}/{offset} is not there (any more)")
    return {**found["records"][0], "topic": topic, "partition": partition}


def describe(r) -> dict:
    headers = [(name, value or b"") for name, value in (r.headers or [])]
    value = r.value if r.value is not None else b""
    return {"offset": r.offset, "time": stamp(r.timestamp),
            "timestamptype": "log append" if r.timestamp_type == 1 else "create",
            "key": readable(r.key) if r.key is not None else None, "headers": [(n, readable(v)) for n, v in headers],
            "size": len(value), "tombstone": r.value is None, "type": media_type(value, dict(headers)), "value": value}


def stamp(milliseconds: int) -> str:
    if milliseconds is None or milliseconds < 0:
        return ""
    return datetime.fromtimestamp(milliseconds / 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def readable(value: bytes) -> str:
    try:
        return CONTROL.sub("\ufffd", value.decode("utf-8"))
    except UnicodeDecodeError:
        return "0x" + value.hex()


def media_type(value: bytes, headers: dict) -> str:
    """The record's content-type header, or a guess from the bytes."""
    declared = (headers.get("content-type") or headers.get("contentType") or headers.get("ce_datacontenttype") or b"")
    declared = declared.decode("ascii", "replace").strip()
    if message.REQUIRED["datacontenttype"].fullmatch(declared):
        return declared
    try:
        text = value.decode("utf-8")
    except UnicodeDecodeError:
        return "application/octet-stream"
    stripped = text.lstrip()
    if stripped.startswith(("{", "[")):
        try:
            json.loads(text)
            return "application/json"
        except ValueError:
            pass
    return "application/xml" if stripped.startswith("<") else "text/plain"


def shown(value: bytes, kind: str) -> Optional[str]:
    """The value as text to read, JSON indented; None when it is not text."""
    try:
        text = value[:SHOWN].decode("utf-8")
    except UnicodeDecodeError:
        if len(value) <= SHOWN:
            return None
        text = value[:SHOWN].decode("utf-8", "ignore")     # cut inside a character
    if kind.split(";")[0].endswith("json") and len(value) <= SHOWN:
        try:
            text = json.dumps(json.loads(text), indent=2, ensure_ascii=False)
        except ValueError:
            pass
    return CONTROL.sub("\ufffd", text)


# ── as XML, for the service and SilkPage ─────────────────────────────────────

def topics_xml() -> ET.Element:
    doc = ET.Element("kafka", bootstrap=BOOTSTRAP)
    for t in topics():
        ET.SubElement(doc, "topic", name=t["name"], partitions=str(len(t["partitions"])),
                      records=str(sum(p["end"] - p["begin"] for p in t["partitions"])))
    return doc


def record_xml(r: dict, tag: str = "record", full: bool = False) -> ET.Element:
    e = ET.Element(tag, offset=str(r["offset"]), time=r["time"], timestamptype=r["timestamptype"],
                   size=str(r["size"]), type=r["type"])
    if r["key"] is not None:
        e.set("key", r["key"])
    if r["tombstone"]:
        e.set("tombstone", "yes")
    for name, value in r["headers"]:
        ET.SubElement(e, "header", name=readable(name.encode() if isinstance(name, str) else name)).text = value
    text = shown(r["value"], r["type"])
    if text is not None:
        v = ET.SubElement(e, "value")
        v.text = text if full else re.sub(r"\s+", " ", text[:300]).strip()
        if len(r["value"]) > (SHOWN if full else 300):
            v.set("cut", "yes")
    return e


def read_xml(topic: str, query: dict) -> ET.Element:
    number = lambda name, default: int(query[name]) if re.fullmatch(r"\d{1,18}", query.get(name, "")) else default
    found = read(topic, number("partition", 0), number("offset", None), number("limit", PAGE))
    doc = ET.Element("records", **{k: str(found[k]) for k in ("topic", "partition", "partitions", "begin", "end",
                                                             "offset")}, limit=str(number("limit", PAGE)))
    doc.extend(record_xml(r) for r in found["records"])
    return doc


def answer(rest: str, query: dict):
    """GET /kafka[/TOPIC[/PARTITION/OFFSET[/value]]] on the service."""
    if not rest:
        return topics_xml()
    parts = rest.split("/")
    if len(parts) == 1:
        return read_xml(parts[0], query)
    if len(parts) in (3, 4) and parts[1].isdigit() and parts[2].isdigit() and parts[3:] in ([], ["value"]):
        r = record(topic_name(parts[0]), int(parts[1]), int(parts[2]))
        if parts[3:]:
            return r["value"], "application/octet-stream"
        e = record_xml(r, full=True)
        e.set("topic", parts[0])
        e.set("partition", parts[1])
        return e
    raise KeyError(rest)


# ── writing, and bringing a record to a decision ─────────────────────────────

def send(topic: str, value: bytes, key: Optional[str] = None, kind: Optional[str] = None) -> tuple:
    kafka = _kafka()
    try:
        producer = kafka.KafkaProducer(bootstrap_servers=BOOTSTRAP, client_id="singine", acks="all",
                                       bootstrap_timeout_ms=5000, max_block_ms=10000)
    except kafka.errors.KafkaError:
        raise KafkaDown(f"No Kafka broker answers at {BOOTSTRAP}. Start one with: singine kafka up")
    try:
        headers = [("content-type", kind.encode())] if kind else []
        done = talking(lambda: producer.send(topic_name(topic), value, key=key.encode() if key else None,
                                             headers=headers).get(30))
        return done.partition, done.offset
    finally:
        producer.close()


def forward(topic: str, partition: int, offset: int, about: str, to: str = "silkpage") -> dict:
    """Send one record to a party's inbox as a decision request about the live topic `about`."""
    from .governance import watermark
    r = record(topic_name(topic), partition, offset)
    sent = message.pack("singine", to, message.REQUESTED, about, r["value"], r["type"], watermark,
                        extensions={"kafkarecord": f"{topic}/{partition}/{offset}"})
    message.record("singine", "kafka-forward", record=f"{topic}/{partition}/{offset}", to=to, id=sent["id"])
    return message.send(sent)


def asked_forward(body: bytes) -> dict:
    """POST /kafka/forward: {topic, partition, offset, about, to?}."""
    ask = message.parse(body)
    if not all(isinstance(ask.get(k), str) for k in ("topic", "about")) or \
            not all(isinstance(ask.get(k), int) and ask[k] >= 0 for k in ("partition", "offset")):
        raise message.Refused("Give topic, partition, offset and about (the id of a live topic).")
    return forward(ask["topic"], ask["partition"], ask["offset"], ask["about"], ask.get("to", "silkpage"))


# ── command line ─────────────────────────────────────────────────────────────

def compose(*args: str) -> int:
    return subprocess.run(["docker", "compose", "-f", str(COMPOSE), *args]).returncode


def cmd(args: argparse.Namespace) -> int:
    try:
        if args.kafka_command == "up":
            if compose("up", "-d", "--wait", "kafka"):
                return 1
            print(f"singine: Kafka answers at {BOOTSTRAP}; read it with: singine kafka topics")
        elif args.kafka_command == "down":
            return compose("stop", "kafka")                     # keeps the records
        elif args.kafka_command == "topics":
            found = topics()
            if args.json:
                print(json.dumps(found, indent=1))
            for t in [] if args.json else found:
                spans = ", ".join(f"{p['partition']}:{p['begin']}-{p['end']}" for p in t["partitions"])
                print(f"{t['name']:40}  {sum(p['end'] - p['begin'] for p in t['partitions']):8} records  ({spans})")
            if not found and not args.json:
                print(f"singine: no topics at {BOOTSTRAP} yet")
        elif args.kafka_command == "read":
            found = read(args.topic, args.partition, 0 if args.from_beginning else args.offset, args.limit)
            for r in found["records"]:
                if args.json:
                    print(json.dumps({**{k: v for k, v in r.items() if k != "value"},
                                      "value": shown(r["value"], r["type"]),
                                      "value_base64": base64.b64encode(r["value"]).decode()}, ensure_ascii=False))
                else:
                    text = shown(r["value"], r["type"])
                    preview = re.sub(r"\s+", " ", text)[:100] if text is not None else f"({r['size']} bytes, {r['type']})"
                    print(f"{r['offset']:>8}  {r['time']}  {(r['key'] or '-')[:20]:20}  {preview}")
            if not args.json:
                print(f"singine: {len(found['records'])} of offsets {found['begin']}-{found['end']} "
                      f"in {found['topic']}/{found['partition']}", file=sys.stderr)
        elif args.kafka_command == "send":
            data = args.file.read_bytes() if args.file else sys.stdin.buffer.read()
            partition, offset = send(args.topic, data, args.key,
                                     args.type or (message.media_type_of(args.file) if args.file else None))
            print(f"singine: wrote {args.topic}/{partition}/{offset}")
        elif args.kafka_command == "forward":
            sent = forward(args.topic, args.partition, args.offset, args.about, args.to)
            print(f"singine: sent {args.topic}/{args.partition}/{args.offset} to {args.to} ({sent['id']})")
    except KafkaDown as exc:
        print(f"singine: {exc}", file=sys.stderr)
        return 69
    except KeyError as exc:
        print(f"singine: {exc.args[0] if exc.args else 'not found'}", file=sys.stderr)
        return 1
    except message.Undelivered as exc:
        print(f"singine: not delivered yet: {exc}. It waits in the outbox; to try again: singine message retry",
              file=sys.stderr)
        return 75
    except (message.Refused, RuntimeError) as exc:
        print(f"singine: {exc}", file=sys.stderr)
        return 1
    return 0


def add_kafka_parser(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("kafka", help="Read Kafka topics; forward a record to SilkPage for a decision")
    commands = p.add_subparsers(dest="kafka_command", required=True)
    commands.add_parser("up", help="Start the Kafka broker of docker/docker-compose.messaging.yml")
    commands.add_parser("down", help="Stop that broker; its records stay")
    c = commands.add_parser("topics", help="The topics, with their partitions and offsets")
    c.add_argument("--json", action="store_true")
    c = commands.add_parser("read", help="Records of one partition; the latest unless told otherwise")
    c.add_argument("topic")
    c.add_argument("-p", "--partition", type=int, default=0)
    where = c.add_mutually_exclusive_group()
    where.add_argument("--offset", type=int, help="first offset to read")
    where.add_argument("--from-beginning", action="store_true")
    c.add_argument("-n", "--limit", type=int, default=PAGE, help=f"at most {MOST}")
    c.add_argument("--json", action="store_true", help="one JSON object per record, value included")
    c = commands.add_parser("send", help="Write one record (a file, or standard input)")
    c.add_argument("topic")
    c.add_argument("file", nargs="?", type=Path)
    c.add_argument("--key")
    c.add_argument("--type", help="media type, sent as the content-type header")
    c = commands.add_parser("forward", help="Send one record to an inbox as a decision request")
    c.add_argument("topic")
    c.add_argument("partition", type=int)
    c.add_argument("offset", type=int)
    c.add_argument("--topic", dest="about", required=True, metavar="TOPIC-ID",
                   help="the live topic the decision belongs to (singine topics)")
    c.add_argument("--to", default="silkpage")
    p.set_defaults(func=cmd)
