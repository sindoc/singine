"""Tests for the Dropbox /00-RAW intake: photo raw-* stages, API verify, inbox review.

No network: the connector's client/catalog are replaced with fakes.
"""

import io
import mailbox
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from singine import dropbox_bridge, inbox_intake as ib, photo_raw as pr, photo_triage as pt


def entry(name, kind="photo", origin="disk", h=None, cm="2026-11-03T10:00:00Z", size=100, folder=""):
    rel = f"{folder}/{name}" if folder else name
    return {"id": "id:" + name.replace(" ", "_"), "name": name, "rel_path": rel, "kind": kind,
            "origin": origin, "content_hash": h or ("h-" + name), "client_modified": cm,
            "server_modified": cm, "size": size}


def eml(msg_id, sender, subject="hi", date="Tue, 03 Nov 2026 10:00:00 +0100", extra=""):
    return (f"Message-ID: <{msg_id}>\r\nFrom: Someone <{sender}>\r\nTo: me@example.org\r\n"
            f"Subject: {subject}\r\nDate: {date}\r\n{extra}\r\nbody\r\n").encode()


class ConnectorPresent(unittest.TestCase):
    def test_connector_importable(self):
        self.assertTrue(hasattr(dropbox_bridge.connector(), "RootClient"))


class RawIndexTest(unittest.TestCase):
    def test_twins_share_burst_and_earliest_time_and_name_dates_win(self):
        rows = pr.raw_rows([
            entry("Screenshot 2026-11-03 at 13.32.50.jpeg", h="H"),
            entry("Screenshot 2026-11-03 at 13.32.50 (1).jpeg", h="H"),
            entry("IMG_0856.jpg", origin="icloud", h="I", cm="2026-07-31T07:56:23Z"),
            entry("notes.pdf", kind="document"),
        ])
        self.assertEqual(len(rows), 3, "documents are not media")
        twins = [r for r in rows if r["content_hash"] == "H"]
        self.assertEqual({r["burst"] for r in twins}, {"dup-H"})
        self.assertEqual({r["taken_utc"] for r in twins}, {"2026-11-03T13:32:50Z"})
        icloud = next(r for r in rows if r["origin"] == "icloud")
        self.assertEqual((icloud["taken_utc"], icloud["burst"]), ("2026-07-31T07:56:23Z", ""))
        self.assertTrue(icloud["uuid"].startswith("dbx-") and ":" not in icloud["uuid"])
        self.assertTrue(set(pt.LIBRARY_COLS) <= set(rows[0]))

    def test_twins_group_together_even_when_far_apart_in_time(self):
        rows = pr.raw_rows([entry("a.jpg", h="H", cm="2020-01-01T00:00:00Z"),
                            entry("b.jpg", h="H", cm="2026-01-01T00:00:00Z")])
        lib = [{k: str(v) for k, v in r.items()} for r in rows]
        groups = list(pt.group_rows(lib, {}, window=120, distance=10))
        self.assertEqual(len({g["group"] for g in groups}), 1)


class RawPlanTest(unittest.TestCase):
    def lib(self):
        rows = pr.raw_rows([
            entry("keep.HEIC", h="K", folder="icloud", cm="2019-03-05T10:00:00Z"),
            entry("twin.jpg", h="K", folder="takeout", cm="2019-03-05T10:00:00Z"),
            entry("bad.jpg", h="B", folder="takeout"),
            entry("later.jpg", h="L"),
            entry("x/same.jpg", h="S1", cm="2019-03-01T00:00:00Z"),
            entry("y/same.jpg", h="S2", cm="2019-03-02T00:00:00Z"),
        ])
        return [{k: str(v) for k, v in r.items()} for r in rows]

    def test_plan(self):
        lib = self.lib()
        uid = {r["rel_path"]: r["uuid"] for r in lib}
        decisions = {uid["icloud/keep.HEIC"]: {"decision": "keep"},
                     uid["takeout/bad.jpg"]: {"decision": "delete"},
                     uid["x/same.jpg"]: {"decision": "keep"},
                     uid["y/same.jpg"]: {"decision": "keep"},
                     uid["later.jpg"]: {"decision": "skip"}}
        sidecars = ["icloud/keep.AAE", "takeout/bad.jpg.json", "takeout/unrelated.json"]
        plan = {(r["rel_path"], r["action"]): r for r in pr.plan_rows(lib, decisions, sidecars)}

        self.assertEqual(plan[("icloud/keep.HEIC", "move")]["target"], "Photos/2019/03/keep.HEIC")
        self.assertEqual(plan[("icloud/keep.AAE", "move")]["target"], "Photos/2019/03/keep.AAE")
        self.assertIn("duplicate of kept icloud/keep.HEIC", plan[("takeout/twin.jpg", "delete")]["reason"])
        self.assertEqual(plan[("takeout/bad.jpg", "delete")]["reason"], "rejected")
        self.assertIn(("takeout/bad.jpg.json", "delete"), plan)
        self.assertNotIn("later.jpg", {k[0] for k in plan}, "skip leaves the file alone")
        self.assertNotIn("takeout/unrelated.json", {k[0] for k in plan})
        a, b = plan[("x/same.jpg", "move")]["target"], plan[("y/same.jpg", "move")]["target"]
        self.assertNotEqual(a.lower(), b.lower(), "same-name keepers must not collide")


class VerifyViaApiTest(unittest.TestCase):
    def test_api_preferred_and_case_insensitive(self):
        with tempfile.TemporaryDirectory() as t, \
                mock.patch.object(pt, "HOME", Path(t)), \
                mock.patch.object(dropbox_bridge, "remote_hashes_api",
                                  return_value={"Photos/2019/03/IMG_1.HEIC": "abc"}), \
                mock.patch.object(pt, "remote_hashes", side_effect=AssertionError("rclone used")):
            pt.append_tsv(Path(t) / "idmap.tsv", pt.IDMAP_COLS,
                          [{"source_id": "u1", "dropbox_path": "photos/2019/03/img_1.heic", "dropbox_hash": "abc"},
                           {"source_id": "u2", "dropbox_path": "Photos/2019/03/gone.jpg", "dropbox_hash": "x"}])
            with redirect_stdout(io.StringIO()):
                rc = pt.cmd_verify(SimpleNamespace(via="auto", remote="dropbox"))
            status = {r["uuid"]: r["status"] for r in pt.read_tsv(Path(t) / "verified.tsv")}
        self.assertEqual(rc, 0)
        self.assertEqual(status, {"u1": "ok", "u2": "missing"})

    def test_falls_back_to_rclone_when_not_logged_in(self):
        with mock.patch.object(dropbox_bridge, "remote_hashes_api",
                               side_effect=dropbox_bridge.ConnectorUnavailable("not logged in")), \
                mock.patch.object(pt.shutil, "which", return_value="/usr/bin/rclone"), \
                mock.patch.object(pt, "remote_hashes", return_value={"a": "b"}):
            self.assertEqual(pt.remote_hashes_for("auto", "dropbox"), ({"a": "b"}, "rclone"))
            with self.assertRaises(RuntimeError):
                pt.remote_hashes_for("api", "dropbox")


class InboxParseTest(unittest.TestCase):
    def test_eml_row(self):
        raw = eml("abc@x", "News@Letters.example.com", "Deals",
                  extra="List-Id: <deals.letters.example.com>\r\n"
                        "List-Unsubscribe: <mailto:u@x>, <https://x/u>\r\n")
        r = ib.message_row(raw, "inbox/a.eml", 0, "inbox")
        self.assertEqual((r["from_addr"], r["domain"]), ("news@letters.example.com", "letters.example.com"))
        self.assertEqual(r["date_utc"], "2026-11-03T09:00:00Z")
        self.assertEqual((r["list_id"], r["unsubscribe"]), ("deals.letters.example.com", "mailto:u@x"))
        self.assertEqual(r["message_id"], "abc@x")
        self.assertTrue(r["msg"].startswith("m-"))

    def test_bad_date_and_emlx(self):
        raw = eml("q@x", "a@b.c", date="not a date")
        self.assertEqual(ib.message_row(raw, "f.eml", 0, "inbox")["date_utc"], "")
        emlx = f"{len(raw)}\n".encode() + raw + b"<?xml version='1.0'?><plist/>"
        self.assertEqual(ib.emlx_payload(emlx), raw)

    def test_mbox_iteration(self):
        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / "x.mbox"
            box = mailbox.mbox(str(p))
            for i in range(3):
                box.add(mailbox.mboxMessage(eml(f"m{i}@x", "a@b.c")))
            box.close()
            ids = [ib.message_row(raw, "x.mbox", i, "inbox")["message_id"] for i, raw in ib.iter_messages(p, ".mbox")]
        self.assertEqual(ids, ["m0@x", "m1@x", "m2@x"])


class InboxDecisionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = mock.patch.object(ib, "HOME", Path(self.tmp.name))
        self.patch.start()
        msgs = [ib.message_row(eml("1@x", "promo@shop.com", extra="List-Id: <promo.shop.com>\r\n"), "a.mbox", 0, "inbox"),
                ib.message_row(eml("2@x", "friend@shop.com"), "a.mbox", 1, "inbox"),
                ib.message_row(eml("3@x", "boss@work.org"), "b.eml", 0, "inbox"),
                ib.message_row(eml("1@x", "promo@shop.com"), "c.eml", 0, "inbox")]  # duplicate of 1@x
        with open(ib.home_file("messages.tsv"), "w") as fh:
            pt.write_tsv(msgs, ib.MESSAGE_COLS, fh)

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def decide(self, decision, by, *keys):
        ib.cmd_decide(SimpleNamespace(decision=decision, by=by, keys=list(keys)))

    def test_precedence_and_duplicates(self):
        self.decide("delete", "domain", "SHOP.com")
        self.decide("keep", "sender", "friend@shop.com")
        plan = {(r["source_file"], r["source_index"]): r for r in ib.plan(list(ib._messages()), ib.load_rules())}
        self.assertEqual(plan[("a.mbox", "0")]["decision"], "delete")
        self.assertEqual(plan[("a.mbox", "1")]["decision"], "keep", "sender beats domain")
        self.assertEqual(plan[("b.eml", "0")]["decision"], "undecided")
        self.assertTrue(plan[("c.eml", "0")]["reason"].startswith("duplicate of a.mbox#0"))
        # last decision for a key wins
        self.decide("keep", "domain", "shop.com")
        self.assertEqual(ib.rule_for(dict(ib._messages()[0]), ib.load_rules())[0], "keep")

    def test_export_mbox_keeps_kept_and_undecided_without_duplicates(self):
        cache = ib.home_file("cache")
        cache.mkdir()
        box = mailbox.mbox(str(cache / "HA.mbox"))
        for m in (eml("1@x", "promo@shop.com", extra="List-Id: <promo.shop.com>\r\n"), eml("2@x", "friend@shop.com")):
            box.add(mailbox.mboxMessage(m))
        box.close()
        (cache / "HB.eml").write_bytes(eml("3@x", "boss@work.org"))
        (cache / "HC.eml").write_bytes(eml("1@x", "promo@shop.com"))
        catalog = mock.Mock()
        catalog.files.return_value = [{"rel_path": p, "content_hash": h}
                                      for p, h in (("a.mbox", "HA"), ("b.eml", "HB"), ("c.eml", "HC"))]
        self.decide("delete", "list", "promo.shop.com")
        out = Path(self.tmp.name) / "clean.mbox"
        with mock.patch.object(ib, "open_catalog", return_value=catalog):
            rc = ib.cmd_export_mbox(SimpleNamespace(output=str(out), only_keep=False, append=False))
            self.assertEqual(rc, 0)
            ids = sorted(m["Message-ID"] for m in mailbox.mbox(str(out)))
            self.assertEqual(ids, ["<2@x>", "<3@x>"])
            self.assertEqual(ib.cmd_export_mbox(SimpleNamespace(output=str(out), only_keep=False, append=False)), 2,
                             "refuses to overwrite")


class BridgeTest(unittest.TestCase):
    def test_missing_connector_degrades_to_error_command(self):
        import argparse
        p = argparse.ArgumentParser()
        sub = p.add_subparsers()
        with mock.patch.object(dropbox_bridge, "connector",
                               side_effect=dropbox_bridge.ConnectorUnavailable("not found")):
            dropbox_bridge.register(sub)
        args = p.parse_args(["dropbox"])
        with redirect_stdout(io.StringIO()), mock.patch("sys.stderr", io.StringIO()):
            self.assertEqual(args.func(args), 2)


if __name__ == "__main__":
    unittest.main()
