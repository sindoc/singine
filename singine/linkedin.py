"""Read LinkedIn's copy of your data: your connections, and how often you were in touch.

LinkedIn has no API that lists your connections, so this reads the files it gives
you on request (Settings, Data privacy, Get a copy of your data). people.py makes
the master dataset of them. Of your messages, only who and when is used: the text
is never stored.
"""

from __future__ import annotations

import csv
import io
import re
import unicodedata
import urllib.parse
from collections import Counter, defaultdict
from datetime import datetime
from typing import Dict, Iterable, List, Tuple

from .message import Refused
from .vcard import blank, digest

# the files of the export that say how you are in touch
ACTIVITY = ("messages.csv", "invitations.csv", "endorsement_given_info.csv", "endorsement_received_info.csv")


def profile(url: str) -> str:
    """The part of a LinkedIn profile link that identifies the member."""
    found = re.search(r"linkedin\.com/in/([^/?#\s]+)", urllib.parse.unquote(url or ""), re.I)
    return unicodedata.normalize("NFC", found.group(1)).lower() if found else ""


def day(text: str) -> str:
    """'05 Dec 2023' -> '2023-12-05'; a form not seen before stays as it is."""
    for form in ("%d %b %Y", "%Y-%m-%d", "%m/%d/%y", "%b %d, %Y"):
        try:
            return datetime.strptime(text.strip(), form).strftime("%Y-%m-%d")
        except ValueError:
            pass
    return text.strip()


def read_connections(data: bytes) -> Tuple[List[dict], int]:
    """(connections, rows without a name) of Connections.csv; LinkedIn puts notes above the header."""
    text = data.decode("utf-8-sig", "replace")
    start = re.search(r'^"?First Name"?,', text, re.M)
    if not start:
        raise Refused("This is not LinkedIn's Connections.csv: there is no line that starts with “First Name”.")
    found, skipped = {}, 0
    for row in csv.DictReader(io.StringIO(text[start.start():])):
        row = {(k or "").strip(): v.strip() for k, v in row.items() if isinstance(v, str)}
        name = " ".join(f"{row.get('First Name', '')} {row.get('Last Name', '')}".split())
        if not name:                                    # members who closed their account
            skipped += 1
            continue
        url, email = row.get("URL", ""), row.get("Email Address", "")
        key = digest("linkedin", profile(url) or url or f"{name}|{row.get('Connected On', '')}")
        found[key] = blank(key=key, name=name, company=row.get("Company", ""), position=row.get("Position", ""),
                           url=url, connected=day(row.get("Connected On", "")),
                           emails=[{"label": "LinkedIn", "value": email}] if email else [])
    return list(found.values()), skipped


def rows(data: bytes) -> Iterable[Dict[str, str]]:
    return csv.DictReader(io.StringIO(data.decode("utf-8-sig", "replace"), newline=""))


def iso(text: str) -> str:
    """The day of '2026-06-09 17:06:38 UTC', '2026/06/09 …' or '6/9/26, 5:06 PM'."""
    found = re.match(r"(\d{4})[-/](\d\d)[-/](\d\d)", text or "")
    return "-".join(found.groups()) if found else day((text or "").partition(",")[0])


def read_activity(files: Dict[str, bytes]) -> Dict[str, dict]:
    """{profile: how you were in touch} from the export's files, named in lower case."""
    found = defaultdict(lambda: {"sent": 0, "received": 0, "last": "", "endorsed": 0, "endorsements": 0, "invited": ""})
    messages = [(profile(r.get("SENDER PROFILE URL", "")), [profile(u) for u in
                 (r.get("RECIPIENT PROFILE URLS") or "").split(",")], iso(r.get("DATE", "")))
                for r in rows(files.get("messages.csv", b""))]
    parties = Counter(p for sender, to, _ in messages for p in {sender, *to} if p)
    me = parties.most_common(1)[0][0] if parties else ""        # you are in every conversation
    for sender, to, when in messages:
        for other in {sender, *to} - {me, ""}:
            if me not in (sender, *to) or sender not in (me, other):
                continue                                # between others, in a group
            found[other]["sent" if sender == me else "received"] += 1
            found[other]["last"] = max(found[other]["last"], when)
    for r in rows(files.get("invitations.csv", b"")):
        outgoing = r.get("Direction") == "OUTGOING"
        who = profile(r.get("inviteeProfileUrl" if outgoing else "inviterProfileUrl") or "")
        if who:
            found[who]["invited"] = "by you" if outgoing else "by them"
    for name, column, count in (("endorsement_given_info.csv", "Endorsee Public Url", "endorsed"),
                                ("endorsement_received_info.csv", "Endorser Public Url", "endorsements")):
        for r in rows(files.get(name, b"")):
            link = r.get(column) or ""
            who = profile(link if "linkedin.com" in link else "linkedin.com/in/" + link)
            if who:
                found[who][count] += 1
    return dict(found)
