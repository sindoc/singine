"""singine.photo_raw - triage the photos and videos in Dropbox /00-RAW.

00-RAW is the intake folder for iCloud Photos exports, Google Photos (Takeout)
and files copied off local disks.  These stages turn the connector's catalog
into the same TSV shape as `singine photo index`, so the existing stages run
unchanged:

    singine dropbox sync                                  # catalog /00-RAW
    singine photo raw-index        > ~/.singine/photos/raw-library.tsv
    singine photo raw-thumbs                              # Dropbox-rendered previews
    singine photo hash  ~/.singine/photos/raw-library.tsv > ~/.singine/photos/raw-hash.tsv
    singine photo group ~/.singine/photos/raw-library.tsv ~/.singine/photos/raw-hash.tsv \\
                                    > ~/.singine/photos/raw-groups.tsv
    singine photo page --year 2019 ~/.singine/photos/raw-groups.tsv > review/raw-2019.xml
    singine photo serve review --library ~/.singine/photos/raw-library.tsv
    singine photo raw-plan          > ~/.singine/photos/raw-plan.tsv

Items are keyed `dbx-<Dropbox file id>`, which survives renames and moves, and
cannot collide with Apple Photos uuids in the shared decisions.tsv ledger.

Byte-identical copies (same Dropbox content_hash, e.g. the same photo from
both iCloud and Google Takeout) share a `burst` and the earliest timestamp,
so `group` always puts them in one group for a single decision.

raw-plan only *proposes* moves and deletes; the connector is read-only and
never changes Dropbox.
"""

from __future__ import annotations

import argparse
import posixpath
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Dict, Iterable, List

from . import photo_triage as pt
from .dropbox_bridge import ConnectorUnavailable, connector, dropbox_errors, open_catalog, open_client


def taken_from_name(name: str) -> str:
    return connector().classify.taken_from_name(name)

RAW_COLS = pt.LIBRARY_COLS + ["origin", "rel_path", "content_hash"]
PLAN_COLS = ["action", "uuid", "origin", "bytes", "rel_path", "target", "reason"]
THUMB_DIR = pt.HOME / "raw" / "thumbs"
MEDIA_KINDS = ("photo", "video")
RAW_ROOT = "00-RAW"


def raw_uuid(dropbox_id: str) -> str:
    return "dbx-" + (dropbox_id[3:] if dropbox_id.startswith("id:") else dropbox_id)


def thumb_path(uuid: str) -> Path:
    return THUMB_DIR / f"{uuid}.jpg"


# ── raw-index: catalog -> library-shaped TSV ─────────────────────────────────

def raw_rows(entries: Iterable[Dict[str, object]]) -> List[Dict[str, object]]:
    media = [e for e in entries if e["kind"] in MEDIA_KINDS]

    # Byte-identical copies: share a burst and the earliest known time.
    by_hash: Dict[str, List[Dict[str, object]]] = {}
    for e in media:
        if e.get("content_hash"):
            by_hash.setdefault(str(e["content_hash"]), []).append(e)

    rows = []
    for e in media:
        h = str(e.get("content_hash") or "")
        twins = by_hash.get(h, [e]) if h else [e]
        # Capture time: from the filename when it carries one (camera/screenshot names),
        # else Dropbox's client_modified; byte-identical twins share the earliest.
        stamps = [taken_from_name(str(t["name"])) or str(t.get("client_modified") or t.get("server_modified") or "")
                  for t in twins]
        taken = min(s for s in stamps if s) if any(stamps) else ""
        uuid = raw_uuid(str(e["id"]))
        rows.append({
            "uuid": uuid,
            "taken_utc": taken,
            "kind": e["kind"],
            "bytes": e.get("size") or 0,
            "width": 0, "height": 0, "duration": "",   # unknown without downloading
            "favorite": 0, "score": "",
            "burst": f"dup-{h[:16]}" if len(twins) > 1 else "",
            "cloud_only": 1,
            "filename": e["name"],
            "preview": str(thumb_path(uuid)),
            "origin": e["origin"],
            "rel_path": e["rel_path"],
            "content_hash": h,
        })
    rows.sort(key=lambda r: (str(r["taken_utc"]), str(r["rel_path"])))
    return rows


def cmd_raw_index(args: argparse.Namespace) -> int:
    try:
        cat = open_catalog()
    except ConnectorUnavailable as exc:
        pt.note(f"raw-index: {exc}")
        return 2
    entries = [dict(r) for r in cat.files(origin=args.origin, under=args.under)]
    rows = [r for r in raw_rows(entries) if r["taken_utc"]]
    n = pt.write_tsv(rows, RAW_COLS, sys.stdout)
    dups = len({r["burst"] for r in rows if r["burst"]})
    pt.note(f"raw-index: {n} photos/videos from /{RAW_ROOT}, {dups} sets of byte-identical copies")
    return 0


# ── raw-thumbs: fetch Dropbox-rendered previews for hash / serve ─────────────

def cmd_raw_thumbs(args: argparse.Namespace) -> int:
    rows = [r for r in pt.read_tsv(args.library) if r.get("rel_path")]
    todo = [r for r in rows if args.force or not Path(r["preview"]).exists()]
    pt.note(f"raw-thumbs: {len(todo)} to fetch, {len(rows) - len(todo)} cached in {THUMB_DIR}")
    if not todo:
        return 0
    try:
        client = open_client()
    except ConnectorUnavailable as exc:
        pt.note(f"raw-thumbs: {exc}")
        return 2
    errors = dropbox_errors()
    THUMB_DIR.mkdir(parents=True, exist_ok=True)

    def fetch(row: Dict[str, str]) -> str:
        try:
            data = client.thumbnail(row["rel_path"], size=args.size)
        except errors as exc:
            return "unsupported" if getattr(exc, "status", 0) == 409 else f"error: {exc}"
        dest = Path(row["preview"])
        tmp = dest.with_suffix(".part")
        tmp.write_bytes(data)
        tmp.replace(dest)
        return "ok"

    counts: Dict[str, int] = {}
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(fetch, r): r for r in todo}
        for i, fut in enumerate(as_completed(futures), 1):
            status = fut.result()
            key = "error" if status.startswith("error") else status
            counts[key] = counts.get(key, 0) + 1
            if key == "error" and counts[key] <= 5:
                pt.note(f"raw-thumbs: {futures[fut]['rel_path']}: {status}")
            if i % 100 == 0:
                pt.note(f"raw-thumbs: {i}/{len(todo)}")
    pt.note("raw-thumbs: " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items()))
            + ("  (unsupported = no Dropbox preview, e.g. some videos/RAW or >20 MB)"
               if counts.get("unsupported") else ""))
    return 0 if not counts.get("error") else 1


# ── raw-plan: decisions -> proposed moves / deletes ──────────────────────────

def sidecars_of(rel_path: str, known: Dict[str, str]) -> List[str]:
    """Google Takeout JSON and Apple .AAE files that belong to a media file."""
    stem = posixpath.splitext(rel_path)[0]
    cands = [rel_path + ".json", rel_path + ".supplemental-metadata.json", stem + ".AAE", stem + ".aae"]
    return list(dict.fromkeys(known[c.lower()] for c in cands if c.lower() in known))


def archive_target(row: Dict[str, str], used: set) -> str:
    """Photos/YYYY/MM/<name>, matching `singine photo archive`; de-duplicated names."""
    taken = row["taken_utc"]
    folder = f"{pt.DROPBOX_PHOTOS}/{taken[:4]}/{taken[5:7]}" if len(taken) >= 7 else f"{pt.DROPBOX_PHOTOS}/undated"
    name = row["filename"]
    target = f"{folder}/{name}"
    if target.lower() in used:
        stem, ext = posixpath.splitext(name)
        target = f"{folder}/{stem}-{row['uuid'][-6:]}{ext}"
    used.add(target.lower())
    return target


def plan_rows(library: List[Dict[str, str]], decisions: Dict[str, Dict[str, str]],
              sidecar_paths: Iterable[str]) -> List[Dict[str, object]]:
    known = {p.lower(): p for p in sidecar_paths}
    decided = {u: d["decision"] for u, d in decisions.items()}

    # For byte-identical sets: one kept copy makes undecided twins redundant.
    kept_by_hash: Dict[str, str] = {}
    for r in library:
        if decided.get(r["uuid"]) == "keep" and r["content_hash"]:
            kept_by_hash.setdefault(r["content_hash"], r["rel_path"])

    used: set = set()
    out: List[Dict[str, object]] = []
    for r in library:
        decision = decided.get(r["uuid"])
        h = r["content_hash"]
        if decision == "keep":
            if kept_by_hash.get(h) not in (None, r["rel_path"]):
                action, target, reason = "delete", "", f"duplicate of kept {kept_by_hash[h]}"
            else:
                action, target, reason = "move", archive_target(r, used), "kept"
        elif decision == "delete":
            action, target, reason = "delete", "", "rejected"
        elif decision is None and h in kept_by_hash:
            action, target, reason = "delete", "", f"duplicate of kept {kept_by_hash[h]}"
        else:
            continue  # skip / undecided: leave it in 00-RAW
        base = {"uuid": r["uuid"], "origin": r["origin"]}
        out.append({**base, "action": action, "bytes": r["bytes"], "rel_path": r["rel_path"],
                     "target": target, "reason": reason})
        for side in sidecars_of(r["rel_path"], known):
            side_target = (posixpath.join(posixpath.dirname(target), posixpath.basename(side))
                           if action == "move" else "")
            out.append({**base, "action": action, "bytes": "", "rel_path": side,
                        "target": side_target, "reason": "sidecar"})
    return out


def cmd_raw_plan(args: argparse.Namespace) -> int:
    library = list(pt.read_tsv(args.library))
    if not library:
        pt.note(f"raw-plan: {args.library} is empty; run raw-index first")
        return 2
    decisions = {u: d for u, d in pt.latest(pt.read_tsv(pt.home_file("decisions.tsv"))).items()
                 if u.startswith("dbx-")}
    try:
        sidecars = [r["rel_path"] for r in open_catalog().files(kind="sidecar")]
    except ConnectorUnavailable:
        sidecars = []
    rows = plan_rows(library, decisions, sidecars)
    pt.write_tsv(rows, PLAN_COLS, sys.stdout)
    freed = sum(pt.num(str(r["bytes"])) for r in rows if r["action"] == "delete")
    moves = sum(r["action"] == "move" and r["reason"] == "kept" for r in rows)
    dels = sum(r["action"] == "delete" and r["reason"] != "sidecar" for r in rows)
    pt.note(f"raw-plan: {len(decisions)} decided; {moves} to move into /{pt.DROPBOX_PHOTOS}, "
            f"{dels} to delete ({pt.human_bytes(freed)}); paths are relative to /{RAW_ROOT}. "
            "Nothing has been changed in Dropbox.")
    return 0


# ── argparse wiring (called from singine.command) ────────────────────────────

def register(photo_sub) -> None:
    lib = str(pt.home_file("raw-library.tsv"))

    p = photo_sub.add_parser("raw-index", help="List photos/videos in Dropbox /00-RAW as library TSV")
    p.add_argument("--origin", help="only icloud | google-photos | disk | inbox | unknown")
    p.add_argument("--under", help="only below this subfolder of 00-RAW")
    p.set_defaults(func=cmd_raw_index)

    p = photo_sub.add_parser("raw-thumbs", help="Fetch Dropbox previews for raw-library.tsv (for hash/serve)")
    p.add_argument("library", nargs="?", default=lib)
    p.add_argument("--size", default="w256h256", help="Dropbox thumbnail size (default w256h256)")
    p.add_argument("--workers", type=int, default=8)
    p.add_argument("--force", action="store_true", help="re-fetch previews that already exist")
    p.set_defaults(func=cmd_raw_thumbs)

    p = photo_sub.add_parser("raw-plan", help="Turn review decisions into proposed moves/deletes (read-only)")
    p.add_argument("library", nargs="?", default=lib)
    p.set_defaults(func=cmd_raw_plan)
