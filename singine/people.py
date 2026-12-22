"""singine people: the master dataset of everyone you know.

    singine people import linkedin/             the folder with both exports
    singine people status                       how many, how good
    singine people find data governance --company ing --show phone
    singine people show ID
    singine people same ID ID                   (or: different)
    singine people find --worked collibra       works there, or used to (or: --never)
    singine people worked collibra ID           you know they did (or: --no)
    singine people export people.csv            (or: .xml)

Every contact card and every LinkedIn connection is a source record and stays as
it came. Records of one person are joined (Union-Find) into one golden record:

    sure      same email or phone and names that fit; same profile link; same
              name and company; or you said so
    likely    same full name, and no one else has it. Joined, and marked as such
    possible  namesakes, similar names, the same email or number under another
              name. Never joined: you decide

Two LinkedIn members are never joined, nor two full names that do not fit (families
share numbers), nor what you called different.

A golden record takes name, company and position from LinkedIn, where people keep
them up to date, and all the rest from every record that has it, each value with
its source. Its id is the id of its first record; the ids of the others lead to it.

LinkedIn tells where people work now, not where they worked before. That comes from
an address at the company, a contact card that names it, and what you say.

Everything stays in people/ in singine's state folder, readable by you only. The
ledger records imports and decisions, without names. SilkPage shows the People
pages of the Decision Hub from what the service answers on /people.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import os
import re
import sqlite3
import sys
import unicodedata
import time
import urllib.parse
import xml.etree.ElementTree as ET
import zipfile
from collections import Counter, defaultdict
from contextlib import contextmanager
from difflib import SequenceMatcher
from pathlib import Path
from typing import Dict, Iterable, List, NamedTuple, Optional, Set, Tuple

from . import linkedin, message, vcard
from .linkedin import profile
from .message import Refused

SURE, LIKELY, POSSIBLE = "sure", "likely", "possible"
LEVELS = (SURE, LIKELY, POSSIBLE)
VERDICTS = ("same", "different")
SHOW = ("all", "linkedin", "contacts", "both", "check", "phone", "email", "unreachable")
SORTS = ("name", "connected", "oldest", "messages", "touch")
SOURCES = {"linkedin": "LinkedIn", "contacts": "Contacts"}
PAGE = 50
CONTROL = re.compile("[^\t\n\r\u0020-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")
EMAIL = re.compile(r"[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>.]{2,}")
# in a name, these say nothing about who it is
TITLES = set("mr mrs ms miss dr drs prof professor ir ing eng phd mba msc bsc ma ba md llm cpa pmp cissp cdmp".split())
PRONOUNS = set("she her hers he him his they them theirs elle il zij haar hij hem".split())
LEGAL = set("inc llc ltd limited plc gmbh ag sa nv bv srl sprl bvba sas spa corp corporation co company group the".split())
PUBLIC_MAIL = set("gmail googlemail hotmail outlook live msn yahoo ymail icloud me mac aol gmx proton protonmail "
                  "skynet telenet".split())
LETTERS = str.maketrans({"ø": "o", "ł": "l", "đ": "d", "ð": "d", "þ": "th", "æ": "ae", "œ": "oe", "ı": "i"})
# numbers written without a country: Belgian mobile and land lines, Iranian mobile and Tehran
NATIONAL = ((re.compile(r"04\d{8}|0[1-9]\d{7}"), "32"), (re.compile(r"09\d{9}|021\d{8}"), "98"))


# ── comparing ────────────────────────────────────────────────────────────────

def fold(text: str) -> str:
    """Lower case, without accents or punctuation: 'Élodie  Van-Damme' -> 'elodie van damme'."""
    plain = "".join(c for c in unicodedata.normalize("NFKD", text or "") if not unicodedata.combining(c))
    return " ".join(re.findall(r"[^\W_]+", plain.casefold().translate(LETTERS)))


def words(name: str) -> List[str]:
    return [w for w in fold((name or "").replace(".", "")).split() if w not in TITLES]      # Ph.D. -> PhD


def name_key(name: str) -> Tuple[str, ...]:
    """The words of a name in alphabetical order, without titles, 'Doe, PhD' or '(she/her)'."""
    return tuple(sorted(words(re.sub(r"\([^)]*\)", " ", (name or "").partition(",")[0]))))


def name_keys(record: dict) -> Set[Tuple[str, ...]]:
    """Every full name a record answers to: 'Pieter (Piet) Jansen' is also Piet Jansen."""
    name = record["name"].partition(",")[0]
    plain = words(re.sub(r"\([^)]*\)", " ", name))
    keys = {tuple(sorted(plain))}
    for other in [*re.findall(r"\(([^)]*)\)", name), *record["nickname"].split(",")]:
        extra = [w for w in words(other) if w not in PRONOUNS]
        if plain and 0 < len(extra) <= 3:
            keys |= {tuple(sorted(extra + plain[1:])), tuple(sorted(plain[:1] + extra)), tuple(sorted(plain + extra))}
    return {k for k in keys if len(k) > 1}


def spelled(email: str) -> str:
    """The name an address spells: jan.de-vries@… -> 'jan de vries'; '' for info@… or jdv1@…"""
    parts = re.split(r"[._-]+", email.partition("@")[0])
    return " ".join(parts) if len(parts) > 1 and all(len(p) > 1 and p.isalpha() for p in parts) else ""


def company_words(company: str) -> frozenset:
    return frozenset(w for w in fold(company).split() if w not in LEGAL)


def same_company(a: dict, b: dict) -> bool:
    x, y = company_words(a["company"]), company_words(b["company"])
    if x and y and (x <= y or y <= x):
        return True
    for company, emails in ((a["company"], b["emails"]), (b["company"], a["emails"])):      # jane@acme.com: Acme
        names = {"".join(fold(company).split()), *company_words(company)} - PUBLIC_MAIL - {""}
        for email in emails:
            if set(email["value"].lower().rpartition("@")[2].split(".")[:-1]) & names:
                return True
    return False


def similar(a: Tuple[str, ...], b: Tuple[str, ...]) -> bool:
    """Jan de Vries / Jan Peter de Vries, or a spelling apart."""
    if len(a) < 2 or len(b) < 2:
        return False
    if set(a) <= set(b) or set(b) <= set(a):
        return True
    # only the words they do not share, so that Catherine and Katherine meet whatever the surname
    m = SequenceMatcher(None, " ".join(w for w in a if w not in b), " ".join(w for w in b if w not in a), autojunk=False)
    return len(set(a) & set(b)) > 0 and m.quick_ratio() >= .85 and m.ratio() >= .85


def fits(a: dict, b: dict) -> bool:
    """Whether two records could name one person: Piet / Piet Jansen / P. Jansen, not Anna Jansen / Piet Jansen."""
    def fit(x: Tuple[str, ...], y: Tuple[str, ...]) -> bool:
        left, right = [w for w in x if w not in y], [w for w in y if w not in x]
        if len(left) > len(right):
            left, right = right, left
        shared = len(set(x) & set(y)) > 0
        return shared and all(any(len(min(w, o, key=len)) == 1 and w[0] == o[0] for o in right) for w in left) \
            or similar(x, y)

    return any(fit(x, y) for x in name_keys(a) | {name_key(a["name"])} for y in name_keys(b) | {name_key(b["name"])})


def phone(text: str) -> Tuple[str, str]:
    """(the number as +32470…, what is uncertain: '', 'country' or 'number')."""
    written = re.split(r"(?i)\s*(?:ext|x|,|;|#|p(?=\d))", text.replace("(0)", ""), maxsplit=1)[0].strip()
    digits = re.sub(r"\D", "", written)
    if written.startswith(("+", "(+")):
        number = digits
    elif digits.startswith("00"):
        number = digits[2:]
    else:
        for form, country in NATIONAL:
            if form.fullmatch(digits):
                return f"+{country}{digits[1:]}", "country"
        return digits or text, "number"
    number = re.sub(r"^(32|98|31|33|44|49)0", r"\1", number)
    return f"+{number}", "" if 8 <= len(number) <= 15 else "number"


# ── matching ─────────────────────────────────────────────────────────────────

class Pair(NamedTuple):
    left: str
    right: str
    strength: str
    reason: str


def pairs(connections: List[dict], cards: List[dict]) -> List[Pair]:
    """What the data suggests about every two records, before anyone decides."""
    records = {r["key"]: r for r in connections + cards}
    member = {c["key"] for c in connections}
    plain = {k: name_key(r["name"]) for k, r in records.items()}
    keys = {k: name_keys(r) for k, r in records.items()}
    any_word = {k: {w for key in keys[k] | {plain[k]} for w in key} for k in records}
    best: Dict[Tuple[str, str], Tuple[str, str]] = {}

    def add(a: str, b: str, strength: str, reason: str) -> None:
        if a == b or a in member and b in member:
            return
        pair = (a, b) if a in member or b not in member and a < b else (b, a)
        if pair not in best or LEVELS.index(strength) < LEVELS.index(best[pair][0]):
            best[pair] = (strength, reason)

    def index(values) -> Dict[object, List[str]]:
        found = defaultdict(list)
        for k, r in records.items():
            for value in dict.fromkeys(values(r)):
                if value:
                    found[value].append(k)
        return found

    def every(found: Dict[object, List[str]]) -> Iterable[Tuple[str, str]]:
        for ks in found.values():
            if len(ks) <= 12:                           # more is a switchboard, not a person
                yield from ((a, b) for i, a in enumerate(ks) for b in ks[:i])

    for a, b in every(index(lambda r: [profile(r["url"]), *(profile(u["value"]) for u in r["urls"])])):
        add(a, b, SURE, "Same LinkedIn profile")
    numbers = index(lambda r: [n for n, doubt in (phone(p["value"]) for p in r["phones"]) if len(n) > 7])
    for found, what in ((index(lambda r: [e["value"].lower() for e in r["emails"]]), "email address"),
                        (numbers, "phone number")):
        for a, b in every(found):
            unnamed = what == "email address" and not (plain[a] and plain[b])
            if unnamed or fits(records[a], records[b]):
                add(a, b, SURE, f"Same {what}")
            elif any_word[a] & any_word[b]:
                add(a, b, POSSIBLE, f"Same {what} and part of the name; family, perhaps")
            else:
                add(a, b, POSSIBLE, f"Same {what}, but another name")

    by_name = index(lambda r: keys[r["key"]])
    by_email_name = index(lambda r: [k for k in (name_key(spelled(e["value"])) for e in r["emails"]) if len(k) > 1])
    for key, ks in by_name.items():
        members = [k for k in ks if k in member]
        for a in ks:
            for b in members if a not in member else ():
                if same_company(records[a], records[b]):
                    add(a, b, SURE, "Same name and company")
                elif len(members) == 1:
                    add(a, b, LIKELY, "Same name, and no one else on LinkedIn has it")
                else:
                    add(a, b, POSSIBLE, f"Same name, which {len(members)} of your connections have")
        ours = [k for k in ks if k not in member]
        for i, a in enumerate(ours):
            for b in ours[:i]:
                born = {records[a]["birthday"], records[b]["birthday"]} - {""}
                if len(born) > 1:
                    add(a, b, POSSIBLE, "Same name, but another birthday")
                elif same_company(records[a], records[b]):
                    add(a, b, SURE, "Same name and company")
                elif len(members) > 1:
                    add(a, b, POSSIBLE, f"Same name, which {len(members)} of your connections have")
                else:
                    add(a, b, LIKELY, "Two contact cards with the same name")
        # a card that is only an address: jan.de.vries@acme.com
        for a in by_email_name.get(key, ()):
            for b in ks if not plain[a] else ():
                if same_company(records[a], records[b]):
                    add(a, b, SURE, "The email address spells the name, at the same company")
                elif len(ks) == 1:
                    add(a, b, LIKELY, "The email address spells the name")
                else:
                    add(a, b, POSSIBLE, "The email address spells the name, which others have too")

    by_word = defaultdict(list)
    for c in connections:
        for word in set(plain[c["key"]]):
            by_word[word].append(c["key"])
    known = {k for pair, (strength, _) in best.items() if strength != POSSIBLE and pair[0] in member for k in pair}
    for card in cards:
        a = card["key"]
        if a not in known and len(plain[a]) > 1:
            for b in {b for word in set(plain[a]) for b in by_word[word]}:
                if similar(plain[a], plain[b]):
                    add(a, b, POSSIBLE, "Similar name")
    return [Pair(a, b, *found) for (a, b), found in best.items()]


def clash(a: dict, b: dict) -> bool:
    """Two full names that cannot be one person's."""
    return len(name_key(a["name"])) > 1 and len(name_key(b["name"])) > 1 and not fits(a, b)


def join(members: Iterable[str], keys: Iterable[str], suggested: Iterable[Pair], decided: Dict[Tuple[str, str], str],
         clashing=lambda a, b: False):
    """({record: its group's root}, [pairs that joined], [pairs left to decide])."""
    member, suggested = set(members), list(suggested)
    parent = {k: k for k in keys}
    group = {k: {k} for k in parent}
    apart = defaultdict(set)
    for (a, b), verdict in decided.items():
        if verdict == "different":
            apart[a].add(b)
            apart[b].add(a)

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = x = parent[parent[x]]
        return x

    def union(a: str, b: str, certain: bool = False) -> Optional[bool]:
        """True: joined now; None: they were; False: they may not be."""
        a, b = find(a), find(b)
        if a == b:
            return None
        if group[a] & member and group[b] & member or any(apart[k] & group[b] for k in group[a]):
            return False
        if not certain and any(clashing(x, y) for x in group[a] for y in group[b]):
            return False
        a, b = (a, b) if len(group[a]) >= len(group[b]) else (b, a)
        parent[b] = a
        group[a] |= group.pop(b)
        return True

    used, waiting = [], []
    for (a, b), verdict in decided.items():
        if verdict == "same" and union(a, b, certain=True):
            used.append(Pair(a, b, SURE, "You said they are the same person"))
    # a card that fits two connections equally well goes to neither
    rivals = defaultdict(list)
    for p in suggested:
        if p.left in member and p.strength != POSSIBLE and decided.get((p.left, p.right)) != "different":
            rivals[p.right].append(p)
    unclear = {p for ps in rivals.values() for level in LEVELS[:2]
               for p in ps if p.strength == level and sum(q.strength == level for q in ps) > 1
               and not (level == LIKELY and any(q.strength == SURE for q in ps))}
    for level in LEVELS[:2]:
        for p in suggested:
            if p.strength == level and p not in unclear:
                done = union(p.left, p.right, certain=p.reason == "Same LinkedIn profile")
                if done:
                    used.append(p)
                elif done is False:
                    waiting.append(p)
    waiting += [p for p in suggested if p.strength == POSSIBLE or p in unclear]
    roots = {k: find(k) for k in parent}
    open_ = [p for p in waiting if roots[p.left] != roots[p.right]
             and not any(apart[k] & group[roots[p.right]] for k in group[roots[p.left]])
             and not (group[roots[p.left]] & member and group[roots[p.right]] & member)]
    return roots, used, open_


# ── the golden record ────────────────────────────────────────────────────────

def first(records: List[dict], field: str) -> str:
    return next((r[field] for r in records if r[field]), "")


def gather(records: List[dict], field: str, key) -> List[dict]:
    """Every different value, once, with its label and where it came from."""
    found: Dict[str, dict] = {}
    for r in records:
        for x in r[field]:
            k, value, doubt = key(x["value"])
            kept = found.setdefault(k, {"value": value, "label": "", "doubt": doubt, "written": x["value"], "sources": []})
            kept["label"] = kept["label"] or x["label"]
            kept["doubt"] = min(kept["doubt"], doubt, key=len)
            if SOURCES[r["source"]] not in kept["sources"]:
                kept["sources"].append(SOURCES[r["source"]])
    return list(found.values())


def golden(records: List[dict], activity: Dict[str, dict]) -> dict:
    """One record of the records of one person; a LinkedIn connection comes first."""
    records = sorted(records, key=lambda r: (r["source"] != "linkedin", -len(name_key(r["name"])), r["key"]))
    linked = records[0] if records[0]["source"] == "linkedin" else None
    employed = next((r for r in records if r["company"] or r["position"]), records[0])
    g = {"id": records[0]["key"], "records": records, "kind": "person" if linked else records[0]["kind"],
         "name": first(records, "name"), "nickname": first(records, "nickname"),
         "company": employed["company"], "position": employed["position"],
         "url": linked["url"] if linked else "", "connected": linked["connected"] if linked else "",
         "birthday": first(records, "birthday"), "note": "\n".join(dict.fromkeys(r["note"] for r in records if r["note"])),
         "groups": list(dict.fromkeys(x for r in records for x in r["groups"])),
         "emails": gather(records, "emails", lambda v: (v.lower(), v, "" if EMAIL.fullmatch(v) else "address")),
         "phones": gather(records, "phones", lambda v: (phone(v)[0], *phone(v))),
         "addresses": gather(records, "addresses", lambda v: (fold(v), v, "")),
         "urls": gather(records, "urls", lambda v: (v.rstrip("/").lower(), v, "")),
         "activity": activity.get(profile(linked["url"])) if linked else None, "possible": [], "worked": {}}
    issues = []
    if not g["name"]:
        address = next((e["value"] for e in g["emails"]), "")
        g["name"] = (spelled(address).title() or g["company"] or address
                     or next((p["value"] for p in g["phones"]), "") or "No name")
        if g["kind"] == "person":
            issues.append(("name", "No name on the card; this one is made from the other details"))
    if not linked and not g["emails"] and not g["phones"]:
        issues.append(("unreachable", "No email address or phone number"))
    if any(e["doubt"] for e in g["emails"]):
        issues.append(("email", "An email address is not well formed"))
    if any(p["doubt"] == "number" for p in g["phones"]):
        issues.append(("phone", "A phone number is incomplete or has no country"))
    if any(p["doubt"] == "country" for p in g["phones"]):
        issues.append(("country", "A phone number had no country; it was worked out from its form"))
    if len({r["birthday"] for r in records} - {""}) > 1:
        issues.append(("birthday", "The records have different birthdays"))
    g["issues"] = issues
    return g


ISSUES = {"match": "Joined by name only", "possible": "Could be the same as another person",
          "unreachable": "No email address or phone number", "name": "No name on the card",
          "email": "An email address that is not well formed", "phone": "A phone number that is incomplete",
          "country": "A phone number whose country was worked out", "birthday": "Different birthdays"}


# ── who works, or worked, where ──────────────────────────────────────────────

NOW, BEFORE, UNKNOWN, MENTIONED = "now", "before", "unknown", "mentioned"


def asked_company(company: str) -> frozenset:
    found = company_words(company)
    if not found:
        raise Refused("Name a company.")
    return found


def worked(g: dict, company: str) -> Tuple[str, str]:
    """(status, why): now, before, unknown (was there, perhaps still is), mentioned (no proof), or ''."""
    asked_for = asked_company(company)
    said = g["worked"].get(" ".join(sorted(asked_for)))
    if said == "no":
        return "", "You said so"
    if g["kind"] == "organisation" and not said:
        return "", ""
    linked = g["records"][0] if g["records"][0]["source"] == "linkedin" else None
    if linked and asked_for <= company_words(linked["company"]):
        return NOW, "LinkedIn"
    cards = [r for r in g["records"] if r["source"] == "contacts"]
    label = "".join(w for w in fold(company).split() if w in asked_for)
    why = [text for text, yes in (
        ("You said so", said),
        ("An address there", label not in PUBLIC_MAIL and any(
            label in e["value"].lower().rpartition("@")[2].split(".")[:-1] for e in g["emails"])),
        ("A contact card", any(asked_for <= company_words(r["company"]) for r in cards))) if yes]
    if why:
        return BEFORE if linked and linked["company"] else UNKNOWN, ", ".join(why)
    for text, fields in (("In the name", ("name", "nickname")), ("In the position", ("position",)), ("In the note", ("note",))):
        if any(asked_for <= set(fold(r[f]).split()) for r in cards for f in fields):
            return MENTIONED, text
    return "", ""


# ── storage ──────────────────────────────────────────────────────────────────

def database() -> Path:
    return message.home("singine") / "people" / "people.db"


@contextmanager
def opened():
    """The database, in one transaction, in a folder only you can read."""
    path = database()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
    db = sqlite3.connect(path, timeout=10)
    try:
        with db:
            db.execute("CREATE TABLE IF NOT EXISTS records (source TEXT, key TEXT PRIMARY KEY, body TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS activity (profile TEXT PRIMARY KEY, body TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS imports (source TEXT PRIMARY KEY, at TEXT, skipped INTEGER)")
            db.execute("CREATE TABLE IF NOT EXISTS pairs (a TEXT, b TEXT, strength TEXT, reason TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS decisions (a TEXT, b TEXT, verdict TEXT, at TEXT, PRIMARY KEY (a, b))")
            db.execute("CREATE TABLE IF NOT EXISTS worked (key TEXT, company TEXT, verdict TEXT, at TEXT, PRIMARY KEY (key, company))")
            yield db
    finally:
        db.close()


def stored(db, source: str) -> List[dict]:
    return [{**json.loads(body), "source": source}
            for body, in db.execute("SELECT body FROM records WHERE source = ? ORDER BY key", (source,))]


def files(path: Path) -> Dict[str, bytes]:
    """{name in lower case: content} of what singine reads in a file, a folder or a ZIP."""
    def wanted(name: str) -> bool:
        return name.endswith(".vcf") or name in ("connections.csv", *linkedin.ACTIVITY)

    if path.is_dir():
        found = [p for p in sorted(path.rglob("*")) if p.is_file() and wanted(p.name.lower())]
        names = Counter(p.name.lower() for p in found)
        twice = [n for n, count in names.items() if count > 1]
        if twice:
            raise Refused(f"{path} holds more than one {twice[0]}. Name the folder of one export.")
        return {p.name.lower(): p.read_bytes() for p in found}
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as z:
            return {n.rpartition("/")[2].lower(): z.read(n) for n in z.namelist()
                    if wanted(n.rpartition("/")[2].lower())}
    return {"connections.csv" if path.suffix.lower() == ".csv" else path.name.lower() + ".vcf": path.read_bytes()}


def take_in(paths: List[Path]) -> Dict[str, dict]:
    """Import the files, all or none, and match again. Files of the same kind are taken together."""
    read: Dict[str, dict] = {}
    activity: Dict[str, dict] = {}
    for path in paths:
        inside = files(path)
        if not any(n.endswith(".vcf") or n == "connections.csv" for n in inside):
            raise Refused(f"{path.name} has no Connections.csv and no vCard file (.vcf). When you ask LinkedIn for "
                          "your data, include Connections.")
        for name, data in inside.items():
            if name in linkedin.ACTIVITY:
                continue
            source = "linkedin" if name == "connections.csv" else "contacts"
            found, skipped = linkedin.read_connections(data) if source == "linkedin" else vcard.read_cards(data)
            if not found:
                raise Refused(f"{path.name} has no people in it; nothing was changed.")
            kind = read.setdefault(source, {"found": {}, "skipped": 0})
            kind["found"].update((x["key"], x) for x in found)
            kind["skipped"] += skipped
        activity.update(linkedin.read_activity(inside))
    report = {}
    with opened() as db:
        for source, kind in read.items():
            before = {k for k, in db.execute("SELECT key FROM records WHERE source = ?", (source,))}
            db.execute("DELETE FROM records WHERE source = ?", (source,))
            db.executemany("INSERT INTO records VALUES (?, ?, ?)",
                           [(source, k, json.dumps(x, ensure_ascii=False)) for k, x in kind["found"].items()])
            db.execute("REPLACE INTO imports VALUES (?, ?, ?)", (source, message.stamp(), kind["skipped"]))
            now = set(kind["found"])
            report[source] = {"records": len(now), "new": len(now - before), "gone": len(before - now),
                              "skipped": kind["skipped"]}
        if activity:
            db.execute("DELETE FROM activity")
            db.executemany("INSERT INTO activity VALUES (?, ?)", [(k, json.dumps(v)) for k, v in activity.items()])
        db.execute("DELETE FROM pairs")
        db.executemany("INSERT INTO pairs VALUES (?, ?, ?, ?)", pairs(stored(db, "linkedin"), stored(db, "contacts")))
    message.record("singine", "people-import", **report)
    return report


# ── the dataset ──────────────────────────────────────────────────────────────

class People:
    """Every golden record, as the last import and your decisions have them."""

    def __init__(self):
        self.all: Dict[str, dict] = {}
        self.leads: Dict[str, str] = {}                 # any record's id -> its golden record's
        self.imported: Dict[str, str] = {}
        self.records: Counter = Counter()
        if not database().exists():
            return
        with opened() as db:
            records = {r["key"]: r for s in SOURCES for r in stored(db, s)}
            suggested = [Pair(*row) for row in db.execute("SELECT * FROM pairs")]
            decided = {(a, b): v for a, b, v in db.execute("SELECT a, b, verdict FROM decisions ORDER BY at")
                       if a in records and b in records}
            activity = {k: json.loads(v) for k, v in db.execute("SELECT * FROM activity")}
            self.imported = dict(db.execute("SELECT source, at FROM imports"))
            said = list(db.execute("SELECT key, company, verdict FROM worked ORDER BY at"))
        self.records = Counter(r["source"] for r in records.values())
        roots, used, open_ = join((k for k, r in records.items() if r["source"] == "linkedin"), records, suggested, decided,
                                  lambda a, b: clash(records[a], records[b]))
        groups = defaultdict(list)
        for k, r in records.items():
            groups[roots[k]].append(r)
        ids = {}
        for root, found in groups.items():
            g = golden(found, activity)
            self.all[g["id"]] = g
            ids[root] = g["id"]
        self.leads = {k: ids[root] for k, root in roots.items()}
        for key, company, verdict in said:
            if key in self.leads:
                self.all[self.leads[key]]["worked"][company] = verdict
        why = defaultdict(list)
        for p in used:
            why[p.left].append(p)
            why[p.right].append(p)
        for g in self.all.values():
            joined = {p for r in g["records"] for p in why[r["key"]]}
            g["match"] = "" if not joined else LIKELY if any(p.strength == LIKELY for p in joined) else SURE
            for r in g["records"][1:]:                  # the first one is who the others were joined to
                p = min(why[r["key"]], key=lambda p: (g["id"] not in (p.left, p.right), LEVELS.index(p.strength)))
                r["strength"], r["reason"] = p.strength, p.reason
        seen = set()
        for p in open_:
            a, b = self.leads[p.left], self.leads[p.right]
            if frozenset((a, b)) not in seen:
                seen.add(frozenset((a, b)))
                self.all[a]["possible"].append({"other": b, "left": p.left, "right": p.right, "reason": p.reason})
                self.all[b]["possible"].append({"other": a, "left": p.left, "right": p.right, "reason": p.reason})
        for g in self.all.values():
            if g["match"] == LIKELY:
                g["issues"].append(("match", "Some of these records were joined by name only"))
            if g["possible"]:
                g["issues"].append(("possible", "Could be the same as another person"))
            g["text"] = " " + fold(" ".join(
                [r[f] for r in g["records"] for f in ("name", "nickname", "company", "position", "note")]
                + g["groups"] + [e["value"] for e in g["emails"]])) + " "

    def get(self, key: str) -> dict:
        if key not in self.leads:
            raise KeyError("No one has this id. An import may have changed it.")
        return self.all[self.leads[key]]

    def counts(self) -> Dict[str, int]:
        return {show: sum(shown(g, show) for g in self.all.values()) for show in SHOW}

    def issues(self) -> Counter:
        return Counter(code for g in self.all.values() for code in {c for c, _ in g["issues"]})

    def find(self, q: str = "", company: str = "", position: str = "", since: str = "", until: str = "",
             show: str = "all", sort: str = "name", issue: str = "", worked_at: str = "", never: str = "") -> List[dict]:
        """Those who fit every condition. Words match from their start; words of one or two letters, whole."""
        show, sort = show or "all", sort or "name"
        if show not in SHOW:
            raise Refused(f"Show one of: {', '.join(SHOW)}.")
        if sort not in SORTS:
            raise Refused(f"Sort by one of: {', '.join(SORTS)}.")

        def has(text: str, asked: str) -> bool:
            return all(f" {w}" + (" " if len(w) < 3 else "") in text for w in fold(asked).split())

        found = [g for g in self.all.values()
                 if shown(g, show) and has(g["text"], q)
                 and (not company or has(f" {fold(g['company'])} ", company))
                 and (not position or has(f" {fold(g['position'])} ", position))
                 and (not since or g["connected"] >= since)
                 and (not until or g["connected"] and g["connected"][:len(until)] <= until)
                 and (not issue or issue in {c for c, _ in g["issues"]})
                 and (not worked_at or worked(g, worked_at)[0] in (NOW, BEFORE, UNKNOWN))
                 and (not never or worked(g, never)[0] in (MENTIONED, ""))]
        found.sort(key=lambda g: (not fold(g["name"])[:1].isalpha(), fold(g["name"]), g["id"]))
        if sort == "connected":
            found.sort(key=lambda g: g["connected"], reverse=True)
        elif sort == "oldest":                          # those without a date come last
            found.sort(key=lambda g: (not g["connected"], g["connected"]))
        elif sort in ("messages", "touch"):
            found.sort(key=lambda g: (exchanged(g), last(g)) if sort == "messages" else (last(g), exchanged(g)),
                       reverse=True)
        return found


def exchanged(g: dict) -> int:
    return g["activity"]["sent"] + g["activity"]["received"] if g["activity"] else 0


def last(g: dict) -> str:
    return g["activity"]["last"] if g["activity"] else ""


def shown(g: dict, show: str) -> bool:
    linked, carded = (any(r["source"] == s for r in g["records"]) for s in ("linkedin", "contacts"))
    return {"all": True, "linkedin": linked, "contacts": carded, "both": linked and carded,
            "check": g["match"] == LIKELY or bool(g["possible"]), "phone": bool(g["phones"]),
            "email": bool(g["emails"]), "unreachable": not g["phones"] and not g["emails"]}[show]


_kept: Tuple[object, Optional[People]] = (None, None)


def people() -> People:
    """The dataset; made again only after the database changed."""
    global _kept
    path = database()
    state = (path, path.stat().st_mtime_ns, path.stat().st_size) if path.exists() else None
    if state is None or _kept[0] != state:
        _kept = (state, People())
    return _kept[1]


def decide(a: str, b: str, verdict: str) -> None:
    """Say whether two records, or the people they belong to, are the same person; the last word counts."""
    if verdict not in VERDICTS:
        raise Refused("The answer is same or different.")
    if a == b:
        raise Refused("That is one record, not two.")
    with opened() as db:
        sources = []
        for key in (a, b):
            row = db.execute("SELECT source FROM records WHERE key = ?", (key,)).fetchone()
            if not row:
                raise KeyError(f"No record has the id {key}")
            sources.append(row[0])
        if verdict == "same" and sources == ["linkedin", "linkedin"]:
            raise Refused("These are two LinkedIn members; singine keeps them apart.")
        a, b = (a, b) if sources[0] == "linkedin" or sources[1] != "linkedin" and a < b else (b, a)
        if verdict == "same" and "linkedin" in sources:  # a card belongs to one connection
            db.execute("DELETE FROM decisions WHERE b = ? AND verdict = 'same' AND a IN "
                       "(SELECT key FROM records WHERE source = 'linkedin')", (b,))
        db.execute("REPLACE INTO decisions VALUES (?, ?, ?, ?)", (a, b, verdict, message.stamp()))
    message.record("singine", "people-decision", records=[a, b], verdict=verdict)


def say_worked(key: str, company: str, verdict: str) -> None:
    """Say that someone works or worked at a company, or never did; the last word counts."""
    if verdict not in ("yes", "no"):
        raise Refused("The answer is yes or no.")
    company = " ".join(sorted(asked_company(company)))
    key = people().get(key)["id"]
    with opened() as db:
        db.execute("REPLACE INTO worked VALUES (?, ?, ?, ?)", (key, company, verdict, message.stamp()))
    message.record("singine", "people-worked", record=key, company=company, verdict=verdict)


# ── XML, for SilkPage ────────────────────────────────────────────────────────

# ── pictures: one per person, given by you (pasted or dropped on their page) ──

MAX_PICTURE = 3 * 1024 * 1024
PICTURE_KINDS = (("jpg", "image/jpeg"), ("png", "image/png"), ("webp", "image/webp"), ("gif", "image/gif"))
_seen_pictures: Tuple[object, Dict[str, Tuple[Path, int]]] = (None, {})


def pictures_dir() -> Path:
    return message.home("singine") / "people" / "pictures"


def picture_kind(data: bytes) -> Optional[str]:
    """The picture's extension, from its first bytes: a JPEG, PNG, WebP or GIF, nothing else."""
    if data[:3] == b"\xff\xd8\xff":
        return "jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    return None


def pictured() -> Dict[str, Tuple[Path, int]]:
    """Record key -> (file, when it was given); read again only when the folder changed."""
    global _seen_pictures
    folder = pictures_dir()
    state = folder.stat().st_mtime_ns if folder.exists() else None
    if state is None:
        return {}
    if _seen_pictures[0] != state:
        found = {}
        for f in folder.iterdir():
            key, _, ext = f.name.partition(".")
            if ext in dict(PICTURE_KINDS) and re.fullmatch(r"[0-9a-f]{16}", key):
                found[key] = (f, int(f.stat().st_mtime))
        _seen_pictures = (state, found)
    return _seen_pictures[1]


def picture_of(g: dict) -> Optional[Tuple[Path, int]]:
    """A golden record's picture, kept under the id of any of its records, so a join or an import keeps it."""
    have = pictured()
    for key in [g["id"], *(r["key"] for r in g["records"])]:
        if key in have:
            return have[key]
    return None


def keep_picture(key: str, data: bytes) -> ET.Element:
    g = people().get(key)
    ext = picture_kind(data)
    if not ext:
        raise Refused("That is not a picture singine keeps: a JPEG, PNG, WebP or GIF.")
    if len(data) > MAX_PICTURE:
        raise Refused("That picture is larger than 3 MB.")
    folder = pictures_dir()
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    drop_picture(key, missing_ok=True)
    temporary = folder / f".{g['id']}.tmp"
    with open(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as f:
        f.write(data)
    temporary.replace(folder / f"{g['id']}.{ext}")
    message.record("singine", "people-picture", given="yes")
    return element(None, "picture", id=g["id"], at=str(int(time.time())))


def drop_picture(key: str, missing_ok: bool = False) -> ET.Element:
    g = people().get(key)
    gone = False
    for k in [g["id"], *(r["key"] for r in g["records"])]:
        for ext, _ in PICTURE_KINDS:
            f = pictures_dir() / f"{k}.{ext}"
            if f.exists():
                f.unlink()
                gone = True
    if not gone and not missing_ok:
        raise Refused(f"{g['name']} has no picture.")
    return element(None, "picture", id=g["id"], removed="yes")


def picture_answer(rest: str):
    """GET /people/ID/picture: the picture itself."""
    key, _, what = rest.partition("/")
    if what != "picture":
        raise KeyError(rest)
    found = picture_of(people().get(key))
    if not found:
        raise KeyError(f"No picture for {key}")
    return found[0].read_bytes(), dict(PICTURE_KINDS)[found[0].suffix[1:]]


def asked_picture(rest: str, body: bytes) -> ET.Element:
    """POST /people/ID/picture: the picture's bytes keep it; an empty body takes it away."""
    key, _, what = rest.partition("/")
    if what != "picture":
        raise KeyError(rest)
    return keep_picture(key, body) if body else drop_picture(key)


def element(parent: Optional[ET.Element], tag: str, text: str = "", **attributes) -> ET.Element:
    values = {k: CONTROL.sub("\ufffd", str(v)) for k, v in attributes.items() if v not in ("", None)}
    e = ET.Element(tag, values) if parent is None else ET.SubElement(parent, tag, values)
    e.text = CONTROL.sub("\ufffd", text)
    return e


def safe(url: str) -> str:
    return url if re.match(r"https?://", url, re.I) else ""


def person_element(parent: ET.Element, g: dict, full: bool = False, reach: bool = False, at: str = "") -> ET.Element:
    """A golden record. In a list, whether there is an email or a phone number, not which; in a directory
    (reach) also which; alone or exported (full), everything. `at`: say what they have to do with a company."""
    status, why = worked(g, at) if at else ("", "")
    letter = fold(g["name"])[:1].upper()
    e = element(parent, "person", id=g["id"], kind=g["kind"], name=g["name"], nickname=g["nickname"],
                company=g["company"], position=g["position"], connected=g["connected"], match=g["match"],
                possible=len(g["possible"]) or "", email=len(g["emails"]) or "", phone=len(g["phones"]) or "",
                linkedin="yes" if g["records"][0]["source"] == "linkedin" else "",
                contacts=sum(r["source"] == "contacts" for r in g["records"]) or "",
                messages=exchanged(g) or "", last=last(g), worked=status, why=why,
                picture=(picture_of(g) or (None, ""))[1])
    if reach or full:
        e.attrib.update({k: v for k, v in (("url", safe(g["url"])), ("initial", letter if "A" <= letter <= "Z" else "Other")) if v})
    if reach and not full:
        for kind, tag in (("phones", "phone"), ("emails", "email")):
            for x in g[kind]:
                element(e, tag, x["value"], doubt=x["doubt"])
    if not full:
        return e
    if g["birthday"]:
        e.set("birthday", g["birthday"])
    for kind, tag in (("phones", "phone"), ("emails", "email"), ("addresses", "address"), ("urls", "link")):
        for x in g[kind]:
            element(e, tag, x["value"], label=x["label"], doubt=x["doubt"], source=", ".join(x["sources"]),
                    written=x["written"] if x["written"] != x["value"] else "",
                    href=safe(x["value"]) if tag == "link" else "")
    for name in g["groups"]:
        element(e, "group", name)
    if g["note"]:
        element(e, "note", g["note"])
    if g["activity"]:
        element(e, "activity", **g["activity"])
    for r in g["records"]:
        element(e, "record", key=r["key"], source=SOURCES[r["source"]], name=r["name"], company=r["company"],
                position=r["position"], strength=r.get("strength"), reason=r.get("reason"))
    for code, text in g["issues"]:
        element(e, "issue", text, code=code)
    return e


def asked(query: Dict[str, str]) -> Dict[str, str]:
    return {k: query.get(k, "")[:200] for k in ("q", "company", "position", "since", "until", "show", "sort", "issue",
                                                "worked", "never")}


def finding(ask: Dict[str, str]) -> List[dict]:
    return people().find(**{"worked_at" if k == "worked" else k: v for k, v in ask.items()})


def people_xml(query: Dict[str, str], everyone: bool = False) -> ET.Element:
    """A list: a page of it; a directory, {all: yes}, with everyone and how to reach them; or everyone with
    all details. Asked who worked somewhere, it also gives those whose card only mentions the company."""
    directory = query.get("all") == "yes" and not everyone
    data, ask = people(), asked(query)
    ask["show"], ask["sort"] = ask["show"] or "all", ask["sort"] or "name"
    found = finding(ask)
    start = int(query["offset"]) if re.fullmatch(r"\d{1,7}", query.get("offset", "")) else 0
    given = {k: v for k, v in ask.items() if v}         # for links to other pages of the same list
    doc = element(None, "people", found=len(found), offset=start, limit=len(found) if everyone or directory else PAGE,
                  query=urllib.parse.urlencode(given), made=message.stamp(), **ask,
                  issuename=ISSUES.get(ask["issue"], ask["issue"]),
                  linkedin=data.imported.get("linkedin"), contacts=data.imported.get("contacts"))
    if not everyone and not directory:
        for show, n in data.counts().items():
            element(doc, "count", show=show, n=n)
        if not ask["company"]:
            for name, n in Counter(g["company"] for g in found if g["company"]).most_common(12):
                if n > 1:
                    element(doc, "company", name, n=n, query=urllib.parse.urlencode({**given, "company": name}))
    for g in found if everyone or directory else found[start:start + PAGE]:
        person_element(doc, g, full=everyone, reach=directory, at=ask["worked"])
    if ask["worked"] and (everyone or directory):
        rest = element(doc, "mentioned")
        for g in finding({**ask, "worked": "", "never": ask["worked"]}):
            if worked(g, ask["worked"])[0] == MENTIONED:
                person_element(rest, g, full=everyone, reach=directory, at=ask["worked"])
    return doc


def person_xml(key: str, companies: Iterable[str] = ()) -> ET.Element:
    data = people()
    g = data.get(key)
    doc = element(None, "people")
    person_element(doc, g, full=True)
    for company in companies:
        status, why = worked(g, company)
        element(doc, "worked", company, status=status, why=why)
    for x in g["possible"]:
        o = data.all[x["other"]]
        element(doc, "possible", id=o["id"], name=o["name"], company=o["company"], position=o["position"],
                left=x["left"], right=x["right"], reason=x["reason"])
    return doc


def dataset_xml() -> ET.Element:
    """The dataset described: its sources, how records were joined, how complete and how good it is."""
    data = people()
    everyone, n = list(data.all.values()), data.counts()
    doc = element(None, "dataset", people=len(everyone), both=n["both"], made=message.stamp())
    for source, name in SOURCES.items():
        element(doc, "source", name, records=data.records[source], at=data.imported.get(source))
    joined = Counter(r["reason"] for g in everyone for r in g["records"][1:])
    strength = {r["reason"]: r["strength"] for g in everyone for r in g["records"][1:]}
    for reason, count in joined.most_common():
        element(doc, "joined", reason, n=count, strength=strength[reason])
    for name, has in (("Name", lambda g: not any(c == "name" for c, _ in g["issues"])),
                      ("Company", lambda g: g["company"]), ("Position", lambda g: g["position"]),
                      ("Email address", lambda g: g["emails"]), ("Phone number", lambda g: g["phones"]),
                      ("Postal address", lambda g: g["addresses"]), ("Birthday", lambda g: g["birthday"]),
                      ("LinkedIn profile", lambda g: g["url"]), ("Messages exchanged", exchanged)):
        count = sum(bool(has(g)) for g in everyone)
        element(doc, "field", name, n=count, percent=round(100 * count / len(everyone)) if everyone else 0)
    issues = data.issues()
    for code, text in ISSUES.items():
        if issues[code]:
            element(doc, "issue", text, code=code, n=issues[code])
    return doc


def answer(rest: str, query: Dict[str, str]) -> ET.Element:
    """GET /people, /people/dataset and /people/ID on the service."""
    return people_xml(query) if not rest else dataset_xml() if rest == "dataset" else \
        person_xml(rest, [c for c in query.get("worked", "").split(",") if c.strip()])


def asked_decision(body: bytes) -> ET.Element:
    """POST /people: {left, right, verdict}, or {id, company, verdict}: whether they ever worked there."""
    ask = message.parse(body)
    if all(isinstance(ask.get(k), str) for k in ("id", "company", "verdict")):
        say_worked(ask["id"], ask["company"], ask["verdict"])
        return person_xml(ask["id"])
    if not all(isinstance(ask.get(k), str) for k in ("left", "right", "verdict")):
        raise Refused("A decision is {left, right, verdict} or {id, company, verdict}.")
    decide(ask["left"], ask["right"], ask["verdict"])
    return person_xml(ask["left"])


# ── commands ─────────────────────────────────────────────────────────────────

COLUMNS = ("id", "name", "nickname", "company", "position", "emails", "phones", "addresses", "birthday", "groups", "url",
           "connected", "messages", "last_message", "sources", "match", "issues", "note")


def as_csv(found: List[dict]) -> str:
    def cell(g: dict, column: str) -> str:
        if column in ("emails", "phones", "addresses"):
            value = "; ".join(x["value"] for x in g[column])
        elif column == "sources":
            value = "; ".join(dict.fromkeys(SOURCES[r["source"]] for r in g["records"]))
        else:
            value = {"messages": str(exchanged(g) or ""), "last_message": last(g), "groups": "; ".join(g["groups"]),
                     "issues": "; ".join(c for c, _ in g["issues"])}.get(column) or g.get(column) or ""
            value = value if isinstance(value, str) else ""
        return "'" + value if value[:1] in ("=", "@") else value     # this is other people's text: no formulas

    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(COLUMNS)
    writer.writerows([cell(g, c) for c in COLUMNS] for g in found)
    return out.getvalue()


def private(path: Path, data: bytes) -> None:
    """Write a file only you can read."""
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as f:
        os.fchmod(f.fileno(), 0o600)
        f.write(data)


def status_text(data: People) -> str:
    if not data.all:
        return ("No one here yet. On LinkedIn: Settings, Data privacy, Get a copy of your data, Connections.\n"
                "Export your contacts as vCard. Then: singine people import FOLDER")
    n = data.counts()
    lines = [f"{len(data.all):6} people, from {data.records['linkedin']} LinkedIn connections and "
             f"{data.records['contacts']} contact cards",
             f"{n['both']:6} are in both", f"{n['phone']:6} have a phone number, {n['email']} an email address"]
    found = data.issues()
    lines += ["", "To look at (singine people find --issue CODE)"]
    lines += [f"{found[code]:6} {code:12} {text}" for code, text in ISSUES.items() if found[code]]
    return "\n".join(lines)


def person_text(g: dict, data: People) -> str:
    def line(name: str, x: dict) -> str:
        about = ", ".join(a for a in (x["label"], *x["sources"]) if a)
        doubt = {"country": "country worked out", "number": "incomplete", "address": "not well formed"}.get(x["doubt"])
        return f"{name:9} {x['value']}  ({about}{'; ' + doubt if doubt else ''})"

    lines = [g["name"] + (f" “{g['nickname']}”" if g["nickname"] else ""),
             " at ".join(x for x in (g["position"], g["company"]) if x)]
    lines += [line("Phone", x) for x in g["phones"]] + [line("Email", x) for x in g["emails"]]
    lines += [line("Address", x) for x in g["addresses"]] + [line("Link", x) for x in g["urls"]]
    if g["url"]:
        lines.append(f"{'LinkedIn':9} {g['url']}, connected {g['connected']}")
    if g["birthday"]:
        lines.append(f"{'Birthday':9} {g['birthday']}")
    if exchanged(g):
        lines.append(f"{'Messages':9} {g['activity']['sent']} sent, {g['activity']['received']} received, last {last(g)}")
    for r in g["records"]:
        lines.append(f"{'Record':9} {r['key']}  {SOURCES[r['source']]}: {r['name'] or '(no name)'}"
                     + (f" [{r['strength']}] {r['reason']}" if r.get("strength") else ""))
    for x in g["possible"]:
        lines += [f"Could be {data.all[x['other']]['name']}: {x['reason']}",
                  f"  singine people same {x['left']} {x['right']}   (or: different)"]
    return "\n".join(x for x in lines if x)


def cmd_people(args: argparse.Namespace) -> int:
    what = args.people_command
    try:
        if what == "import":
            for source, r in take_in([Path(f).expanduser() for f in args.files]).items():
                print(f"{SOURCES[source]}: {r['records']} records, {r['new']} new, {r['gone']} gone, "
                      f"{r['skipped']} empty ones left out")
            print()
        if what in ("import", "status"):
            print(status_text(people()))
        elif what in ("find", "export"):
            query = {"q": " ".join(args.words), **{k: getattr(args, k) for k in
                     ("company", "position", "since", "until", "show", "sort", "issue", "worked", "never")}}
            if what == "export":
                path = Path(args.file).expanduser()
                if path.suffix.lower() not in (".csv", ".xml"):
                    raise Refused("Name a .csv or .xml file.")
                found = finding(asked(query))
                doc = people_xml(query, everyone=True) if path.suffix.lower() == ".xml" else None
                private(path, as_csv(found).encode("utf-8-sig") if doc is None else
                        ET.tostring(doc, encoding="utf-8", xml_declaration=True) + b"\n")
                print(f"{len(found)} people in {path}, readable by you only")
                return 0
            if args.xml:
                sys.stdout.buffer.write(ET.tostring(people_xml(query, everyone=True), encoding="utf-8") + b"\n")
                return 0
            found = finding(asked(query))
            for g in found[:args.limit]:
                marks = [m for m, yes in (("email", g["emails"]), ("phone", g["phones"]), ("check", shown(g, "check")),
                                          (f"{exchanged(g)} messages", exchanged(g))) if yes]
                print(f"{g['id']}  {g['name']}" + (f"  [{', '.join(marks)}]" if marks else ""))
                there = {NOW: "there now", BEFORE: "used to be there", UNKNOWN: "perhaps still there"}.get(
                    worked(g, args.worked)[0] if args.worked else "", "")
                about = " | ".join(x for x in (there, g["position"], g["company"], g["connected"]) if x)
                if about:
                    print(" " * 18 + about)
            print(f"{len(found)} found" + (f", the first {args.limit} shown (--limit N)" if len(found) > args.limit else ""))
        elif what == "show":
            print(person_text(people().get(args.id), people()))
        elif what == "dataset":
            sys.stdout.buffer.write(ET.tostring(dataset_xml(), encoding="utf-8") + b"\n")
        elif what == "worked":
            for key in args.ids:
                say_worked(key, args.company, "no" if args.no else "yes")
                g = people().get(key)
                print(f"{g['id']}  {g['name']}: {'never worked' if args.no else 'works or worked'} at {args.company}")
        elif what in VERDICTS:
            decide(args.left, args.right, what)
            print(person_text(people().get(args.left), people()))
    except (Refused, KeyError, OSError, sqlite3.Error, zipfile.BadZipFile) as exc:
        print(f"singine: {exc.args[0] if isinstance(exc, KeyError) else exc}", file=sys.stderr)
        return 1
    return 0


def add_people_parser(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("people", aliases=["linkedin"],
                       help="The master dataset of your contacts and LinkedIn connections")
    commands = p.add_subparsers(dest="people_command", required=True)
    c = commands.add_parser("import", help="Read LinkedIn's data export and your contacts (vCard); either or both")
    c.add_argument("files", nargs="+", metavar="PATH", help="a folder, LinkedIn's ZIP, Connections.csv, or a .vcf file")
    commands.add_parser("status", help="How many people, and what to look at")
    find = commands.add_parser("find", help="Find people by name, company, position, email, group or note")
    export = commands.add_parser("export", help="Write people, with all details, to a .csv or .xml file")
    export.add_argument("file", metavar="FILE")
    for c in (find, export):
        c.add_argument("words", nargs="*", metavar="WORD")
        c.add_argument("--company", default="")
        c.add_argument("--position", default="")
        c.add_argument("--worked", default="", metavar="COMPANY", help="works there, or used to")
        c.add_argument("--never", default="", metavar="COMPANY", help="the others: no sign that they ever worked there")
        c.add_argument("--since", default="", metavar="DATE", help="connected since: 2024, 2024-06 or 2024-06-01")
        c.add_argument("--until", default="", metavar="DATE", help="connected up to and including")
        c.add_argument("--show", choices=SHOW, default="all",
                       help="both = on LinkedIn and in your contacts; check = matches to look at")
        c.add_argument("--issue", choices=list(ISSUES), default="", help="only people with this issue")
        c.add_argument("--sort", choices=SORTS, default="name",
                       help="latest connection, oldest connection, most messages, or latest message (touch) first")
    find.add_argument("--limit", type=int, default=PAGE)
    find.add_argument("--xml", action="store_true", help="everyone found, with all details, for silkpage render")
    commands.add_parser("dataset", help="The dataset described, as XML: sources, completeness, issues")
    c = commands.add_parser("show", help="One person, with all details and where they came from")
    c.add_argument("id")
    c = commands.add_parser("worked", help="Say who works or worked at a company, or never did")
    c.add_argument("company", metavar="COMPANY")
    c.add_argument("ids", nargs="+", metavar="ID")
    c.add_argument("--no", action="store_true", help="they never worked there")
    for verdict, text in (("same", "Two records are the same person"), ("different", "They are different people")):
        c = commands.add_parser(verdict, help=text)
        c.add_argument("left", metavar="ID")
        c.add_argument("right", metavar="ID")
    p.set_defaults(func=cmd_people)
