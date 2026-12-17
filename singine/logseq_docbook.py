"""singine logseq export-docbook: a Logseq graph as SilkPage XML.

singine reads the graph and decides what each node means; SilkPage's
templates/graph-site turns the result into HTML. The output directory holds

    layout.xml      the site: home page, navigation (the graph's favourites and
                    the pages under them), and every other page as <notoc>
    graph.xml       the knowledge graph: one <node> per page, one <edge> per link
    pages/ID.xml    one <webpage> per Logseq page, its body in DocBook 5

How Logseq blocks become DocBook, alone or as a run of siblings:

    heading block                      section (bridgehead inside a list)
    siblings that are only [[links]]   simplelist of olink
    siblings like "**Term**: text"     variablelist
    siblings that are full sentences   para, directly under a page or section
    any other siblings                 itemizedlist, nested like the outline
    1. 2. 3. lines                     orderedlist
    | table |                          informaltable
    ``` fence                          programlisting
    > quote                            blockquote
    [[Page]]                           olink; phrase role="missing-page" when
                                       that page is not published
    #tag                               olink or phrase, role="tag"

Page properties become <sidebar><variablelist role="page-facts">.

Only public pages leave the graph: `public:: false` always keeps a page out,
and without `:publishing/all-pages-public? true` a page needs `public:: true`.
Journals are not exported. Standard library only.
"""

from __future__ import annotations

import json
import re
import shutil
import sys
import unicodedata
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple
from urllib.parse import unquote

DB = "http://docbook.org/ns/docbook"
XLINK = "http://www.w3.org/1999/xlink"
XML_ID = "{http://www.w3.org/XML/1998/namespace}id"
ET.register_namespace("db", DB)
ET.register_namespace("xlink", XLINK)

ALL_PAGES = "all-pages"     # the address of the page SilkPage builds from graph.xml
HIDDEN_PROPERTIES = {"title", "public", "id", "icon", "collapsed", "exclude-from-graph-view"}
LABELS = {"alias": "Also called", "bcbs239": "BCBS 239", "jdn": "Julian day number",
          "wikipedia-url": "Wikipedia"}

BULLET = re.compile(r"^([ \t]*)-(?:[ \t]+(.*))?$")
PROPERTY = re.compile(r"^([A-Za-z][\w/-]*)::(?:\s+(.*))?$")
HEADING = re.compile(r"^(#{1,6})\s+(.+)$")
FENCE = re.compile(r"^(`{3,}|~{3,})\s*([\w+#.-]*)")
ORDERED = re.compile(r"^\d+[.)]\s+(.+)$")
LINK = r"\[\[(?:[^\[\]]|\[[^\[\]]*\])+\]\]"
ONLY_LINKS = re.compile(rf"^{LINK}(?:\s*[·,;|]?\s*{LINK})*$")
TERM = re.compile(rf"^(?:\*\*([^*]+?)(:?)\*\*|({LINK}))\s*([:—–])?\s+(.+)$")
SENTENCE = re.compile(r"[.:!?…][\"”'’)*`]*$")
INLINE = re.compile("|".join([
    r"(?P<code>(?P<ticks>`+)(?P<codetext>.+?)(?P=ticks))",
    r"(?P<raw>!\[[^\]]*\]\([^)]*\)|\{\{.+?\}\}|\(\([0-9a-fA-F-]{36}\)\))",
    r"\[(?P<reflabel>[^\[\]]+)\]\((?P<refpage>" + LINK + r")\)",
    r"(?P<tag>(?<![\w/#&])#(?:(?P<taglink>" + LINK + r")|(?P<tagword>[^\W\d_][\w/-]*)))",
    r"(?P<page>" + LINK + r")",
    r"\[(?P<label>[^\[\]]+)\]\((?P<url>(?:[^()\s]|\([^()\s]*\))+)\)",
    r"(?P<bare>https?://[^\s<>\"\]]+)",
    r"\*\*(?P<bold>.+?)\*\*",
    r"(?<![\w*])\*(?P<star>[^\s*](?:[^*]*[^\s*])?)\*(?![\w*])",
    r"(?<!\w)_(?P<under>[^\s_](?:[^_]*[^\s_])?)_(?!\w)",
]))
SAFE_URL = re.compile(r"^(?:https?://|mailto:)", re.I)
NOT_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")


class ExportError(Exception):
    """The graph or the output directory cannot be used; the message says why."""


# ── reading the graph ────────────────────────────────────────────────────────

@dataclass
class Block:
    width: int
    lines: List[str]
    children: List["Block"] = field(default_factory=list)
    block_id: Optional[str] = None


@dataclass
class Page:
    title: str
    properties: Dict[str, str]
    blocks: List[Block]
    id: str = ""
    dir: str = ""

    @property
    def short(self) -> str:
        return self.title.rsplit("/", 1)[-1]

    @property
    def aliases(self) -> List[str]:
        return [a.strip() for a in self.properties.get("alias", "").split(",") if a.strip()]

    @property
    def empty(self) -> bool:
        return not self.blocks and not set(self.properties) - HIDDEN_PROPERTIES


def parse_page(text: str, name: str) -> Page:
    """Parse one Logseq Markdown file; `name` is the page name its file name spells."""
    root = Block(-1, [])
    stack = [root]
    fence = None
    prefix = ""
    for line in NOT_XML.sub("", text).lstrip("\ufeff").splitlines():
        bullet = None if fence else BULLET.match(line)
        if bullet:
            prefix = bullet.group(1)
            width = len(prefix.expandtabs(2))
            while stack[-1].width >= width:
                stack.pop()
            block = Block(width, [])
            stack[-1].children.append(block)
            stack.append(block)
            content = bullet.group(2) or ""
        else:
            # a continuation line is indented by the bullet's indent and "- "
            content = line[len(prefix):] if line.startswith(prefix) else line.lstrip()
            if stack[-1] is not root:
                content = content[2:] if content.startswith("  ") else content.lstrip()
        mark = FENCE.match(content.lstrip())
        if fence:
            if mark and mark.group(1).startswith(fence) and not mark.group(2):
                fence = None
        elif mark:
            fence = mark.group(1)
        stack[-1].lines.append(content)

    properties = _take_properties(root)
    blocks = root.children
    if any(line.strip() for line in root.lines):     # text above the first bullet
        fenced = any(FENCE.match(line) for line in root.lines)
        blocks = ([Block(0, root.lines)] if fenced else
                  [Block(0, [line]) for line in root.lines]) + blocks
    elif blocks and not blocks[0].children:          # or properties in the first block
        first = Block(0, list(blocks[0].lines))
        found = _take_properties(first)
        if found and not any(line.strip() for line in first.lines):
            properties.update(found)
            blocks = blocks[1:]
    blocks = _prepare(blocks)
    return Page(properties.get("title") or name, properties, blocks)


def _take_properties(block: Block) -> Dict[str, str]:
    """Remove the `key:: value` lines outside code fences and return them."""
    found, kept, fence = {}, [], False
    for line in block.lines:
        if FENCE.match(line.lstrip()):
            fence = not fence
        match = None if fence else PROPERTY.match(line.strip())
        if match:
            found[match.group(1).lower()] = (match.group(2) or "").strip()
        else:
            kept.append(line)
    while kept and not kept[0].strip():
        kept.pop(0)
    block.lines = kept
    return found


def _prepare(blocks: List[Block]) -> List[Block]:
    """Take ids and other block properties out, and drop logbooks and empty blocks."""
    kept = []
    for block in blocks:
        block.block_id = _take_properties(block).get("id")
        lines, logbook = [], False
        for line in block.lines:
            mark = line.strip().upper()
            if mark == ":LOGBOOK:":
                logbook = True
            if not logbook:
                lines.append(line)
            if mark == ":END:":
                logbook = False
        block.lines = lines
        block.children = _prepare(block.children)
        if block.children or any(line.strip() for line in lines):
            kept.append(block)
    return kept


def slug(name: str) -> str:
    text = re.sub(r"[\W_]+", "-", unicodedata.normalize("NFKC", name).lower()).strip("-")
    return text or "-".join(f"{ord(c):x}" for c in name.strip()) or "page"


def read_config(graph: Path) -> Tuple[Optional[str], List[str], bool]:
    """(home page, favourites, whether every page is public) from logseq/config.edn."""
    path = graph / "logseq" / "config.edn"
    if not path.exists():
        return None, [], False
    text = re.sub(r"^\s*;.*$", "", path.read_text(encoding="utf-8"), flags=re.M)
    home = re.search(r':default-home\s*\{[^}]*?:page\s+"([^"]+)"', text)
    favourites = re.search(r":favorites\s*\[([^\]]*)\]", text)
    public = re.search(r":publishing/all-pages-public\?\s+true\b", text)
    return (home.group(1) if home else None,
            re.findall(r'"([^"]+)"', favourites.group(1)) if favourites else [],
            bool(public))


# ── blocks to DocBook ────────────────────────────────────────────────────────

def _db(parent: ET.Element, name: str, text: Optional[str] = None, **attributes: str) -> ET.Element:
    element = ET.SubElement(parent, f"{{{DB}}}{name}", attributes)
    element.text = text
    return element


def _add_text(parent: ET.Element, text: str) -> None:
    if len(parent):
        parent[-1].tail = (parent[-1].tail or "") + text
    else:
        parent.text = (parent.text or "") + text


def _cells(line: str) -> List[str]:
    """Split a table row on the pipes outside `code` and [[links]]."""
    line = line.strip()
    line = line[1:] if line.startswith("|") else line
    parts = re.findall(r"`[^`]*`|" + LINK + r"|\\\||\||[^|`\[\\]+|.", line)
    cells = [""]
    for part in parts:
        if part == "|":
            cells.append("")
        else:
            cells[-1] += "|" if part == "\\|" else part
    if not cells[-1].strip():
        cells.pop()
    return [cell.strip() for cell in cells]


def _segments(lines: List[str]) -> List[Tuple[str, object]]:
    """Split one block's lines into code, table, ordered, quote and text segments."""
    out: List[Tuple[str, object]] = []
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        fence = FENCE.match(line)
        if fence:
            body = []
            i += 1
            while i < len(lines) and not re.match(rf"^\s*{re.escape(fence.group(1))}\s*$", lines[i]):
                body.append(lines[i])
                i += 1
            out.append(("code", (fence.group(2), "\n".join(body))))
        elif line.startswith("|") and i + 1 < len(lines) and re.match(r"^\|?[\s:|-]*-[\s:|-]*$", lines[i + 1].strip()):
            rows = [_cells(line)]
            i += 2
            while i < len(lines) and lines[i].strip().startswith("|"):
                rows.append(_cells(lines[i]))
                i += 1
            out.append(("table", rows))
            continue
        elif ORDERED.match(line) or line.startswith(">"):
            kind = "quote" if line.startswith(">") else "ordered"
            text = line[1:].strip() if kind == "quote" else ORDERED.match(line).group(1)
            if out and out[-1][0] == kind:
                out[-1][1].append(text)
            else:
                out.append((kind, [text]))
        elif line:
            out.append(("text", line))
        i += 1
    return out


class PageWriter:
    """Writes one page's DocBook and records the links it makes."""

    def __init__(self, page: Page, index: Dict[str, Page]):
        self.page, self.index = page, index
        self.links: List[str] = []          # ids of the pages this one links to
        self.missing: Set[str] = set()      # names that lead to no published page
        self.unsupported: Set[str] = set()  # syntax kept as text
        self.ids: Set[str] = set()

    def write(self) -> ET.Element:
        page = self.page
        root = ET.Element("webpage", {"id": page.id})
        head = ET.SubElement(root, "head")
        ET.SubElement(head, "title").text = page.title
        ET.SubElement(head, "titleabbrev").text = page.short
        facts = [(k, v) for k, v in page.properties.items() if v and k not in HIDDEN_PROPERTIES]
        if facts:
            entries = _db(ET.SubElement(root, "sidebar"), "variablelist", role="page-facts")
            for key, value in facts:
                entry = _db(entries, "varlistentry", role=key)
                _db(entry, "term", LABELS.get(key, key.replace("-", " ").capitalize()))
                self.inline(_db(_db(entry, "listitem"), "para"), value)
        self.level(root, page.blocks)
        first = root.find(f"{{{DB}}}para")
        if first is not None:
            text = " ".join("".join(first.itertext()).split())
            summary = ET.Element("summary")
            summary.text = text if len(text) <= 200 else text[:200].rsplit(" ", 1)[0] + "…"
            head.append(summary)
        return root

    # blocks

    def level(self, parent: ET.Element, blocks: List[Block]) -> None:
        """Siblings directly under a page or a section: headings open sections."""
        open_sections: List[Tuple[int, ET.Element]] = []
        run: List[Block] = []

        def flush() -> None:
            if run:
                target = open_sections[-1][1] if open_sections else parent
                # DocBook allows nothing after a subsection, so go inside the last one
                while len(target) and target[-1].tag == f"{{{DB}}}section":
                    target = target[-1]
                self.run(target, list(run), prose=True)
                run.clear()

        for block in blocks:
            heading = HEADING.match(block.lines[0].strip()) if block.lines else None
            if not heading:
                run.append(block)
                continue
            flush()
            depth = len(heading.group(1))
            while open_sections and open_sections[-1][0] >= depth:
                open_sections.pop()
            section = _db(open_sections[-1][1] if open_sections else parent, "section")
            title = _db(section, "title")
            self.inline(title, heading.group(2))
            section.set(XML_ID, self.unique_id(block.block_id or slug("".join(title.itertext()))))
            open_sections.append((depth, section))
            self.segments(section, _segments(block.lines[1:]))
            self.level(section, block.children)
        flush()
        for _, section in open_sections:
            if len(section) == 1:
                _db(section, "para")                 # a section may not be empty

    def unique_id(self, wanted: str) -> str:
        wanted = re.sub(r"[^\w.-]", "-", wanted)
        wanted = wanted if re.match(r"[^\W\d]", wanted) else "_" + wanted
        candidate, n = wanted, 2
        while candidate in self.ids:
            candidate, n = f"{wanted}-{n}", n + 1
        self.ids.add(candidate)
        return candidate

    def run(self, parent: ET.Element, blocks: List[Block], prose: bool = False) -> None:
        """Siblings without headings of their own section: choose one DocBook shape."""
        parsed = [(block, _segments(block.lines)) for block in blocks]
        group: List[Tuple[Block, list]] = []
        for block, segments in parsed + [(None, None)]:
            solid = block is not None and segments and segments[0][0] != "text"
            if block is not None and not solid:
                group.append((block, segments))
                continue
            if group:
                self.group(parent, group, prose)
                group = []
            if solid:
                self.segments(parent, segments)
                if block.children:
                    self.run(parent, block.children)

    def group(self, parent: ET.Element, group: List[Tuple[Block, list]], prose: bool) -> None:
        def lone_text(block: Block, segments: list) -> Optional[str]:
            return segments[0][1] if len(segments) == 1 else None

        texts = [lone_text(*item) for item in group]
        if all(t and ONLY_LINKS.match(t) and not b.children for t, (b, _) in zip(texts, group)):
            members = _db(parent, "simplelist")
            for text in texts:
                for link in re.findall(LINK, text):
                    self.inline(_db(members, "member"), link)
        elif all(t and _term(t) for t in texts):
            entries = _db(parent, "variablelist")
            for text, (block, _) in zip(texts, group):
                item = self.term(entries, text)
                if block.children:
                    self.run(item, block.children)
        elif prose and (len(group) == 1 or all(SENTENCE.search(" ".join(b.lines).strip()) for b, _ in group)):
            for block, segments in group:
                self.segments(parent, segments)
                if block.children:
                    self.run(parent, block.children)
        else:
            items = _db(parent, "itemizedlist")
            for block, segments in group:
                item = _db(items, "listitem")
                self.segments(item, segments)
                if block.children:
                    self.run(item, block.children)
                if not len(item):
                    _db(item, "para")

    def term(self, entries: ET.Element, text: str) -> ET.Element:
        name, definition = _term(text)
        entry = _db(entries, "varlistentry")
        self.inline(_db(entry, "term"), name)
        item = _db(entry, "listitem")
        self.inline(_db(item, "para"), definition)
        return item

    def segments(self, parent: ET.Element, segments: list) -> None:
        texts = [value for kind, value in segments if kind == "text"]
        if len(texts) > 1 and len(texts) == len(segments) and all(_term(t) for t in texts):
            entries = _db(parent, "variablelist")    # "**ID**: x" lines in one block
            for text in texts:
                self.term(entries, text)
            return
        for kind, value in segments:
            if kind == "code":
                listing = _db(parent, "programlisting", value[1])
                if value[0]:
                    listing.set("language", value[0].lower())
            elif kind == "table":
                self.table(parent, value)
            elif kind == "ordered":
                items = _db(parent, "orderedlist")
                for text in value:
                    self.inline(_db(_db(items, "listitem"), "para"), text)
            elif kind == "quote":
                quote = _db(parent, "blockquote")
                for text in value:
                    self.inline(_db(quote, "para"), text)
            else:
                heading = HEADING.match(value)
                self.inline(_db(parent, "bridgehead" if heading else "para"),
                            heading.group(2) if heading else value)

    def table(self, parent: ET.Element, rows: List[List[str]]) -> None:
        columns = max(len(row) for row in rows)
        group = _db(_db(parent, "informaltable"), "tgroup", cols=str(columns))
        for name, part in (("thead", rows[:1]), ("tbody", rows[1:] or [[""]])):
            body = _db(group, name)
            for row in part:
                line = _db(body, "row")
                for cell in row + [""] * (columns - len(row)):
                    self.inline(_db(line, "entry"), cell)

    # inline text

    def inline(self, parent: ET.Element, text: str) -> None:
        position = 0
        for match in INLINE.finditer(text):
            _add_text(parent, text[position:match.start()])
            position = match.end()
            found = match.groupdict()
            if found["code"]:
                _db(parent, "literal", found["codetext"])
            elif found["raw"]:
                _add_text(parent, found["raw"])
                self.unsupported.add(found["raw"])
            elif found["refpage"]:
                self.reference(parent, found["refpage"][2:-2], _plain(found["reflabel"]))
            elif found["tag"]:
                name = found["taglink"][2:-2] if found["taglink"] else found["tagword"]
                self.reference(parent, name, name, tag=True)
            elif found["page"]:
                name, _, label = found["page"][2:-2].partition("|")
                self.reference(parent, name, label or None)
            elif found["url"]:
                if SAFE_URL.match(found["url"]):
                    _db(parent, "link", _plain(found["label"]), **{f"{{{XLINK}}}href": found["url"]})
                else:
                    _add_text(parent, match.group(0))
                    self.unsupported.add(match.group(0))
            elif found["bare"]:
                url = found["bare"].rstrip(".,;:!?*_")
                if url.endswith(")") and url.count("(") < url.count(")"):
                    url = url[:-1]
                position = match.start() + len(url)
                # finditer goes on after the whole match; what was cut off is plain text
                _db(parent, "link", url, **{f"{{{XLINK}}}href": url})
                _add_text(parent, text[position:match.end()])
                position = match.end()
            elif found["bold"]:
                self.inline(_db(parent, "emphasis", role="strong"), found["bold"])
            else:
                self.inline(_db(parent, "emphasis"), found["star"] or found["under"])
        _add_text(parent, text[position:])

    def reference(self, parent: ET.Element, name: str, label: Optional[str], tag: bool = False) -> None:
        name = name.strip()
        target = self.index.get(_key(name))
        if target:
            link = _db(parent, "olink", (label or name).strip(), targetdoc=target.id)
            if tag:
                link.set("role", "tag")
            if target is not self.page:
                self.links.append(target.id)
        elif tag:
            _db(parent, "phrase", label, role="tag")
        else:
            _db(parent, "phrase", (label or name).strip(), role="missing-page")
            self.missing.add(name)


def _term(text: str) -> Optional[Tuple[str, str]]:
    """("**Term**", definition) split, or None when the text has no such shape."""
    match = TERM.match(text)
    if not match or not (match.group(2) or match.group(4)):
        return None
    return match.group(1) or match.group(3), match.group(5)


def _plain(text: str) -> str:
    return re.sub(r"[*`]", "", text)


def _key(name: str) -> str:
    return " ".join(unicodedata.normalize("NFC", name).lower().split())


# ── writing the site ─────────────────────────────────────────────────────────

MIXED = {f"{{{DB}}}{n}" for n in
         ("para", "term", "title", "bridgehead", "entry", "member", "programlisting")}


def _write(root: ET.Element, path: Path) -> None:
    def indent(element: ET.Element, pad: str) -> None:
        if element.tag in MIXED or not len(element):
            return                                   # white space there is content
        element.text = pad + "  "
        for child in element:
            indent(child, pad + "  ")
            child.tail = pad + "  "
        element[-1].tail = pad

    indent(root, "\n")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b'<?xml version="1.0" encoding="UTF-8"?>\n'
                     + ET.tostring(root, encoding="utf-8") + b"\n")


def _layout(title: str, home: Optional[Page], favourites: List[Page], pages: List[Page]) -> ET.Element:
    """The navigation: favourites, each with the pages of its namespace below it."""
    layout = ET.Element("layout")
    ET.SubElement(layout, "config", {"param": "title", "value": title})

    def entry(parent: ET.Element, name: str, page: Page, address: str) -> ET.Element:
        return ET.SubElement(parent, name, {"page": f"pages/{page.id}.xml", "dir": address,
                                            "filename": "index.html"})

    toc = ET.SubElement(layout, "toc", {
        "page": f"pages/{home.id}.xml" if home else "graph.xml", "filename": "index.html"})
    placed = {home.id} if home else set()
    below = [f for f in favourites if not any(f.dir.startswith(o.dir + "/") for o in favourites)]
    for favourite in below:
        if favourite.id in placed:
            continue
        placed.add(favourite.id)
        branch = [(favourite, entry(toc, "tocentry", favourite, favourite.dir))]
        for page in sorted(pages, key=lambda p: p.dir.split("/")):
            if page.id in placed or not page.dir.startswith(favourite.dir + "/"):
                continue
            while not page.dir.startswith(branch[-1][0].dir + "/"):
                branch.pop()
            upper, element = branch[-1]
            branch.append((page, entry(element, "tocentry", page, page.dir[len(upper.dir) + 1:])))
            placed.add(page.id)
    if home:
        ET.SubElement(toc, "tocentry", {"page": "graph.xml", "dir": ALL_PAGES, "filename": "index.html"})
    for page in pages:
        if page.id not in placed:
            entry(layout, "notoc", page, page.dir)
    return layout


def export(graph: Path, output: Path) -> Dict[str, object]:
    """Write the public pages of `graph` to `output`; returns what happened."""
    if not (graph / "pages").is_dir():
        raise ExportError(f"{graph} is not a Logseq graph: it has no pages directory")
    if output.exists() and any(output.iterdir()) and not (output / "graph.xml").exists():
        raise ExportError(f"{output} holds files that are not an earlier export; choose another directory")

    home_name, favourite_names, all_public = read_config(graph)
    pages, private = [], []
    for path in sorted((graph / "pages").glob("*.md")):
        page = parse_page(path.read_text(encoding="utf-8"), unquote(path.stem).replace("___", "/"))
        flag = page.properties.get("public", "").lower()
        if flag == "false" or (flag != "true" and not all_public):
            private.append(page.title)
            continue
        segments = [slug(part) for part in page.title.split("/")]
        page.dir = "/".join(segments)
        page.id = ".".join(segments)
        page.id = page.id if re.match(r"[^\W\d]", page.id) else "_" + page.id
        pages.append(page)
    if not pages:
        raise ExportError(f"{graph} has no public pages; add `public:: true` to the pages to publish")

    addresses = {ALL_PAGES: "the list of all pages"}
    for page in pages:
        if page.dir in addresses:
            raise ExportError(f'"{page.title}" and {addresses[page.dir]} both get the address '
                              f"{page.dir}/; rename one of them")
        addresses[page.dir] = f'"{page.title}"'

    index: Dict[str, Page] = {}
    for page in pages:
        index[_key(page.title)] = page
    for page in pages:
        for alias in page.aliases:
            index.setdefault(_key(alias), page)

    written, links = {}, {}
    missing: Dict[str, List[str]] = {}
    unsupported: Dict[str, List[str]] = {}
    for page in pages:
        writer = PageWriter(page, index)
        written[page.id] = writer.write()
        links[page.id] = list(dict.fromkeys(writer.links))
        for name in writer.missing:
            missing.setdefault(name, []).append(page.title)
        if writer.unsupported:
            unsupported[page.title] = sorted(writer.unsupported)

    home = index.get(_key(home_name)) if home_name else None
    linked = {target for targets in links.values() for target in targets}
    empty = [p.title for p in pages if p.empty and p.id not in linked and p is not home]
    pages = sorted((p for p in pages if p.title not in empty), key=lambda p: _key(p.title))
    favourites = [index[_key(n)] for n in favourite_names if index.get(_key(n)) in pages]

    title = home.title if home else graph.name
    root = ET.Element("graph", {"title": title})
    for page in pages:
        node = ET.SubElement(root, "node", {"id": page.id, "title": page.title, "short": page.short})
        if page.properties.get("asset-code"):
            node.set("code", page.properties["asset-code"])
    for page in pages:
        for target in links[page.id]:
            ET.SubElement(root, "edge", {"from": page.id, "to": target})

    # a page that was renamed or made private must not survive from the last export
    shutil.rmtree(output / "pages", ignore_errors=True)
    for page in pages:
        _write(written[page.id], output / "pages" / f"{page.id}.xml")
    _write(_layout(title, home, favourites, pages), output / "layout.xml")
    _write(root, output / "graph.xml")
    return {"output": str(output), "pages": len(pages), "links": len(root.findall("edge")),
            "private": private, "empty": empty,
            "missing": {name: missing[name] for name in sorted(missing, key=_key)},
            "unsupported": unsupported}


def cmd_logseq_export_docbook(args) -> int:
    from .logseq_org import resolve_graph
    try:
        path = Path(args.graph).expanduser()
        graph = path if (path / "pages").is_dir() else resolve_graph(args.graph).root
        result = export(graph, Path(args.output).expanduser())
    except (ExportError, ValueError, FileNotFoundError) as problem:
        print(f"singine: {problem}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0
    print(f"{result['output']}: {result['pages']} pages, {result['links']} links")
    if result["private"]:
        print(f"Left out, not public: {len(result['private'])}")
    if result["empty"]:
        print("Left out, empty and not linked: " + ", ".join(result["empty"]))
    if result["missing"]:
        print("Links to pages that are not published:")
        for name, sources in result["missing"].items():
            print(f"  {name} (from {', '.join(sources)})")
    for title, marks in result["unsupported"].items():
        print(f"Kept as plain text in {title}: {', '.join(marks)}")
    return 0
