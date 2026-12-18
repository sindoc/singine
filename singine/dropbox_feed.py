"""An Atom feed of a Dropbox folder: by default the intake folder, /00-RAW.

One entry per file, newest first: its name, when it changed, a link that opens
it in Dropbox (you must be signed in), and what can be shown of it. Images and
PDFs come with a temporary link, and audio and video as an enclosure, all valid
for four hours: the feed is made again when it is read later than that. Small
text files are shown as text.

Served by singine at GET /sources/dropbox.atom to SilkPage, which follows it as
singine:/sources/dropbox.atom and makes topics from its entries.
"""

from __future__ import annotations

import html
import mimetypes
import posixpath
import threading
import time
import urllib.parse
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

from . import dropbox_bridge

ATOM = "http://www.w3.org/2005/Atom"
MOST = 200
FRESH = 30 * 60                 # temporary links last 4 hours; a feed older than this is made again
TEXT = {".txt", ".md", ".url", ".csv", ".json", ".xml", ".log", ".webloc"}
SHOWN = 4096
_cache: dict = {}
_lock = threading.Lock()


LINKS = 3.5 * 3600             # past this, the temporary links are about to stop working
_building: set = set()


def atom(folder: Optional[str] = None) -> bytes:
    """The feed; a stale one is answered at once and made again in the background
    (Dropbox takes about 20 seconds), unless its links are about to expire."""
    with _lock:
        made, body = _cache.get(folder, (0, b""))
        age = time.time() - made
        if age < FRESH:
            return body
        if age < LINKS and folder not in _building:
            _building.add(folder)
            threading.Thread(target=_rebuild, args=(folder,), daemon=True).start()
            return body
    return _rebuild(folder)


def _rebuild(folder: Optional[str]) -> bytes:
    try:
        body = build(folder)
        with _lock:
            _cache[folder] = (time.time(), body)
        return body
    finally:
        with _lock:
            _building.discard(folder)


def build(folder: Optional[str]) -> bytes:
    client = dropbox_bridge.open_client(folder)
    files = [e for page, _ in client.iter_folder("", recursive=True) for e in page if e.get(".tag") == "file"]
    files.sort(key=lambda e: e.get("server_modified", ""), reverse=True)
    files = files[:MOST]
    with ThreadPoolExecutor(6) as pool:
        extras = list(pool.map(lambda e: extra(client, e), files))

    ET.register_namespace("", ATOM)
    feed = ET.Element(f"{{{ATOM}}}feed")
    add(feed, "title", f"Dropbox {client.root}")
    add(feed, "subtitle", f"Files in {client.root}, newest first. Make a topic of what needs attention.")
    add(feed, "id", f"dropbox:{client.root}")
    add(feed, "updated", files[0]["server_modified"] if files else "1970-01-01T00:00:00Z")
    ET.SubElement(feed, f"{{{ATOM}}}link", rel="alternate", href=web(client.root))
    for e, (link, text) in zip(files, extras):
        entry = ET.SubElement(feed, f"{{{ATOM}}}entry")
        name = client.rel_path(e["path_display"])
        add(entry, "title", name)
        add(entry, "id", f"dropbox:{e['id']}")
        add(entry, "updated", e["server_modified"])
        add(entry, "published", e.get("client_modified", e["server_modified"]))
        parent, base = posixpath.split(e["path_display"])
        ET.SubElement(entry, f"{{{ATOM}}}link", rel="alternate",
                      href=web(parent) + "?preview=" + urllib.parse.quote(base))
        kind = mimetypes.guess_type(base)[0] or "application/octet-stream"
        if link and kind.split("/")[0] in ("audio", "video"):
            ET.SubElement(entry, f"{{{ATOM}}}link", rel="enclosure", href=link, type=kind, length=str(e["size"]))
        add(entry, "content", describe(e, base, kind, link, text), type="html")
    return ET.tostring(feed, encoding="utf-8", xml_declaration=True)


def extra(client, e) -> tuple:
    """(temporary link for what a browser can show, text of a small text file)."""
    base, where = e["name"], client.rel_path(e["path_display"])
    ext = posixpath.splitext(base)[1].lower()
    kind = (mimetypes.guess_type(base)[0] or "").split("/")[0]
    try:
        if ext in TEXT or (not ext and e["size"] <= SHOWN):
            return None, client.read_head(where, SHOWN).decode("utf-8", "replace")
        if kind in ("image", "audio", "video") or ext == ".pdf":
            return client.temporary_link(where), None
    except dropbox_bridge.dropbox_errors():
        pass                                            # shown without it
    return None, None


CONTROL = __import__("re").compile("[^\t\n\r\u0020-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")


def describe(e, base, kind, link, text) -> str:
    size = e["size"]
    words = f"{size} bytes" if size < 1024 else f"{size / 1024:.0f} KB" if size < 1024 ** 2 else f"{size / 1024 ** 2:.1f} MB"
    parts = [f"<p>{html.escape(kind)}, {words}, changed {e['server_modified'][:10]}.</p>"]
    if text is not None:
        readable = CONTROL.sub("\ufffd", text)           # outside the f-string: Python 3.11 allows no backslash in it
        parts.append(f"<pre>{html.escape(readable)}</pre>")
    if link and kind.startswith("image/"):
        parts.append(f'<p><img src="{html.escape(link)}" alt="{html.escape(base)}"></p>')
    elif link and kind == "application/pdf":
        parts.append(f'<p><a href="{html.escape(link)}">Open the PDF</a> (the link works for four hours).</p>')
    return "".join(parts)


def web(path: str) -> str:
    return "https://www.dropbox.com/home" + urllib.parse.quote(path)


def add(parent: ET.Element, tag: str, text: str, **attributes) -> ET.Element:
    e = ET.SubElement(parent, f"{{{ATOM}}}{tag}", **attributes)
    e.text = text
    return e
