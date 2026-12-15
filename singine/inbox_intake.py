"""singine.inbox_intake - review the email exports sitting in Dropbox /00-RAW.

Handles .eml, .emlx (Apple Mail) and .mbox (Gmail Takeout, Thunderbird, Apple
Mail export).  .msg and .pst are listed but need converting to .eml/.mbox first.

    singine dropbox sync                        # catalog /00-RAW
    singine inbox index                         # download + parse -> messages.tsv
    singine inbox senders | head -40            # who fills the archive?
    singine inbox decide delete --by domain newsletters.example.com
    singine inbox decide delete --by list  <list-id>
    singine inbox decide keep   --by sender friend@example.org
    singine inbox dupes                         # same Message-ID in several exports
    singine inbox plan       > plan.tsv         # effective decision per message
    singine inbox export-mbox ~/Mail/clean.mbox # kept + undecided, duplicates dropped

Precedence when several decisions match a message: msg > list > sender > domain.
The last decision recorded for a key wins.  Duplicates (same Message-ID) keep
only their first copy.  Nothing is ever changed in Dropbox.

Files live in $SINGINE_INBOX_HOME (default ~/.singine/inbox):
    messages.tsv   one row per message      (rewritten by index)
    decisions.tsv  decided_utc by key decision   (appended by decide)
    cache/         downloaded exports, named by Dropbox content_hash
"""

from __future__ import annotations

import argparse
import email
import email.policy
import hashlib
import mailbox
import os
import sys
from datetime import timezone
from email.utils import getaddresses, parsedate_to_datetime
from pathlib import Path
from typing import Dict, Iterator, List, Tuple

from .dropbox_bridge import ConnectorUnavailable, dropbox_errors, open_catalog, open_client
from .photo_triage import append_tsv, latest, note, now_utc, read_tsv, write_tsv

HOME = Path(os.environ.get("SINGINE_INBOX_HOME", Path.home() / ".singine" / "inbox"))
PARSEABLE = (".eml", ".emlx", ".mbox")

MESSAGE_COLS = ["msg", "message_id", "date_utc", "from_addr", "from_name", "domain", "to",
                "subject", "list_id", "unsubscribe", "bytes", "attachments", "origin",
                "source_file", "source_index"]
DECISION_COLS = ["decided_utc", "by", "key", "decision"]
PLAN_COLS = ["msg", "decision", "reason", "date_utc", "from_addr", "subject", "bytes",
             "source_file", "source_index"]
SENDER_COLS = ["from_addr", "messages", "bytes", "first_utc", "last_utc", "list_id", "unsubscribe", "decision"]
DECISIONS = ("keep", "delete")
KEY_TYPES = ("msg", "list", "sender", "domain")


def home_file(name: str) -> Path:
    return HOME / name


# ── parsing ─────────────────────────────────────────────────────────────────

def emlx_payload(data: bytes) -> bytes:
    """Apple Mail .emlx: '<byte count>\\n' + RFC 822 message + trailing plist."""
    first, _, rest = data.partition(b"\n")
    try:
        return rest[: int(first.strip())]
    except ValueError:
        return data


def _header(msg, name: str) -> str:
    try:
        value = msg.get(name)
        return "" if value is None else " ".join(str(value).split())
    except Exception:  # malformed header: fall back to the raw bytes
        raw = msg.get_all(name, failobj=[""])
        return " ".join(str(raw[0]).split()) if raw else ""


def message_row(raw: bytes, source_file: str, index: int, origin: str) -> Dict[str, object]:
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    from_name, from_addr = (getaddresses([_header(msg, "From")]) or [("", "")])[0]
    from_addr = from_addr.lower()
    try:
        date = parsedate_to_datetime(_header(msg, "Date")).astimezone(timezone.utc)
        date_utc = date.strftime("%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError, IndexError):
        date_utc = ""
    message_id = _header(msg, "Message-ID").strip("<>")
    try:
        attachments = sum(1 for _ in msg.iter_attachments()) if msg.is_multipart() else 0
    except Exception:
        attachments = 0
    unsub = _header(msg, "List-Unsubscribe")
    ident = message_id or hashlib.sha256(raw).hexdigest()
    return {
        "msg": "m-" + hashlib.sha1(ident.encode("utf-8", "replace")).hexdigest()[:16],
        "message_id": message_id,
        "date_utc": date_utc,
        "from_addr": from_addr,
        "from_name": from_name,
        "domain": from_addr.rpartition("@")[2],
        "to": ", ".join(a for _, a in getaddresses([_header(msg, "To")]) if a)[:300],
        "subject": _header(msg, "Subject")[:300],
        "list_id": _header(msg, "List-Id").strip("<>"),
        "unsubscribe": unsub.split(",")[0].strip().strip("<>")[:300],
        "bytes": len(raw),
        "attachments": attachments,
        "origin": origin,
        "source_file": source_file,
        "source_index": index,
    }


def iter_messages(path: Path, ext: str) -> Iterator[Tuple[int, bytes]]:
    """(index, raw bytes) for each message in a cached export."""
    if ext == ".mbox":
        box = mailbox.mbox(str(path), create=False)
        try:
            for i, key in enumerate(box.iterkeys()):
                yield i, box.get_bytes(key)
        finally:
            box.close()
    else:
        data = path.read_bytes()
        yield 0, emlx_payload(data) if ext == ".emlx" else data


def cached_copy(client, entry: Dict[str, object], ext: str, errors) -> Path | None:
    """Download an export once; cache key is the Dropbox content_hash."""
    key = entry.get("content_hash") or hashlib.sha1(str(entry["rel_path"]).encode()).hexdigest()
    path = home_file("cache") / f"{key}{ext}"
    if not path.exists():
        try:
            client.download(str(entry["rel_path"]), path)
        except errors as exc:
            note(f"inbox: cannot download {entry['rel_path']}: {exc}")
            return None
    return path


# ── index ───────────────────────────────────────────────────────────────────

def cmd_index(args: argparse.Namespace) -> int:
    try:
        cat = open_catalog()
        client = open_client()
    except ConnectorUnavailable as exc:
        note(f"inbox index: {exc}")
        return 2
    errors = dropbox_errors()
    files = [dict(r) for r in cat.files(kind="email", origin=args.origin, under=args.under)]
    parseable = [f for f in files if Path(str(f["name"])).suffix.lower() in PARSEABLE]
    skipped = [f["rel_path"] for f in files if f not in parseable]
    note(f"inbox index: {len(parseable)} exports to read"
         + (f"; {len(skipped)} .msg/.pst skipped (convert to .eml/.mbox first)" if skipped else ""))

    rows: List[Dict[str, object]] = []
    for n, f in enumerate(parseable, 1):
        ext = Path(str(f["name"])).suffix.lower()
        path = cached_copy(client, f, ext, errors)
        if path is None:
            continue
        for i, raw in iter_messages(path, ext):
            rows.append(message_row(raw, str(f["rel_path"]), i, str(f["origin"])))
        if n % 200 == 0 or ext == ".mbox":
            note(f"inbox index: {n}/{len(parseable)} files, {len(rows)} messages")

    rows.sort(key=lambda r: (str(r["date_utc"]), str(r["source_file"]), int(r["source_index"])))
    out = args.output or str(home_file("messages.tsv"))
    if out == "-":
        write_tsv(rows, MESSAGE_COLS, sys.stdout)
    else:
        Path(out).parent.mkdir(parents=True, exist_ok=True)
        with open(out, "w", encoding="utf-8") as fh:
            write_tsv(rows, MESSAGE_COLS, fh)
    note(f"inbox index: {len(rows)} messages -> {out}")
    return 0


# ── decisions ───────────────────────────────────────────────────────────────

def load_rules() -> Dict[Tuple[str, str], str]:
    rows = read_tsv(home_file("decisions.tsv"))
    keyed = latest(({**r, "_k": f"{r['by']}\t{r['key'].lower()}"} for r in rows), key="_k")
    return {(r["by"], r["key"].lower()): r["decision"] for r in keyed.values()}


def rule_for(row: Dict[str, str], rules: Dict[Tuple[str, str], str]) -> Tuple[str, str]:
    """(decision, matched-by) using msg > list > sender > domain."""
    for by, value in (("msg", row["msg"]), ("list", row["list_id"]),
                      ("sender", row["from_addr"]), ("domain", row["domain"])):
        if value and (by, value.lower()) in rules:
            return rules[(by, value.lower())], f"{by}:{value}"
    return "undecided", ""


def plan(messages: List[Dict[str, str]], rules) -> List[Dict[str, object]]:
    seen: Dict[str, str] = {}
    out = []
    for r in messages:
        decision, reason = rule_for(r, rules)
        if r["message_id"] and r["message_id"] in seen:
            decision, reason = "delete", f"duplicate of {seen[r['message_id']]}"
        elif r["message_id"]:
            seen[r["message_id"]] = f"{r['source_file']}#{r['source_index']}"
        out.append({**{c: r[c] for c in PLAN_COLS if c in r}, "decision": decision, "reason": reason})
    return out


def cmd_decide(args: argparse.Namespace) -> int:
    rows = [{"decided_utc": now_utc(), "by": args.by, "key": k.strip().strip("<>"), "decision": args.decision}
            for k in args.keys if k.strip()]
    append_tsv(home_file("decisions.tsv"), DECISION_COLS, rows)
    messages = list(read_tsv(home_file("messages.tsv")))
    rules = load_rules()
    hits = sum(1 for m in messages if rule_for(m, rules)[0] == args.decision
               and rule_for(m, rules)[1].split(":", 1)[0] == args.by)
    note(f"inbox decide: {len(rows)} {args.by} rule(s) -> {args.decision}; {hits} messages now match")
    return 0


def cmd_decisions(args: argparse.Namespace) -> int:
    rows = latest(({**r, "_k": f"{r['by']}\t{r['key'].lower()}"}
                   for r in read_tsv(home_file("decisions.tsv"))), key="_k").values()
    write_tsv(rows, DECISION_COLS, sys.stdout)
    return 0


# ── views ───────────────────────────────────────────────────────────────────

def _messages() -> List[Dict[str, str]]:
    rows = list(read_tsv(home_file("messages.tsv")))
    if not rows:
        note("inbox: messages.tsv is empty; run `singine inbox index` first")
    return rows


def cmd_senders(args: argparse.Namespace) -> int:
    rules = load_rules()
    agg: Dict[str, Dict[str, object]] = {}
    for m in _messages():
        key = m["domain"] if args.by_domain else m["from_addr"]
        a = agg.setdefault(key, {"from_addr": key, "messages": 0, "bytes": 0, "first_utc": m["date_utc"],
                                 "last_utc": m["date_utc"], "list_id": "", "unsubscribe": "",
                                 "decision": rule_for(m, rules)[0]})
        a["messages"] += 1
        a["bytes"] += int(m["bytes"] or 0)
        if m["date_utc"]:
            a["first_utc"] = min(filter(None, [a["first_utc"], m["date_utc"]]))
            a["last_utc"] = max(a["last_utc"], m["date_utc"])
        a["list_id"] = a["list_id"] or m["list_id"]
        a["unsubscribe"] = a["unsubscribe"] or m["unsubscribe"]
    rows = sorted(agg.values(), key=lambda a: (-int(a["messages"]), -int(a["bytes"])))
    write_tsv(rows[: args.top or None], SENDER_COLS, sys.stdout)
    return 0


def cmd_dupes(args: argparse.Namespace) -> int:
    groups: Dict[str, List[Dict[str, str]]] = {}
    for m in _messages():
        if m["message_id"]:
            groups.setdefault(m["message_id"], []).append(m)
    dup = {k: v for k, v in groups.items() if len(v) > 1}
    write_tsv(({"message_id": k, "copies": len(v), "subject": v[0]["subject"],
                "sources": " | ".join(f"{m['source_file']}#{m['source_index']}" for m in v)}
               for k, v in dup.items()), ["message_id", "copies", "subject", "sources"], sys.stdout)
    note(f"inbox dupes: {len(dup)} messages stored more than once, "
         f"{sum(len(v) - 1 for v in dup.values())} redundant copies")
    return 0


def cmd_plan(args: argparse.Namespace) -> int:
    rows = plan(_messages(), load_rules())
    write_tsv(rows, PLAN_COLS, sys.stdout)
    by: Dict[str, List[int]] = {}
    for r in rows:
        c = by.setdefault(str(r["decision"]), [0, 0])
        c[0] += 1
        c[1] += int(r["bytes"] or 0)
    note("inbox plan: " + ", ".join(f"{k} {v[0]} ({v[1] / 1048576:.1f} MB)" for k, v in sorted(by.items()))
         + ". Nothing has been changed in Dropbox.")
    return 0


def cmd_export_mbox(args: argparse.Namespace) -> int:
    """Write the messages you keep (and, by default, undecided ones) to a local mbox."""
    try:
        files = {str(r["rel_path"]): dict(r) for r in open_catalog().files(kind="email")}
    except ConnectorUnavailable as exc:
        note(f"inbox export-mbox: {exc}")
        return 2
    wanted = {"keep"} | (set() if args.only_keep else {"undecided"})
    chosen: Dict[str, set] = {}
    for r in plan(_messages(), load_rules()):
        if r["decision"] in wanted:
            chosen.setdefault(str(r["source_file"]), set()).add(int(r["source_index"]))

    out = Path(args.output).expanduser()
    if out.exists() and not args.append:
        note(f"inbox export-mbox: {out} exists (use --append, or choose a new file)")
        return 2
    out.parent.mkdir(parents=True, exist_ok=True)
    box = mailbox.mbox(str(out))
    written = missing = 0
    try:
        box.lock()
        for source, indexes in chosen.items():
            f = files.get(source)
            ext = Path(source).suffix.lower()
            key = (f or {}).get("content_hash") or hashlib.sha1(source.encode()).hexdigest()
            path = home_file("cache") / f"{key}{ext}"
            if not path.exists():
                missing += 1
                continue
            for i, raw in iter_messages(path, ext):
                if i in indexes:
                    box.add(mailbox.mboxMessage(raw))
                    written += 1
        box.flush()
    finally:
        box.unlock()
        box.close()
    note(f"inbox export-mbox: {written} messages -> {out}"
         + (f"; {missing} sources not cached (re-run `singine inbox index`)" if missing else ""))
    return 0


# ── argparse wiring (called from singine.command) ────────────────────────────

def register(sub) -> None:
    parser = sub.add_parser("inbox", help="Review email exports (.eml/.emlx/.mbox) in Dropbox /00-RAW")
    isub = parser.add_subparsers(dest="inbox_subcommand", metavar="COMMAND")
    parser.set_defaults(func=lambda a: (parser.print_help(), 1)[1])

    p = isub.add_parser("index", help="Download and parse email exports into messages.tsv")
    p.add_argument("--origin", help="only this origin (default: every email file in 00-RAW)")
    p.add_argument("--under", help="only below this subfolder of 00-RAW")
    p.add_argument("-o", "--output", help="default ~/.singine/inbox/messages.tsv; - for stdout")
    p.set_defaults(func=cmd_index)

    p = isub.add_parser("senders", help="Messages and bytes per sender (or domain), biggest first")
    p.add_argument("--by-domain", action="store_true")
    p.add_argument("--top", type=int, default=0)
    p.set_defaults(func=cmd_senders)

    p = isub.add_parser("dupes", help="Messages stored in more than one export (same Message-ID)")
    p.set_defaults(func=cmd_dupes)

    p = isub.add_parser("decide", help="Record keep/delete for senders, domains, lists or messages")
    p.add_argument("decision", choices=DECISIONS)
    p.add_argument("keys", nargs="+", help="addresses, domains, List-Ids or msg ids")
    p.add_argument("--by", choices=KEY_TYPES, default="sender")
    p.set_defaults(func=cmd_decide)

    p = isub.add_parser("decisions", help="Print the effective rule per key")
    p.set_defaults(func=cmd_decisions)

    p = isub.add_parser("plan", help="Effective decision per message (read-only)")
    p.set_defaults(func=cmd_plan)

    p = isub.add_parser("export-mbox", help="Write kept (+ undecided) messages to a clean local mbox")
    p.add_argument("output")
    p.add_argument("--only-keep", action="store_true", help="leave out undecided messages")
    p.add_argument("--append", action="store_true", help="append to an existing mbox")
    p.set_defaults(func=cmd_export_mbox)
