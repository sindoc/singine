"""Tests for singine.photo_triage - the parts that decide what gets deleted."""

import hashlib
import io
import struct
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from singine import photo_triage as pt


def lib_row(uuid, taken, **kw):
    row = {"uuid": uuid, "taken_utc": taken, "kind": "photo", "bytes": "1000",
           "width": "800", "height": "600", "duration": "", "favorite": "0",
           "score": "0.5", "burst": "", "cloud_only": "0", "filename": uuid + ".JPG",
           "preview": ""}
    row.update({k: str(v) for k, v in kw.items()})
    return row


def write_bmp(path, grey_rows):
    """Write a 24-bit bottom-up BMP from rows of grey values (top row first)."""
    height, width = len(grey_rows), len(grey_rows[0])
    row_size = (width * 3 + 3) & ~3
    pixels = b""
    for row in reversed(grey_rows):
        line = b"".join(bytes([v, v, v]) for v in row)
        pixels += line + b"\0" * (row_size - len(line))
    header = struct.pack("<2sIHHI", b"BM", 54 + len(pixels), 0, 0, 54)
    info = struct.pack("<IiiHHIIiiII", 40, width, height, 1, 24, 0, len(pixels), 0, 0, 0, 0)
    path.write_bytes(header + info + pixels)


class TsvTest(unittest.TestCase):
    def test_round_trip_and_tabs_are_cleaned(self):
        out = io.StringIO()
        pt.write_tsv([{"a": "x\ty", "b": "line\nbreak"}], ["a", "b"], out)
        rows = list(pt.read_tsv(io.StringIO(out.getvalue())))
        self.assertEqual(rows, [{"a": "x y", "b": "line break"}])

    def test_latest_row_wins(self):
        rows = [{"uuid": "u1", "decision": "delete"}, {"uuid": "u1", "decision": "keep"}]
        self.assertEqual(pt.latest(rows)["u1"]["decision"], "keep")


class HashTest(unittest.TestCase):
    def test_bmp_orientation_and_dhash(self):
        with tempfile.TemporaryDirectory() as tmp:
            bmp = Path(tmp) / "x.bmp"
            # every row brightens left to right -> every bit is 1
            write_bmp(bmp, [[i * 20 for i in range(9)] for _ in range(8)])
            grey = pt.read_bmp_grey(bmp)
            self.assertEqual(len(grey), 8)
            self.assertEqual(pt.dhash(grey), "ffffffffffffffff")
            # top row only brightens: bottom-up storage must be undone
            write_bmp(bmp, [[i * 20 for i in range(9)]] + [[100] * 9] * 7)
            self.assertEqual(pt.dhash(pt.read_bmp_grey(bmp)), "ff00000000000000")

    def test_hamming(self):
        self.assertEqual(pt.hamming("0000000000000000", "000000000000000f"), 4)

    def test_dropbox_content_hash(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "f"
            data = b"a" * (4 * 1024 * 1024 + 10)    # two blocks
            f.write_bytes(data)
            blocks = hashlib.sha256(data[:4 * 1024 * 1024]).digest() + \
                hashlib.sha256(data[4 * 1024 * 1024:]).digest()
            self.assertEqual(pt.dropbox_content_hash(f), hashlib.sha256(blocks).hexdigest())


class GroupTest(unittest.TestCase):
    def test_similar_shots_close_in_time_group_and_best_is_picked(self):
        library = [
            lib_row("big", "2019-01-01T10:00:00Z", width=4000, height=3000, score=0.4),
            lib_row("small", "2019-01-01T10:00:05Z", width=1000, height=750, score=0.9),
            lib_row("other", "2019-01-01T10:00:10Z"),
            lib_row("later", "2019-01-01T11:00:00Z"),
        ]
        hashes = {"big": "ffff000000000000", "small": "ffff000000000001",
                  "other": "0000ffffffff0000", "later": "ffff000000000000"}
        rows = list(pt.group_rows(library, hashes, window=120, distance=10))
        by = {r["uuid"]: r for r in rows}
        self.assertEqual(by["big"]["group"], by["small"]["group"])
        self.assertNotEqual(by["big"]["group"], by["other"]["group"])
        self.assertNotEqual(by["big"]["group"], by["later"]["group"])   # outside window
        self.assertEqual(by["big"]["pick"], 1)     # full resolution beats a higher score
        self.assertEqual(by["small"]["pick"], 0)

    def test_favourite_always_wins_and_kinds_never_mix(self):
        library = [
            lib_row("a", "2019-01-01T10:00:00Z", score=0.9),
            lib_row("fav", "2019-01-01T10:00:01Z", favorite=1, score=0.1),
            lib_row("clip", "2019-01-01T10:00:02Z", kind="video"),
        ]
        hashes = {"a": "0" * 16, "fav": "0" * 16, "clip": "0" * 16}
        by = {r["uuid"]: r for r in pt.group_rows(library, hashes, 120, 10)}
        self.assertEqual(by["fav"]["pick"], 1)
        self.assertNotEqual(by["clip"]["group"], by["a"]["group"])


class PurgeSafetyTest(unittest.TestCase):
    """A keeper may only be deleted from Photos once Dropbox holds every file."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = mock.patch.object(pt, "HOME", Path(self.tmp.name))
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def ledger(self, name, cols, rows):
        pt.append_tsv(pt.home_file(name), cols, rows)

    def test_only_rejects_and_fully_verified_keepers_are_purged(self):
        self.ledger("decisions.tsv", pt.DECISION_COLS, [
            {"uuid": "rej", "decision": "delete"},
            {"uuid": "ok", "decision": "keep"},
            {"uuid": "half", "decision": "keep"},
            {"uuid": "never", "decision": "keep"},
            {"uuid": "skipped", "decision": "skip"},
        ])
        self.ledger("idmap.tsv", pt.IDMAP_COLS, [
            {"source_id": "ok", "dropbox_path": "Photos/2019/01/ok.heic"},
            {"source_id": "half", "dropbox_path": "Photos/2019/01/half.heic"},
            {"source_id": "half", "dropbox_path": "Photos/2019/01/half_edited.jpeg"},
        ])
        self.ledger("verified.tsv", pt.VERIFIED_COLS, [
            {"uuid": "ok", "dropbox_path": "Photos/2019/01/ok.heic", "status": "ok"},
            {"uuid": "half", "dropbox_path": "Photos/2019/01/half.heic", "status": "ok"},
            {"uuid": "half", "dropbox_path": "Photos/2019/01/half_edited.jpeg", "status": "missing"},
        ])
        queued = {r["uuid"]: r["reason"] for r in pt.purge_candidates()}
        self.assertEqual(queued, {"rej": "rejected", "ok": "archived"})

    def test_latest_verification_wins_and_purged_are_not_repeated(self):
        self.ledger("decisions.tsv", pt.DECISION_COLS, [{"uuid": "u", "decision": "keep"}])
        self.ledger("idmap.tsv", pt.IDMAP_COLS, [{"source_id": "u", "dropbox_path": "P/u"}])
        self.ledger("verified.tsv", pt.VERIFIED_COLS, [
            {"uuid": "u", "dropbox_path": "P/u", "status": "ok"},
            {"uuid": "u", "dropbox_path": "P/u", "status": "mismatch"},
        ])
        self.assertEqual(pt.purge_candidates(), [])
        self.ledger("verified.tsv", pt.VERIFIED_COLS,
                    [{"uuid": "u", "dropbox_path": "P/u", "status": "ok"}])
        self.assertEqual(len(pt.purge_candidates()), 1)
        self.ledger("purged.tsv", pt.PURGED_COLS, [{"uuid": "u", "reason": "archived"}])
        self.assertEqual(pt.purge_candidates(), [])


if __name__ == "__main__":
    unittest.main()
