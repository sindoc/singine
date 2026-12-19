"""Read contact cards: vCard 2.1 to 4.0, as Apple Contacts and Google Contacts export them."""

from __future__ import annotations

import hashlib
import quopri
import re
from collections import defaultdict
from typing import Dict, Iterable, List, Tuple

from .message import Refused


def digest(*parts: str) -> str:
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:16]


def blank(**fields) -> dict:
    """A record of one source: a contact card or a LinkedIn connection."""
    return {"key": "", "kind": "person", "name": "", "nickname": "", "company": "", "position": "", "url": "",
            "connected": "", "birthday": "", "note": "", "groups": [], "emails": [], "phones": [], "addresses": [],
            "urls": [], **fields}


def _unescape(value: str) -> str:
    return re.sub(r"\\(.)", lambda m: "\n" if m.group(1) in "nN" else m.group(1), value).strip()


def _split(value: str) -> List[str]:
    return [_unescape(v) for v in re.split(r"(?<!\\);", value)]


def _lines(text: str) -> Iterable[Tuple[str, str, Dict[str, List[str]], str]]:
    """(group, property, parameters, value) of each vCard line, unfolded and decoded."""
    text = re.sub(r"\r\n?", "\n", text)
    text = re.sub(r"\n[ \t]", "", text)
    lines = iter(text.split("\n"))
    for line in lines:
        head, colon, value = re.match(r'((?:"[^"]*"|[^":])*)(:?)(.*)', line).groups()
        if not colon:
            continue
        first, *rest = re.findall(r'(?:"[^"]*"|[^;"])+', head) or [""]
        group, _, prop = first.rpartition(".")
        parameters = defaultdict(list)
        for p in rest:
            name, equals, v = p.partition("=")
            parameters[name.upper() if equals else "TYPE"] += (v if equals else name).replace('"', "").split(",")
        encoding = {e.upper() for e in parameters["ENCODING"] + parameters["TYPE"]}
        if "QUOTED-PRINTABLE" in encoding:              # vCard 2.1
            while value.endswith("="):
                value = value[:-1] + next(lines, "")
            charset = (parameters["CHARSET"] or ["utf-8"])[0]
            try:
                value = quopri.decodestring(value.encode()).decode(charset, "replace")
            except LookupError:
                value = quopri.decodestring(value.encode()).decode("utf-8", "replace")
        yield group, prop.upper(), parameters, value


def read_cards(data: bytes) -> Tuple[List[dict], int]:
    """(contacts, cards with nothing on them) of a vCard file, version 2.1 to 4.0."""
    found, skipped = {}, 0
    card, labels, uid = None, {}, ""
    kinds = {"EMAIL": "emails", "TEL": "phones", "ADR": "addresses", "URL": "urls", "X-SOCIALPROFILE": "urls"}
    try:
        text = data.decode("utf-16" if data[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("latin-1")
    if not re.search(r"^BEGIN:VCARD", text, re.M | re.I):
        raise Refused("This is not a vCard file: there is no BEGIN:VCARD in it.")
    for group, prop, parameters, value in _lines(text):
        if prop == "BEGIN" and value.strip().upper() == "VCARD":
            card, labels, uid, parts = blank(), {}, "", []
        elif card is None:
            continue
        elif prop == "END":
            card["name"] = card["name"] or " ".join(parts)
            for kind in ("emails", "phones", "addresses", "urls"):
                for item in card[kind]:
                    item["label"] = labels.get(item.pop("group"), item["label"])
            if not card["name"] and card["company"]:
                card["kind"] = "organisation"
            first = [x["value"] for x in card["emails"] + card["phones"]][:1]
            if not (card["name"] or card["company"] or first):
                skipped += 1
            else:
                card["key"] = digest("card", uid or "|".join([card["name"] or card["company"], *first]))
                twin = found.setdefault(card["key"], card)
                for kind in ("emails", "phones", "addresses", "urls") if twin is not card else ():
                    twin[kind] += [x for x in card[kind] if x["value"] not in {t["value"] for t in twin[kind]}]
            card = None
        elif prop == "FN":
            card["name"] = " ".join(_unescape(value).split())
        elif prop == "N":                               # family; given; middle
            parts = [p for p in ((_split(value) + ["", "", ""])[i] for i in (1, 2, 0)) if p]
        elif prop == "ORG":
            card["company"] = _split(value)[0]
        elif prop == "TITLE":
            card["position"] = _unescape(value)
        elif prop == "BDAY":
            card["birthday"] = re.sub(r"^(\d{4}|--)-?(\d\d)-?(\d\d).*", r"\1-\2-\3", _unescape(value)).replace("---", "--")
        elif prop == "NICKNAME":
            card["nickname"] = _unescape(value)
        elif prop == "CATEGORIES":                      # Google's groups, without those an import leaves
            card["groups"] = [c.strip() for c in value.split(",") if c.strip() and not re.match(
                r"(myContacts$|Imported )", c.strip())]
        elif prop == "NOTE":                            # nor what old phones and Facebook wrote there
            note = re.sub(r"<HTCData>.*?</HTCData>", "", _unescape(value), flags=re.S)
            card["note"] = "\n".join(x for x in note.split("\n") if not re.match(r"Photo: https?:", x)).strip()
        elif prop == "UID":
            uid = value.strip()
        elif prop == "X-ABSHOWAS":
            card["kind"] = "organisation" if value.strip().upper() == "COMPANY" else card["kind"]
        elif prop == "X-ABLABEL":
            labels[group] = re.sub(r"^_\$!<|>!\$_$", "", _unescape(value))
        elif prop in kinds:
            if prop == "ADR":
                value = ", ".join(" ".join(p.split()) for p in _split(value) if p)
            else:
                value = re.sub(r"^(tel|mailto):", "", _unescape(value), flags=re.I)
            types = [t.lower() for t in parameters["TYPE"]]
            label = next((t for t in types if t in ("home", "work", "cell", "mobile", "main", "fax")), "")
            if value and value not in {x["value"] for x in card[kinds[prop]]}:
                card[kinds[prop]].append({"label": label, "value": value, "group": group or None})
    return list(found.values()), skipped
