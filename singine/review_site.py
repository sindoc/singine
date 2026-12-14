"""singine.review_site - review every file in Dropbox /00-RAW on a silkpage site, one at a time.

    singine dropbox sync                 # catalog /00-RAW (read-only connector)
    singine review build                 # catalog -> silkpage source (layout.xml + <webpage>s) -> site
    singine review serve                 # http://127.0.0.1:8766/ : decide keep / delete / skip
    singine review plan                  # decisions -> plan.tsv (move into target folders, delete)
    singine review apply                 # dry run: what would happen
    singine review apply --yes           # carry it out with the *silkpage* Dropbox app (write access)
    singine review status

Source (silkpage, DocBook-derived), written by `build` to ~/.singine/review/src:

    layout.xml                  site title, API base, filing targets (config param="target"), toc of queues
    index.xml                   overview <webpage>
    queues/<queue>-NNN.xml      one <webpage> per queue of at most --page-size files; each file is a
                                db:section[@role='review-item'] with its content (db:mediaobject …)
                                and a <sidebar role="item-metadata"> holding its metadata

`silkpage site src site` turns that into static HTML/CSS/JS in ~/.singine/review/site.

Ledgers (append-only TSV, last line per key wins), in $SINGINE_REVIEW_HOME (~/.singine/review):

    items.tsv       the files under review (rewritten by build)
    decisions.tsv   decided_utc uuid decision target         (written by serve)
    plan.tsv        action uuid from_path to_path …           (written by plan)
    applied.tsv     applied_utc uuid action from to status    (written by apply)
    targets.tsv     key path       filing targets shown as hotkeys (edit freely)
    filing.tsv      pattern folder suggestions for documents, e.g. *statement*.pdf  Documents/Finance

The read-only connector does all reading. Only `apply --yes` writes, through the separate
silkpage app (`singine dropbox login --profile silkpage --write`), and only moves files from
/00-RAW into a target folder or deletes files in /00-RAW — after checking each file is
byte-for-byte the one you reviewed.
"""

from __future__ import annotations

import argparse
import fnmatch
import importlib
import mimetypes
import os
import posixpath
import shutil
import subprocess
import sys
import urllib.parse
import xml.etree.ElementTree as ET
from collections import defaultdict
from datetime import datetime, timezone
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Dict, Iterable, List, Tuple

from . import photo_raw
from .dropbox_bridge import (ConnectorUnavailable, connector, dropbox_errors, open_catalog, open_client,
                             open_writer, raw_root)
from .photo_triage import append_tsv, latest, note, now_utc, read_tsv, write_tsv

HOME = Path(os.environ.get("SINGINE_REVIEW_HOME", Path.home() / ".singine" / "review"))
SILKPAGE_HOME = Path(os.environ.get("SILKPAGE_HOME", Path.home() / "ws" / "silkpage" / "main" / "silkpage"))

DB = "http://docbook.org/ns/docbook"
XLINK = "http://www.w3.org/1999/xlink"
XML_ID = "{http://www.w3.org/XML/1998/namespace}id"
ET.register_namespace("db", DB)
ET.register_namespace("xlink", XLINK)

ITEM_COLS = ["uuid", "queue", "rel_path", "path", "name", "kind", "origin", "bytes", "content_hash",
             "taken_utc", "modified_utc", "suggest", "target", "reason"]
DECISION_COLS = ["decided_utc", "uuid", "decision", "target"]
PLAN_COLS = ["action", "uuid", "from_path", "to_path", "bytes", "content_hash", "reason"]
APPLIED_COLS = ["applied_utc", "uuid", "action", "from_path", "to_path", "status", "detail"]
DECISIONS = ("keep", "delete", "skip")

DEFAULT_TARGETS = [("1", "Photos"), ("2", "Documents/Admin"), ("3", "Documents/Finance"),
                   ("4", "Documents/Work"), ("5", "Documents/Teaching"), ("6", "Documents/Projects"),
                   ("7", "Mail"), ("8", "Archive")]

# Which queue a kind goes to, in review order.
QUEUES = [("photos", "Photos & videos", ("photo", "video")),
          ("documents", "Documents", ("document",)),
          ("audio", "Audio", ("audio",)),
          ("email", "Email", ("email",)),
          ("other", "Archives & other files", ("archive", "sidecar", "other"))]

TEXT_EXT = {"txt", "md", "markdown", "csv", "tsv", "json", "xml", "html", "htm", "url", "log", "yml", "yaml",
            "ini", "cfg", "conf", "srt", "vtt", "py", "js", "ts", "sh", "el", "clj", "sql", "rnc", "sng",
            "eml", "ics", "vcf", "tex", "rst", "org"}
PREVIEW_EXT = {"doc", "docx", "docm", "ppt", "pptx", "pps", "ppsx", "odt", "odp", "rtf", "ai", "eps",
               "xls", "xlsx", "xlsm", "ods", "pages", "numbers", "key"}
UNSAFE_INLINE = {"html", "htm", "svg", "xml", "xhtml", "js", "mjs"}  # never rendered in our origin


def home_file(name: str) -> Path:
    return HOME / name


def ext_of(name: str) -> str:
    return posixpath.splitext(name)[1].lower().lstrip(".")


# ── configuration files the user edits ──────────────────────────────────────

def load_targets() -> List[Tuple[str, str]]:
    path = home_file("targets.tsv")
    if not path.exists():
        append_tsv(path, ["key", "path"], ({"key": k, "path": p} for k, p in DEFAULT_TARGETS))
    rows = [(r["key"], r["path"].strip("/")) for r in read_tsv(path) if r.get("key") and r.get("path")]
    return rows or DEFAULT_TARGETS


def load_filing() -> List[Tuple[str, str]]:
    return [(r["pattern"], r["folder"].strip("/")) for r in read_tsv(home_file("filing.tsv"))
            if r.get("pattern") and r.get("folder")]


def target_allowed(target: str, targets: Iterable[Tuple[str, str]]) -> bool:
    if not target:
        return True
    parts = target.strip("/").split("/")
    if any(p in ("", ".", "..") for p in parts):
        return False
    t = target.strip("/").lower()
    return any(t == p.lower() or t.startswith(p.lower() + "/") for _, p in targets)


# ── build: catalog -> items -> silkpage source -> site ──────────────────────

def _taken(e: Dict) -> str:
    return photo_raw.taken_from_name(str(e["name"])) or str(e.get("client_modified") or e.get("server_modified") or "")


def _photo_target(taken: str) -> str:
    return f"Photos/{taken[:4]}/{taken[5:7]}" if len(taken) >= 7 else "Photos/undated"


def review_items(entries: List[Dict], filing: List[Tuple[str, str]], root: str) -> List[Dict[str, object]]:
    """Every file worth a decision, with a suggestion. Sidecars that belong to a media file are
    left out: they follow their photo in the plan."""
    media = {str(e["rel_path"]).lower() for e in entries if e["kind"] in ("photo", "video")}

    def has_parent(rel: str) -> bool:
        low = rel.lower()
        stems = [low[: -len(sfx)] for sfx in (".supplemental-metadata.json", ".json") if low.endswith(sfx)]
        base = posixpath.splitext(low)[0]
        return any(s in media for s in stems) or any(base + x in media for x in (".heic", ".jpg", ".jpeg", ".mov", ".png"))

    files = [e for e in entries if not (e["kind"] == "sidecar" and has_parent(str(e["rel_path"])))]

    # Identical copies: suggest keeping the earliest-dated, shortest-path one.
    twins: Dict[str, List[Dict]] = defaultdict(list)
    for e in files:
        if e.get("content_hash"):
            twins[str(e["content_hash"])].append(e)
    keeper = {h: min(g, key=lambda e: (_taken(e), len(str(e["rel_path"])), str(e["rel_path"])))["rel_path"]
              for h, g in twins.items() if len(g) > 1}

    queue_of = {k: q for q, _, kinds in QUEUES for k in kinds}
    rows = []
    for e in files:
        taken, rel, name = _taken(e), str(e["rel_path"]), str(e["name"])
        h = str(e.get("content_hash") or "")
        suggest, target, reason = "", "", ""
        if h in keeper and keeper[h] != rel:
            suggest, reason = "delete", f"identical to {keeper[h]}"
        elif not e.get("size"):
            suggest, reason = "delete", "empty file"
        elif e["kind"] in ("photo", "video"):
            suggest, target, reason = "keep", _photo_target(taken), "photos are filed by capture month"
        else:
            rule = next(((p, f) for p, f in filing if fnmatch.fnmatch(name.lower(), p.lower())), None)
            if rule:
                suggest, target, reason = "keep", rule[1], f"filing rule {rule[0]}"
        rows.append({
            "uuid": photo_raw.raw_uuid(str(e["id"])), "queue": queue_of.get(str(e["kind"]), "other"),
            "rel_path": rel, "path": f"{root}/{rel}", "name": name, "kind": e["kind"], "origin": e["origin"],
            "bytes": e.get("size") or 0, "content_hash": h, "taken_utc": taken,
            "modified_utc": e.get("server_modified") or "", "suggest": suggest, "target": target,
            "reason": reason,
        })
    order = {q: i for i, (q, _, _) in enumerate(QUEUES)}
    rows.sort(key=lambda r: (order.get(str(r["queue"]), 99), str(r["taken_utc"]), str(r["rel_path"]).lower()))
    return rows


def _el(parent, tag: str, text: str | None = None, **attrs) -> ET.Element:
    ns_tag = f"{{{DB}}}{tag[3:]}" if tag.startswith("db:") else tag
    el = ET.SubElement(parent, ns_tag, {k: str(v) for k, v in attrs.items()})
    if text is not None:
        el.text = str(text)
    return el


def _human(n: float) -> str:
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def content_element(section: ET.Element, item: Dict, api: str) -> None:
    uid, name, kind, ext = item["uuid"], str(item["name"]), item["kind"], ext_of(str(item["name"]))
    content = f"{api}content/{uid}"
    if kind == "photo":
        mo = _el(section, "db:mediaobject", role="image")
        io = _el(mo, "db:imageobject")
        _el(io, "db:imagedata", fileref=f"{api}thumb/{uid}?size=w2048h1536", format="JPEG")
        _el(_el(mo, "db:imageobject", role="original"), "db:imagedata", fileref=content)
    elif kind == "video":
        mo = _el(section, "db:mediaobject", role="video")
        _el(_el(mo, "db:videoobject"), "db:videodata", fileref=content)
        _el(_el(mo, "db:imageobject", role="poster"), "db:imagedata", fileref=f"{api}thumb/{uid}?size=w1024h768")
    elif kind == "audio":
        mo = _el(section, "db:mediaobject", role="audio")
        _el(_el(mo, "db:audioobject"), "db:audiodata", fileref=content)
    elif ext == "pdf" or ext in PREVIEW_EXT:
        mo = _el(section, "db:mediaobject", role="document")
        href = content if ext == "pdf" else f"{api}preview/{uid}"
        _el(_el(mo, "db:textobject"), "db:phrase", "document", **{f"{{{XLINK}}}href": href})
    elif ext in TEXT_EXT or kind == "email":
        _el(section, "db:programlisting", role="text", **{f"{{{XLINK}}}href": f"{api}text/{uid}"})
    else:
        p = _el(section, "db:para", "No preview for this kind of file. ", role="no-preview")
        _el(p, "db:link", "Open or download it", **{f"{{{XLINK}}}href": content})


def item_section(page: ET.Element, item: Dict, dup_paths: List[str], api: str) -> None:
    s = _el(page, "db:section", role="review-item", condition=item["kind"])
    s.set(XML_ID, str(item["uuid"]))
    _el(s, "db:title", item["name"])
    content_element(s, item, api)

    side = _el(s, "sidebar", role="item-metadata")
    _el(side, "db:title", "Metadata")
    vl = _el(side, "db:variablelist")

    def entry(role: str, term: str, value: str, inline: str | None = None):
        ve = _el(vl, "db:varlistentry", role=role)
        _el(ve, "db:term", term)
        para = _el(_el(ve, "db:listitem"), "db:para")
        if inline:
            _el(para, inline, value)
        else:
            para.text = value

    entry("path", "Path", str(item["path"]), "db:filename")
    entry("size", "Size", _human(float(item["bytes"] or 0)))
    entry("kind", "Kind", f"{item['kind']} (.{ext_of(str(item['name'])) or '—'})")
    entry("origin", "Origin", str(item["origin"]))
    entry("taken", "Date", str(item["taken_utc"]), "db:date")
    entry("modified", "In Dropbox since", str(item["modified_utc"]), "db:date")
    entry("hash", "Content hash", str(item["content_hash"])[:16] + "…", "db:code")
    if dup_paths:
        il = _el(side, "db:itemizedlist", role="duplicates")
        for p in dup_paths:
            _el(_el(_el(il, "db:listitem"), "db:para"), "db:filename", p)
    sug = _el(side, "db:para", role="suggestion")
    _el(sug, "db:phrase", item["suggest"] or "none", role="decision")
    _el(sug, "db:filename", item["target"], role="target")
    if item["reason"]:
        _el(sug, "db:phrase", item["reason"], role="reason")


def webpage(page_id: str, title: str, summary: str) -> ET.Element:
    root = ET.Element("webpage", {"id": page_id, "role": "file-review"})
    head = _el(root, "head")
    _el(head, "title", title)
    _el(head, "summary", summary)
    _el(head, "keywords", "review, dropbox, 00-RAW, silkpage")
    return root


def write_xml(el: ET.Element, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    ET.indent(el)
    ET.ElementTree(el).write(path, encoding="UTF-8", xml_declaration=True)


def write_source(items: List[Dict], src: Path, targets: List[Tuple[str, str]], page_size: int,
                 api: str = "/api/", root: str = "/00-RAW") -> List[str]:
    """Write layout.xml, index.xml and queues/*.xml. Returns the queue page ids."""
    if src.exists():
        shutil.rmtree(src)
    by_hash: Dict[str, List[str]] = defaultdict(list)
    for it in items:
        if it["content_hash"]:
            by_hash[str(it["content_hash"])].append(str(it["path"]))

    layout = ET.Element("layout", {"role": "file-review"})
    _el(layout, "config", param="title", value=f"{root} review")
    _el(layout, "config", param="api", value=api)
    for key, path in targets:
        _el(layout, "config", param="target", value=path, altval=key)
    _el(layout, "style", src="/review.css", type="text/css")
    toc = _el(layout, "toc", page="index.xml", filename="index.html")

    page_ids = []
    for queue, label, _ in QUEUES:
        q_items = [it for it in items if it["queue"] == queue]
        for n, start in enumerate(range(0, len(q_items), page_size), 1):
            chunk = q_items[start:start + page_size]
            pid = f"{queue}-{n:03d}"
            size = sum(float(it["bytes"] or 0) for it in chunk)
            first, last = str(chunk[0]["taken_utc"])[:10], str(chunk[-1]["taken_utc"])[:10]
            page = webpage(pid, f"{label} · {start + 1}–{start + len(chunk)}",
                           f"{len(chunk)} files, {_human(size)}" + (f", {first} → {last}" if first else ""))
            for it in chunk:
                dups = [p for p in by_hash.get(str(it["content_hash"]), []) if p != it["path"]]
                item_section(page, it, dups, api)
            write_xml(page, src / "queues" / f"{pid}.xml")
            _el(toc, "tocentry", page=f"queues/{pid}.xml", dir=pid, filename="index.html")
            page_ids.append(pid)

    index = webpage("index", f"Review {root}",
                    f"{len(items)} files in {len(page_ids)} queues, {_human(sum(float(i['bytes'] or 0) for i in items))}")
    for text in (
        "Each queue shows one file at a time: its name on top, its content in the middle and its "
        "metadata in the sidebar. Decide keep, delete or skip, and the page moves on to the next file.",
        "Keep files a file into the suggested folder (or press a number to pick a target folder). "
        "Nothing changes in Dropbox until you run singine review plan and singine review apply --yes.",
    ):
        _el(index, "db:para", text)
    write_xml(index, src / "index.xml")
    write_xml(layout, src / "layout.xml")
    return page_ids


SITE_TEMPLATES = SILKPAGE_HOME / "templates" / "file-review"  # silkpage branch feat/file-review


def render(src: Path, out: Path) -> bool:
    """layout.xml + its <webpage> queues -> static HTML, with silkpage's file-review templates."""
    xsl = SITE_TEMPLATES / "site.xsl"
    if not xsl.exists() or not shutil.which("xsltproc"):
        note(f"review: needs xsltproc and {xsl} (silkpage branch feat/file-review); source is ready in {src}")
        return False
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)
    ok = subprocess.run(["xsltproc", "--stringparam", "out", str(out.resolve()), str(xsl),
                         str(src / "layout.xml")], stdout=subprocess.DEVNULL).returncode == 0
    for name in ("review.css", "review.js"):
        shutil.copy(SITE_TEMPLATES / name, out / name)
    return ok


def cmd_build(args: argparse.Namespace) -> int:
    try:
        cat, root = open_catalog(), raw_root()
    except ConnectorUnavailable as exc:
        note(f"review build: {exc}")
        return 2
    entries = [dict(r) for r in cat.files(origin=args.origin, kind=args.kind, under=args.under)]
    items = review_items(entries, load_filing(), root)
    HOME.mkdir(parents=True, exist_ok=True)
    with open(home_file("items.tsv"), "w", encoding="utf-8") as fh:
        write_tsv(items, ITEM_COLS, fh)
    pages = write_source(items, home_file("src"), load_targets(), args.page_size, root=root)
    note(f"review build: {len(items)} files in {len(pages)} queues -> {home_file('src')}")
    if args.no_render:
        return 0
    ok = render(home_file("src"), home_file("site"))
    if ok:
        note("review build: next, run `singine review serve` and open http://127.0.0.1:8766/")
    return 0 if ok else 1


# ── serve: the site + a small API on 127.0.0.1 ──────────────────────────────

def load_items() -> Dict[str, Dict[str, str]]:
    return {r["uuid"]: r for r in read_tsv(home_file("items.tsv"))}


def latest_decisions() -> Dict[str, Dict[str, str]]:
    return latest(read_tsv(home_file("decisions.tsv")))


def make_handler(site: Path, items: Dict[str, Dict[str, str]], client, targets, port: int):
    errors = dropbox_errors()
    thumbs = home_file("cache") / "thumbs"
    allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}

    class Handler(SimpleHTTPRequestHandler):
        def __init__(self, *a, **kw):
            super().__init__(*a, directory=str(site), **kw)

        def log_message(self, fmt, *a):
            pass

        def end_headers(self):
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store" if self.path.startswith("/api/") else "no-cache")
            super().end_headers()

        def _send(self, code: int, body: bytes, ctype: str = "text/plain; charset=utf-8", sandbox: bool = False):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            if sandbox:
                self.send_header("Content-Security-Policy", "sandbox")
            self.end_headers()
            self.wfile.write(body)

        def _redirect(self, url: str):
            self.send_response(302)
            self.send_header("Location", url)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _host_ok(self) -> bool:
            # DNS-rebinding guard: only answer requests addressed to this server.
            if self.headers.get("Host") in allowed_hosts:
                return True
            self._send(403, b"forbidden host")
            return False

        def do_GET(self):  # noqa: N802
            if not self._host_ok():
                return
            url = urllib.parse.urlparse(self.path)
            if not url.path.startswith("/api/"):
                return super().do_GET()
            parts = url.path[len("/api/"):].split("/", 1)
            name, uid = parts[0], urllib.parse.unquote(parts[1]) if len(parts) > 1 else ""
            if name == "decisions":
                body = "".join(f"{u}\t{r['decision']}\t{r.get('target', '')}\n"
                               for u, r in latest_decisions().items() if u in items)
                return self._send(200, body.encode())
            if name == "progress":
                decided = {u for u, r in latest_decisions().items() if r["decision"] in ("keep", "delete")}
                per: Dict[str, List[int]] = defaultdict(lambda: [0, 0])
                for u, it in items.items():
                    pid = it.get("page", "")
                    per[pid][1] += 1
                    per[pid][0] += u in decided
                return self._send(200, "".join(f"{q}\t{d}\t{t}\n" for q, (d, t) in per.items()).encode())
            item = items.get(uid)
            if not item:
                return self._send(404, b"unknown item")
            try:
                if name == "thumb":
                    size = urllib.parse.parse_qs(url.query).get("size", ["w2048h1536"])[0]
                    if size not in ("w256h256", "w480h320", "w640h480", "w960h640", "w1024h768", "w2048h1536"):
                        return self._send(400, b"bad size")
                    cached = thumbs / f"{uid}-{size}.jpg"
                    if not cached.exists():
                        data = client.thumbnail(item["rel_path"], size=size)
                        cached.parent.mkdir(parents=True, exist_ok=True)
                        cached.write_bytes(data)
                    return self._send(200, cached.read_bytes(), "image/jpeg")
                if name == "content":
                    return self._content(item)
                if name == "preview":
                    data, ctype = client.preview(item["rel_path"])
                    return self._send(200, data, ctype, sandbox="html" in ctype)
                if name == "text":
                    data = client.read_head(item["rel_path"], 256 * 1024)
                    suffix = "\n\n… (first 256 KB shown)" if int(item["bytes"] or 0) > len(data) else ""
                    return self._send(200, data.decode("utf-8", "replace").encode() + suffix.encode())
            except errors as exc:
                code = 404 if getattr(exc, "status", 0) == 409 else 502
                return self._send(code, str(exc).encode())
            return self._send(404, b"unknown endpoint")

        def _content(self, item: Dict[str, str]):
            ext, size = ext_of(item["name"]), int(item["bytes"] or 0)
            if item["kind"] in ("video", "audio") or size > 200 * 1024 * 1024:
                # Dropbox serves ranges (seeking) from a 4-hour temporary link.
                return self._redirect(client.temporary_link(item["rel_path"]))
            data = client.read_bytes(item["rel_path"])
            if ext in UNSAFE_INLINE:
                return self._send(200, data, "text/plain; charset=utf-8", sandbox=True)
            ctype = mimetypes.guess_type(item["name"])[0] or "application/octet-stream"
            return self._send(200, data, ctype)

        def do_POST(self):  # noqa: N802
            if not self._host_ok():
                return
            if self.path != "/api/decisions":
                return self._send(404, b"")
            # Cross-site guard: browsers can't send this header cross-origin without a preflight we refuse.
            if self.headers.get("X-Review") != "1":
                return self._send(403, b"missing X-Review header")
            body = self.rfile.read(int(self.headers.get("Content-Length", 0) or 0)).decode("utf-8", "replace")
            rows = []
            for line in body.splitlines():
                uid, decision, target = (line.split("\t") + ["", ""])[:3]
                if uid in items and decision in DECISIONS and target_allowed(target, targets):
                    rows.append({"decided_utc": now_utc(), "uuid": uid, "decision": decision,
                                 "target": target.strip("/") if decision == "keep" else ""})
            if not rows:
                return self._send(400, b"no valid decisions")
            append_tsv(home_file("decisions.tsv"), DECISION_COLS, rows)
            return self._send(200, f"{len(rows)}\n".encode())

    return Handler


def page_of(items: Dict[str, Dict[str, str]]) -> None:
    """Annotate items with their queue page id (from the built source's toc)."""
    for xml in sorted((home_file("src") / "queues").glob("*.xml")):
        for sec in ET.parse(xml).getroot().iter(f"{{{DB}}}section"):
            uid = sec.get(XML_ID)
            if uid in items:
                items[uid]["page"] = xml.stem


def cmd_serve(args: argparse.Namespace) -> int:
    site = home_file("site")
    if not (site / "index.html").exists():
        note("review serve: no site yet; run `singine review build`")
        return 2
    try:
        client = open_client()
    except ConnectorUnavailable as exc:
        note(f"review serve: {exc}")
        return 2
    items = load_items()
    page_of(items)
    handler = make_handler(site, items, client, load_targets(), args.port)
    server = ThreadingHTTPServer(("127.0.0.1", args.port), handler)
    note(f"review serve: {len(items)} files at http://127.0.0.1:{args.port}/  (Ctrl-C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


# ── plan: decisions -> moves / deletes ──────────────────────────────────────

def plan_rows(items: List[Dict[str, str]], decisions: Dict[str, Dict[str, str]],
              sidecars: Dict[str, str], root: str) -> Tuple[List[Dict[str, object]], Dict[str, int]]:
    """sidecars: rel_path -> content_hash of sidecar files in the catalog."""
    known = {p.lower(): p for p in sidecars}
    kept_hash = {}
    for it in items:
        d = decisions.get(it["uuid"], {})
        if d.get("decision") == "keep" and it["content_hash"]:
            kept_hash.setdefault(it["content_hash"], it["path"])

    used: set = set()
    rows: List[Dict[str, object]] = []
    counts = defaultdict(int)

    def dest(folder: str, name: str, uid: str) -> str:
        to = f"/{folder}/{name}"
        if to.lower() in used:
            stem, ext = posixpath.splitext(name)
            to = f"/{folder}/{stem}-{uid[-6:]}{ext}"
        used.add(to.lower())
        return to

    for it in items:
        d = decisions.get(it["uuid"], {})
        decision, target = d.get("decision", ""), d.get("target", "")
        if decision == "keep" and target:
            action, to, reason = "move", dest(target, it["name"], it["uuid"]), "kept"
        elif decision == "keep":
            counts["kept in place"] += 1
            continue
        elif decision == "delete":
            action, to, reason = "delete", "", "rejected"
        elif not decision and it["content_hash"] in kept_hash and kept_hash[it["content_hash"]] != it["path"]:
            action, to, reason = "delete", "", f"identical to kept {kept_hash[it['content_hash']]}"
        else:
            counts["skipped" if decision == "skip" else "undecided"] += 1
            continue
        counts[action] += 1
        rows.append({"action": action, "uuid": it["uuid"], "from_path": it["path"], "to_path": to,
                     "bytes": it["bytes"], "content_hash": it["content_hash"], "reason": reason})
        for side in photo_raw.sidecars_of(it["rel_path"], known):
            side_to = posixpath.join(posixpath.dirname(to), posixpath.basename(side)) if action == "move" else ""
            rows.append({"action": action, "uuid": it["uuid"], "from_path": f"{root}/{side}", "to_path": side_to,
                         "bytes": "", "content_hash": sidecars[side], "reason": "sidecar"})
    return rows, dict(counts)


def cmd_plan(args: argparse.Namespace) -> int:
    items = list(read_tsv(home_file("items.tsv")))
    if not items:
        note("review plan: nothing built yet; run `singine review build`")
        return 2
    try:
        cat, root = open_catalog(), raw_root()
        sidecars = {r["rel_path"]: r["content_hash"] for r in cat.files(kind="sidecar")}
    except ConnectorUnavailable:
        root, sidecars = items[0]["path"].rsplit("/" + items[0]["rel_path"], 1)[0], {}
    rows, counts = plan_rows(items, latest_decisions(), sidecars, root)
    out = args.output or str(home_file("plan.tsv"))
    if out == "-":
        write_tsv(rows, PLAN_COLS, sys.stdout)
    else:
        with open(out, "w", encoding="utf-8") as fh:
            write_tsv(rows, PLAN_COLS, fh)
    freed = sum(float(r["bytes"] or 0) for r in rows if r["action"] == "delete")
    note("review plan: " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items()))
         + f"; {_human(freed)} would be deleted -> {out}. Nothing has been changed in Dropbox.")
    return 0


# ── apply: carry out the plan with the silkpage app ─────────────────────────

def done_rows() -> set:
    return {(r["action"], r["from_path"].lower()) for r in read_tsv(home_file("applied.tsv")) if r["status"] == "ok"}


def cmd_apply(args: argparse.Namespace) -> int:
    plan = [r for r in read_tsv(args.plan or home_file("plan.tsv"))]
    done = done_rows()
    todo = [r for r in plan if (r["action"], r["from_path"].lower()) not in done]
    moves = sum(r["action"] == "move" for r in todo)
    deletes = sum(r["action"] == "delete" for r in todo)
    note(f"review apply: {moves} moves, {deletes} deletes to do ({len(plan) - len(todo)} already applied)")
    if not args.yes:
        write_tsv(todo[:args.show], PLAN_COLS, sys.stdout)
        note("review apply: dry run. Add --yes to carry this out with the silkpage Dropbox app.")
        return 0
    if not todo:
        return 0
    try:
        root = raw_root()
        writer = open_writer([root], ["/" + p for _, p in load_targets()], profile=args.profile)
    except ConnectorUnavailable as exc:
        note(f"review apply: {exc}")
        return 2
    refused = importlib.import_module("dropbox_connector.writer").WriteRefused
    errors = dropbox_errors()
    status = defaultdict(int)
    for n, r in enumerate(todo, 1):
        try:
            if r["action"] == "move":
                meta = writer.move(r["from_path"], r["to_path"], r["content_hash"] or None)
                st, detail = "ok", meta.get("path_display", "")
            elif r["action"] == "delete":
                writer.delete(r["from_path"], r["content_hash"] or None)
                st, detail = "ok", ""
            else:
                st, detail = "error", f"unknown action {r['action']}"
        except refused as exc:
            st, detail = "refused", str(exc)
        except errors as exc:
            st, detail = ("missing" if "not_found" in str(exc) else "error"), str(exc)
        status[st] += 1
        append_tsv(home_file("applied.tsv"), APPLIED_COLS, [{
            "applied_utc": now_utc(), "uuid": r["uuid"], "action": r["action"], "from_path": r["from_path"],
            "to_path": r["to_path"], "status": st, "detail": detail}])
        if st != "ok":
            note(f"review apply: {r['action']} {r['from_path']}: {st} {detail}")
        if n % 50 == 0:
            note(f"review apply: {n}/{len(todo)}")
    note("review apply: " + ", ".join(f"{k} {v}" for k, v in sorted(status.items())))
    try:
        r = open_catalog().sync(open_client())
        note(f"review apply: catalog re-synced ({r['total']} files left in {root})")
    except (ConnectorUnavailable,) + errors as exc:
        note(f"review apply: run `singine dropbox sync` to refresh the catalog ({exc})")
    return 0 if status.get("error", 0) == 0 else 1


# ── status ──────────────────────────────────────────────────────────────────

def cmd_status(args: argparse.Namespace) -> int:
    items = load_items()
    decided = {u: r for u, r in latest_decisions().items() if u in items}
    applied = list(read_tsv(home_file("applied.tsv")))
    print(f"home\t{HOME}")
    print(f"files\t{len(items)}")
    for d in DECISIONS:
        print(f"decided_{d}\t{sum(r['decision'] == d for r in decided.values())}")
    print(f"undecided\t{len(items) - sum(r['decision'] in ('keep', 'delete') for r in decided.values())}")
    print(f"plan_rows\t{sum(1 for _ in read_tsv(home_file('plan.tsv')))}")
    print(f"applied_ok\t{sum(r['status'] == 'ok' for r in applied)}")
    print(f"applied_failed\t{sum(r['status'] != 'ok' for r in applied)}")
    return 0


# ── argparse wiring (called from singine.command) ────────────────────────────

def register(sub) -> None:
    parser = sub.add_parser("review", help="Review every file in Dropbox /00-RAW on a silkpage site")
    rsub = parser.add_subparsers(dest="review_subcommand", metavar="COMMAND")
    parser.set_defaults(func=lambda a: (parser.print_help(), 1)[1])

    p = rsub.add_parser("build", help="Catalog -> silkpage source (layout.xml + webpages) -> site")
    p.add_argument("--origin", help="only icloud | google-photos | disk | android | inbox | unknown")
    p.add_argument("--kind", help="only photo | video | document | audio | email | archive | other")
    p.add_argument("--under", help="only below this subfolder of 00-RAW")
    p.add_argument("--page-size", type=int, default=100, help="files per queue page (default 100)")
    p.add_argument("--no-render", action="store_true", help="write the silkpage source only")
    p.set_defaults(func=cmd_build)

    p = rsub.add_parser("serve", help="Serve the review site and record decisions (read-only)")
    p.add_argument("--port", type=int, default=8766)
    p.set_defaults(func=cmd_serve)

    p = rsub.add_parser("plan", help="Turn decisions into moves/deletes (writes plan.tsv)")
    p.add_argument("-o", "--output", help="default ~/.singine/review/plan.tsv; - for stdout")
    p.set_defaults(func=cmd_plan)

    p = rsub.add_parser("apply", help="Carry out plan.tsv with the silkpage Dropbox app (dry run by default)")
    p.add_argument("plan", nargs="?", help="default ~/.singine/review/plan.tsv")
    p.add_argument("--yes", action="store_true", help="really move and delete files in Dropbox")
    p.add_argument("--profile", default="silkpage", help="writer app profile (default silkpage)")
    p.add_argument("--show", type=int, default=50, help="rows to print in a dry run")
    p.set_defaults(func=cmd_apply)

    p = rsub.add_parser("status", help="Progress: decided, planned, applied")
    p.set_defaults(func=cmd_status)
