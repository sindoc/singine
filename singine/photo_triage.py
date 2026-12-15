"""singine.photo_triage - review Apple Photos in groups, archive keepers to Dropbox,
then clear iCloud of everything that is safely archived or rejected.

The workflow is a pipeline of small commands.  Each one reads tab-separated
text and writes tab-separated text, so every stage can be inspected with
cat, cut, sort, awk or a spreadsheet:

    singine photo index            > library.tsv     # one row per photo/video
    singine photo hash  library.tsv > hash.tsv       # visual fingerprint per photo
    singine photo group library.tsv hash.tsv > groups.tsv
    singine photo page  --year 2019 groups.tsv > review/2019.xml
    silkpage review review/2019.xml review/2019.html
    singine photo serve review                       # you decide: keep / delete
    singine photo archive                            # keepers -> ~/Dropbox/Photos/YYYY/MM
    singine photo verify                             # Dropbox has the same bytes?
    singine photo purge                              # rejects + verified -> "ready to delete" album

Files live in $SINGINE_PHOTO_HOME (default ~/.singine/photos).  Three of
them are ledgers that commands append to and never rewrite:

    decisions.tsv   decided_utc  uuid  decision          (written by serve)
    idmap.tsv       one row per archived file, mapping IDs across systems
    verified.tsv    checked_utc  uuid  path  status      (written by verify)
    purged.tsv      queued_utc   uuid  reason            (written by purge)

The last line for a uuid wins, so changing your mind is just another line.
All timestamps are UTC ISO-8601.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Dict, Iterable, Iterator, List, Sequence, TextIO

# ── Locations ────────────────────────────────────────────────────────────────

HOME = Path(os.environ.get("SINGINE_PHOTO_HOME", Path.home() / ".singine" / "photos"))
DROPBOX_ROOT = Path(os.environ.get("SINGINE_DROPBOX_ROOT", Path.home() / "Dropbox"))
DROPBOX_PHOTOS = os.environ.get("SINGINE_DROPBOX_PHOTOS", "Photos")  # folder under DROPBOX_ROOT
RCLONE_REMOTE = os.environ.get("SINGINE_RCLONE_REMOTE", "dropbox")
PURGE_ALBUM = "singine - ready to delete"

# ── Column layouts (the header line of each file) ────────────────────────────

LIBRARY_COLS = ["uuid", "taken_utc", "kind", "bytes", "width", "height", "duration",
                "favorite", "score", "burst", "cloud_only", "filename", "preview"]
HASH_COLS = ["uuid", "dhash"]
GROUP_COLS = ["group", "size", "rank", "pick"] + LIBRARY_COLS[:-1]
DECISION_COLS = ["decided_utc", "uuid", "decision"]
IDMAP_COLS = ["urn", "sha256", "dropbox_hash", "source", "source_id", "taken_utc",
              "filename", "dropbox_path", "google_id", "archived_utc"]
VERIFIED_COLS = ["checked_utc", "uuid", "dropbox_path", "status"]
PURGED_COLS = ["queued_utc", "uuid", "reason"]

DECISIONS = ("keep", "delete", "skip")


def now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ── TSV helpers ──────────────────────────────────────────────────────────────
# A TSV file is a header line followed by rows.  Values never contain tabs or
# newlines (clean() replaces them), so `cut -f` and `awk -F'\t'` always work.

def clean(value: object) -> str:
    text = "" if value is None else str(value)
    return text.replace("\t", " ").replace("\n", " ").replace("\r", " ")


def write_tsv(rows: Iterable[Dict[str, object]], cols: Sequence[str], out: TextIO,
              header: bool = True) -> int:
    if header:
        out.write("\t".join(cols) + "\n")
    count = 0
    for row in rows:
        out.write("\t".join(clean(row.get(c, "")) for c in cols) + "\n")
        count += 1
    out.flush()
    return count


def read_tsv(source: str | Path | TextIO) -> Iterator[Dict[str, str]]:
    """Yield rows as dicts.  `source` may be a path, '-' for stdin, or a file."""
    if source == "-":
        fh, close = sys.stdin, False
    elif isinstance(source, (str, Path)):
        path = Path(source)
        if not path.exists():
            return
        fh, close = path.open(encoding="utf-8"), True
    else:
        fh, close = source, False
    try:
        header = fh.readline().rstrip("\n").split("\t")
        for line in fh:
            if line.strip():
                yield dict(zip(header, line.rstrip("\n").split("\t")))
    finally:
        if close:
            fh.close()


def append_tsv(path: Path, cols: Sequence[str], rows: Iterable[Dict[str, object]]) -> int:
    """Append rows to a ledger, writing the header first if the file is new."""
    path.parent.mkdir(parents=True, exist_ok=True)
    new = not path.exists() or path.stat().st_size == 0
    with path.open("a", encoding="utf-8") as fh:
        return write_tsv(rows, cols, fh, header=new)


def latest(rows: Iterable[Dict[str, str]], key: str = "uuid") -> Dict[str, Dict[str, str]]:
    """Collapse a ledger: the last row for each key wins."""
    result: Dict[str, Dict[str, str]] = {}
    for row in rows:
        result[row[key]] = row
    return result


def home_file(name: str) -> Path:
    return HOME / name


def note(message: str) -> None:
    """Progress and summaries go to stderr so stdout stays pure data."""
    print(message, file=sys.stderr)


# ── index: Photos library -> library.tsv ─────────────────────────────────────

def library_rows(db_path: str | None = None) -> Iterator[Dict[str, object]]:
    import osxphotos  # imported here so the other stages run without it

    db = osxphotos.PhotosDB(dbfile=db_path) if db_path else osxphotos.PhotosDB()
    for p in db.photos(movies=True, images=True):
        if p.shared:          # shared-album copies are low-res and not ours to delete
            continue
        exif = p.exif_info
        previews = p.path_derivatives or []
        yield {
            "uuid": p.uuid,
            "taken_utc": p.date.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "kind": "video" if p.ismovie else "photo",
            "bytes": p.original_filesize or 0,
            "width": p.original_width or p.width or 0,
            "height": p.original_height or p.height or 0,
            "duration": round(exif.duration, 1) if exif and exif.duration else "",
            "favorite": int(bool(p.favorite)),
            "score": round(p.score.overall, 3) if p.score else "",
            "burst": p.burst_album_info[0].uuid if p.burst and p.burst_album_info else "",
            "cloud_only": int(bool(p.ismissing)),
            "filename": p.original_filename,
            "preview": previews[0] if previews else "",
        }


def cmd_index(args: argparse.Namespace) -> int:
    rows = sorted(library_rows(args.db), key=lambda r: str(r["taken_utc"]))
    n = write_tsv(rows, LIBRARY_COLS, sys.stdout)
    note(f"index: {n} items")
    return 0


# ── hash: preview images -> 64-bit difference hash ───────────────────────────
# dHash: shrink to 9x8 greyscale, then each bit says "is this pixel darker than
# its right-hand neighbour?".  Near-identical shots differ in only a few bits.
# macOS `sips` does the shrinking (it reads HEIC/JPEG/PNG), we read its BMP.

def read_bmp_grey(path: Path) -> List[List[float]]:
    data = path.read_bytes()
    offset, = struct.unpack_from("<I", data, 10)
    width, height = struct.unpack_from("<ii", data, 18)
    bpp, = struct.unpack_from("<H", data, 28)
    step = bpp // 8
    row_size = (width * step + 3) & ~3
    rows = []
    for y in range(abs(height)):
        start = offset + y * row_size
        row = []
        for x in range(width):
            b, g, r = data[start + x * step: start + x * step + 3]
            row.append(0.299 * r + 0.587 * g + 0.114 * b)
        rows.append(row)
    if height > 0:            # positive height means bottom-up storage
        rows.reverse()
    return rows


def dhash(grey: List[List[float]]) -> str:
    bits = 0
    for row in grey:
        for left, right in zip(row, row[1:]):
            bits = (bits << 1) | (1 if left < right else 0)
    return f"{bits:016x}"


def hamming(a: str, b: str) -> int:
    return bin(int(a, 16) ^ int(b, 16)).count("1")


def hash_batch(items: List[Dict[str, str]], workdir: Path) -> Iterator[Dict[str, str]]:
    """Run one `sips` call for a batch of previews; yield uuid/dhash rows."""
    src, out = workdir / "src", workdir / "out"
    for d in (src, out):
        shutil.rmtree(d, ignore_errors=True)
        d.mkdir(parents=True)
    # Copy (not symlink: sips names its output after the link target) each
    # preview to <uuid>.<ext>, so every output file name maps back to a uuid.
    for item in items:
        ext = Path(item["preview"]).suffix or ".jpg"
        shutil.copyfile(item["preview"], src / f"{item['uuid']}{ext}")
    subprocess.run(["sips", "-s", "format", "bmp", "--resampleHeightWidth", "8", "9",
                    *sorted(str(p) for p in src.iterdir()), "--out", str(out)],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    for bmp in out.iterdir():
        try:
            yield {"uuid": bmp.stem, "dhash": dhash(read_bmp_grey(bmp))}
        except (struct.error, ValueError):
            continue


def cmd_hash(args: argparse.Namespace) -> int:
    items = [r for r in read_tsv(args.library) if r.get("preview") and Path(r["preview"]).exists()]
    done = 0
    write_tsv([], HASH_COLS, sys.stdout)
    with tempfile.TemporaryDirectory(prefix="singine-hash-") as tmp:
        for i in range(0, len(items), args.batch):
            rows = list(hash_batch(items[i:i + args.batch], Path(tmp)))
            write_tsv(rows, HASH_COLS, sys.stdout, header=False)
            done += len(rows)
            note(f"hash: {done}/{len(items)}")
    return 0


# ── group: library + hashes -> groups of similar shots ───────────────────────
# Two items join the same group when they are the same kind, were taken within
# --window seconds of each other, and either share a burst or have dHashes
# within --distance bits.  Groups are joined transitively (union-find).

def parse_time(stamp: str) -> float:
    return datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()


def num(value: str) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def pixels(row: Dict[str, str]) -> float:
    return num(row["width"]) * num(row["height"])


def rank_key(row: Dict[str, str], max_pixels: float) -> tuple:
    """Best first: favourite, full resolution (within 90% of the group's largest),
    Photos' own quality score, bytes, earliest."""
    full_res = pixels(row) >= 0.9 * max_pixels
    return (-num(row["favorite"]), not full_res, -num(row["score"]),
            -num(row["bytes"]), row["taken_utc"])


def group_rows(library: List[Dict[str, str]], hashes: Dict[str, str],
               window: float, distance: int) -> Iterator[Dict[str, object]]:
    items = sorted(library, key=lambda r: r["taken_utc"])
    times = [parse_time(r["taken_utc"]) for r in items]
    parent = list(range(len(items)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i, a in enumerate(items):
        j = i + 1
        while j < len(items) and times[j] - times[i] <= window:
            b = items[j]
            same_burst = a["burst"] and a["burst"] == b["burst"]
            ha, hb = hashes.get(a["uuid"]), hashes.get(b["uuid"])
            similar = ha and hb and hamming(ha, hb) <= distance
            if a["kind"] == b["kind"] and (same_burst or similar):
                parent[find(j)] = find(i)
            j += 1

    groups: Dict[int, List[Dict[str, str]]] = {}
    for i, row in enumerate(items):
        groups.setdefault(find(i), []).append(row)

    ordered = sorted(groups.values(), key=lambda g: g[0]["taken_utc"])
    for number, members in enumerate(ordered, start=1):
        largest = max(pixels(m) for m in members)
        best_first = sorted(members, key=lambda m: rank_key(m, largest))
        for rank, row in enumerate(best_first, start=1):
            yield {"group": f"g{number:06d}", "size": len(members), "rank": rank,
                   "pick": int(rank == 1), **row}


def cmd_group(args: argparse.Namespace) -> int:
    library = list(read_tsv(args.library))
    hashes = {r["uuid"]: r["dhash"] for r in read_tsv(args.hashes)}
    rows = list(group_rows(library, hashes, args.window, args.distance))
    write_tsv(rows, GROUP_COLS, sys.stdout)
    multi = len({r["group"] for r in rows if int(r["size"]) > 1})
    note(f"group: {len(rows)} items, {multi} groups of similar shots")
    return 0


# ── page: groups.tsv -> silkpage <webpage> XML for one year ──────────────────

def xml_escape(text: str) -> str:
    return (text.replace("&", "&amp;").replace("<", "&lt;")
                .replace(">", "&gt;").replace('"', "&quot;"))


def human_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def page_xml(rows: List[Dict[str, str]], year: str) -> str:
    groups: Dict[str, List[Dict[str, str]]] = {}
    for row in rows:
        groups.setdefault(row["group"], []).append(row)
    total = sum(num(r["bytes"]) for r in rows)
    out = ['<?xml version="1.0" encoding="UTF-8"?>',
           f'<webpage id="photo-review-{year}" role="photo-review">',
           "  <head>",
           f"    <title>Photo review {year}</title>",
           f"    <summary>{len(rows)} items in {len(groups)} groups, "
           f"{human_bytes(total)}.</summary>",
           "  </head>"]
    for gid, members in groups.items():
        first = members[0]
        out.append(f'  <section xml:id="{gid}" role="photo-group">')
        out.append(f"    <title>{first['taken_utc'][:10]} · {len(members)} "
                   f"{'item' if len(members) == 1 else 'similar items'}</title>")
        for r in sorted(members, key=lambda m: int(m["rank"])):
            dims = f"{r['width']}×{r['height']} · " if num(r["width"]) and num(r["height"]) else ""
            caption = (f"{r['filename']} · {dims}"
                       f"{human_bytes(num(r['bytes']))}"
                       + (f" · {r['duration']}s" if r["duration"] else "")
                       + (" · ♥" if r["favorite"] == "1" else "")
                       + (" · in iCloud only" if r["cloud_only"] == "1" else ""))
            out.append(f'    <mediaobject role="{"pick" if r["pick"] == "1" else "alt"} {r["kind"]}"'
                       f' condition="{xml_escape(r["uuid"])}">')
            out.append(f'      <imageobject><imagedata fileref="thumb/{xml_escape(r["uuid"])}"/>'
                       "</imageobject>")
            out.append(f"      <caption><para>{xml_escape(caption)}</para></caption>")
            out.append("    </mediaobject>")
        out.append("  </section>")
    out.append("</webpage>")
    return "\n".join(out) + "\n"


def cmd_page(args: argparse.Namespace) -> int:
    rows = [r for r in read_tsv(args.groups) if not args.year or r["taken_utc"].startswith(args.year)]
    sys.stdout.write(page_xml(rows, args.year or "all"))
    return 0


# ── serve: review pages + thumbnails + decision log, on localhost only ───────

def make_handler(root: Path, library: Dict[str, Dict[str, str]], ledger: Path):
    class Handler(SimpleHTTPRequestHandler):
        def __init__(self, *a, **kw):
            super().__init__(*a, directory=str(root), **kw)

        def log_message(self, fmt, *a):  # quiet; decisions are logged in the ledger
            pass

        def _send(self, code: int, body: bytes, ctype: str = "text/plain; charset=utf-8"):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path.startswith("/thumb/"):
                uuid = self.path[len("/thumb/"):]
                preview = library.get(uuid, {}).get("preview", "")
                if not preview or not Path(preview).exists():
                    return self._send(404, b"no preview")
                return self._send(200, Path(preview).read_bytes(), "image/jpeg")
            if self.path == "/decisions":
                rows = latest(read_tsv(ledger)).values()
                body = "".join(f"{r['uuid']}\t{r['decision']}\n" for r in rows)
                return self._send(200, body.encode())
            return super().do_GET()

        def do_POST(self):
            # Body: lines of "uuid<TAB>keep|delete|skip"
            if self.path != "/decisions":
                return self._send(404, b"")
            body = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode()
            rows = []
            for line in body.splitlines():
                uuid, _, decision = line.partition("\t")
                if uuid in library and decision in DECISIONS:
                    rows.append({"decided_utc": now_utc(), "uuid": uuid, "decision": decision})
            append_tsv(ledger, DECISION_COLS, rows)
            return self._send(200, f"{len(rows)}\n".encode())

    return Handler


def cmd_serve(args: argparse.Namespace) -> int:
    library = {r["uuid"]: r for r in read_tsv(args.library)}
    handler = make_handler(Path(args.dir).resolve(), library, home_file("decisions.tsv"))
    server = ThreadingHTTPServer(("127.0.0.1", args.port), handler)
    note(f"serve: http://127.0.0.1:{args.port}/  (Ctrl-C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


# ── decisions: print the effective decision per uuid ─────────────────────────

def cmd_decisions(args: argparse.Namespace) -> int:
    rows = latest(read_tsv(home_file("decisions.tsv"))).values()
    write_tsv(rows, DECISION_COLS, sys.stdout)
    return 0


# ── archive: export keepers into Dropbox, record the ID mapping ──────────────

def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def dropbox_content_hash(path: Path) -> str:
    """Dropbox's content_hash: SHA-256 of the concatenated SHA-256s of 4 MiB blocks."""
    blocks = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(4 * 1024 * 1024), b""):
            blocks.update(hashlib.sha256(block).digest())
    return blocks.hexdigest()


def idmap_row(uuid: str, path: Path, library_row: Dict[str, str]) -> Dict[str, object]:
    digest = sha256_file(path)
    return {
        "urn": f"urn:singine:media:sha256:{digest}",
        "sha256": digest,
        "dropbox_hash": dropbox_content_hash(path),
        "source": "icloud",
        "source_id": uuid,
        "taken_utc": library_row.get("taken_utc", ""),
        "filename": library_row.get("filename", ""),
        "dropbox_path": str(path.relative_to(DROPBOX_ROOT)),
        "google_id": "",
        "archived_utc": now_utc(),
    }


def pending_keeps() -> List[str]:
    decided = latest(read_tsv(home_file("decisions.tsv")))
    archived = {r["source_id"] for r in read_tsv(home_file("idmap.tsv"))}
    return [u for u, r in decided.items() if r["decision"] == "keep" and u not in archived]


def cmd_archive(args: argparse.Namespace) -> int:
    uuids = pending_keeps()[: args.limit or None]
    dest = DROPBOX_ROOT / DROPBOX_PHOTOS
    note(f"archive: {len(uuids)} keepers -> {dest}")
    if not uuids or args.dry_run:
        for u in uuids:
            print(u)
        return 0

    library = {r["uuid"]: r for r in read_tsv(args.library)}
    with tempfile.TemporaryDirectory(prefix="singine-archive-") as tmp:
        uuid_file, report = Path(tmp) / "uuids.txt", Path(tmp) / "report.json"
        uuid_file.write_text("\n".join(uuids) + "\n")
        cmd = [args.osxphotos, "export", str(dest),
               "--uuid-from-file", str(uuid_file),
               "--directory", "{created.year}/{created.mm}",
               "--download-missing", "--update", "--report", str(report)]
        note("archive: " + " ".join(cmd))
        subprocess.run(cmd, check=False)
        results = json.loads(report.read_text()) if report.exists() else []

    rows = []
    for r in results:
        path = Path(r.get("filename", ""))
        uuid = r.get("uuid", "")
        if uuid and path.is_file() and not r.get("error") and not r.get("missing"):
            rows.append(idmap_row(uuid, path, library.get(uuid, {})))
    append_tsv(home_file("idmap.tsv"), IDMAP_COLS, rows)
    write_tsv(rows, IDMAP_COLS, sys.stdout)
    note(f"archive: {len(rows)} files written to {dest} and recorded in idmap.tsv")
    return 0


# ── verify: does Dropbox's server hold exactly these bytes? ──────────────────
# The local copy in ~/Dropbox proves nothing about the upload.  We ask Dropbox
# itself (API connector, or rclone as a fallback) for its content_hash.

def remote_hashes(remote: str, folder: str) -> Dict[str, str]:
    cmd = ["rclone", "lsjson", "-R", "--files-only", "--hash", "--hash-type", "dropbox",
           f"{remote}:{folder}"]
    result = subprocess.run(cmd, capture_output=True, text=True, check=True)
    return {f"{folder}/{e['Path']}": e.get("Hashes", {}).get("dropbox", "")
            for e in json.loads(result.stdout)}


def remote_hashes_for(via: str, rclone_remote: str) -> tuple:
    """(hashes, how) from the Dropbox API connector, or rclone. via: auto | api | rclone."""
    if via in ("auto", "api"):
        from .dropbox_bridge import ConnectorUnavailable, remote_hashes_api
        try:
            return remote_hashes_api(DROPBOX_PHOTOS), "api"
        except ConnectorUnavailable as exc:
            if via == "api":
                raise RuntimeError(str(exc))
            note(f"verify: Dropbox API unavailable ({exc}); falling back to rclone")
    if shutil.which("rclone") is None:
        raise RuntimeError("no Dropbox access: run `singine dropbox login`, or install and configure rclone")
    return remote_hashes(rclone_remote, DROPBOX_PHOTOS), "rclone"


def cmd_verify(args: argparse.Namespace) -> int:
    try:
        remote, how = remote_hashes_for(args.via, args.remote)
    except RuntimeError as exc:
        note(f"verify: {exc}")
        return 2
    note(f"verify: {len(remote)} files under /{DROPBOX_PHOTOS} (via {how})")
    remote = {k.lower(): v for k, v in remote.items()}  # Dropbox paths are case-insensitive
    rows = []
    for r in read_tsv(home_file("idmap.tsv")):
        theirs = remote.get(r["dropbox_path"].lower())
        status = "missing" if theirs is None else ("ok" if theirs == r["dropbox_hash"] else "mismatch")
        rows.append({"checked_utc": now_utc(), "uuid": r["source_id"],
                     "dropbox_path": r["dropbox_path"], "status": status})
    append_tsv(home_file("verified.tsv"), VERIFIED_COLS, rows)
    write_tsv(rows, VERIFIED_COLS, sys.stdout)
    counts = {s: sum(r["status"] == s for r in rows) for s in ("ok", "missing", "mismatch")}
    note("verify: " + ", ".join(f"{k} {v}" for k, v in counts.items()))
    return 0


# ── purge: queue rejects and verified keepers for deletion from Photos ───────
# Photos offers no scripting call to delete a photo.  We put the photos in an
# album; you open it, select all, and press Cmd-Delete.  They then sit in
# "Recently Deleted" for 30 days before iCloud frees the space.

def purge_candidates() -> List[Dict[str, str]]:
    decided = latest(read_tsv(home_file("decisions.tsv")))
    purged = {r["uuid"] for r in read_tsv(home_file("purged.tsv"))}

    # A keeper is safe only when every file archived for it verified "ok".
    files: Dict[str, set] = {}
    for r in read_tsv(home_file("idmap.tsv")):
        files.setdefault(r["source_id"], set()).add(r["dropbox_path"])
    status = latest(read_tsv(home_file("verified.tsv")), key="dropbox_path")
    safe = {u for u, paths in files.items()
            if paths and all(status.get(p, {}).get("status") == "ok" for p in paths)}

    out = []
    for uuid, row in decided.items():
        if uuid in purged:
            continue
        if row["decision"] == "delete":
            out.append({"queued_utc": now_utc(), "uuid": uuid, "reason": "rejected"})
        elif row["decision"] == "keep" and uuid in safe:
            out.append({"queued_utc": now_utc(), "uuid": uuid, "reason": "archived"})
    return out


def cmd_purge(args: argparse.Namespace) -> int:
    rows = purge_candidates()
    if not args.yes:
        write_tsv(rows, PURGED_COLS, sys.stdout)
        note(f"purge: {len(rows)} would be queued (dry run; add --yes to queue them)")
        return 0
    if rows:
        import photoscript
        library = photoscript.PhotosLibrary()
        album = library.album(PURGE_ALBUM) or library.create_album(PURGE_ALBUM)
        album.add([photoscript.Photo(r["uuid"]) for r in rows])
        append_tsv(home_file("purged.tsv"), PURGED_COLS, rows)
    write_tsv(rows, PURGED_COLS, sys.stdout)
    note(f'purge: {len(rows)} added to the Photos album "{PURGE_ALBUM}".\n'
         "       Open it, select all (Cmd-A), delete (Cmd-Delete), then empty\n"
         "       Recently Deleted to free iCloud space now rather than in 30 days.")
    return 0


# ── status: how far along is each stage? ─────────────────────────────────────

def cmd_status(args: argparse.Namespace) -> int:
    def count(name: str) -> int:
        return sum(1 for _ in read_tsv(home_file(name)))

    decided = latest(read_tsv(home_file("decisions.tsv")))
    verified = latest(read_tsv(home_file("verified.tsv")), key="dropbox_path")
    print(f"home\t{HOME}")
    for name in ("library.tsv", "hash.tsv", "groups.tsv", "idmap.tsv", "purged.tsv"):
        print(f"{name}\t{count(name)}")
    for d in DECISIONS:
        print(f"decided_{d}\t{sum(r['decision'] == d for r in decided.values())}")
    print(f"verified_ok\t{sum(r['status'] == 'ok' for r in verified.values())}")
    print(f"pending_archive\t{len(pending_keeps())}")
    print(f"pending_purge\t{len(purge_candidates())}")
    return 0


# ── argparse wiring (called from singine.command) ────────────────────────────

def register(photo_sub) -> None:
    lib = str(home_file("library.tsv"))

    p = photo_sub.add_parser("index", help="List every photo and video in Apple Photos as TSV")
    p.add_argument("--db", default=None, help="Photos library or Photos.sqlite (default: system library)")
    p.set_defaults(func=cmd_index)

    p = photo_sub.add_parser("hash", help="Compute a visual fingerprint (dHash) per photo")
    p.add_argument("library", nargs="?", default=lib, help="library.tsv, or - for stdin")
    p.add_argument("--batch", type=int, default=200, help="previews per sips call (default 200)")
    p.set_defaults(func=cmd_hash)

    p = photo_sub.add_parser("group", help="Group similar shots and rank each group")
    p.add_argument("library", nargs="?", default=lib)
    p.add_argument("hashes", nargs="?", default=str(home_file("hash.tsv")))
    p.add_argument("--window", type=float, default=120, help="max seconds apart (default 120)")
    p.add_argument("--distance", type=int, default=10, help="max dHash bit difference (default 10)")
    p.set_defaults(func=cmd_group)

    p = photo_sub.add_parser("page", help="Write a silkpage review page (XML) for one year")
    p.add_argument("groups", nargs="?", default=str(home_file("groups.tsv")))
    p.add_argument("--year", default="", help="e.g. 2019 (default: every year)")
    p.set_defaults(func=cmd_page)

    p = photo_sub.add_parser("serve", help="Serve review pages on 127.0.0.1 and record decisions")
    p.add_argument("dir", nargs="?", default=str(home_file("review")))
    p.add_argument("--library", default=lib)
    p.add_argument("--port", type=int, default=8765)
    p.set_defaults(func=cmd_serve)

    p = photo_sub.add_parser("decisions", help="Print the current decision for each photo")
    p.set_defaults(func=cmd_decisions)

    p = photo_sub.add_parser("archive", help="Export keepers to Dropbox and record the ID map")
    p.add_argument("--library", default=lib)
    p.add_argument("--limit", type=int, default=0, help="archive at most N photos this run")
    p.add_argument("--dry-run", action="store_true", help="list the uuids, export nothing")
    p.add_argument("--osxphotos", default=shutil.which("osxphotos")
                   or str(Path.home() / "Library/Python/3.14/bin/osxphotos"))
    p.set_defaults(func=cmd_archive)

    p = photo_sub.add_parser("verify", help="Check Dropbox holds the same bytes (Dropbox API, or rclone)")
    p.add_argument("--via", choices=["auto", "api", "rclone"], default="auto",
                   help="auto: API connector if logged in, else rclone (default auto)")
    p.add_argument("--remote", default=RCLONE_REMOTE, help="rclone remote name (default dropbox)")
    p.set_defaults(func=cmd_verify)

    p = photo_sub.add_parser("purge", help="Queue rejected and verified photos for deletion")
    p.add_argument("--yes", action="store_true", help="really add them to the delete album")
    p.set_defaults(func=cmd_purge)

    p = photo_sub.add_parser("status", help="Show progress through each stage")
    p.set_defaults(func=cmd_status)
