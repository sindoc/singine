"""Tests for singine.review_site - silkpage review site, API guards, plan. No network, no writes."""

import http.client
import shutil
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from singine import review_site as rs


def entry(name, kind, h=None, size=100, cm="2026-01-05T10:00:00Z", folder=""):
    rel = f"{folder}/{name}" if folder else name
    return {"id": "id:" + rel.replace("/", "_"), "name": name, "rel_path": rel, "kind": kind, "origin": "disk",
            "content_hash": h or "h-" + rel, "size": size, "client_modified": cm, "server_modified": cm}


ENTRIES = [
    entry("Screenshot 2026-11-03 at 13.32.50.jpeg", "photo", h="TWIN"),
    entry("Screenshot 2026-11-03 at 13.32.50 (1).jpeg", "photo", h="TWIN"),
    entry("IMG_0001.HEIC", "photo", folder="icloud"),
    entry("IMG_0001.AAE", "sidecar", folder="icloud"),
    entry("orphan.json", "document"),
    entry("statement.pdf", "document"),
    entry("plan.docx", "document"),
    entry("notes.txt", "document"),
    entry("empty.txt", "document", size=0),
    entry("page.html", "document"),
    entry("song.mp3", "audio"),
    entry("clip.mov", "video"),
    entry("bundle.zip", "archive"),
]


class ItemsTest(unittest.TestCase):
    def setUp(self):
        self.items = {i["name"]: i for i in rs.review_items(
            ENTRIES, [("*statement*.pdf", "Documents/Finance")], "/00-RAW")}

    def test_every_file_except_owned_sidecars(self):
        self.assertNotIn("IMG_0001.AAE", self.items, "a sidecar follows its photo")
        self.assertEqual(len(self.items), len(ENTRIES) - 1)

    def test_suggestions(self):
        i = self.items
        twins = [i["Screenshot 2026-11-03 at 13.32.50.jpeg"], i["Screenshot 2026-11-03 at 13.32.50 (1).jpeg"]]
        self.assertEqual(sorted(t["suggest"] for t in twins), ["delete", "keep"])
        self.assertEqual(i["IMG_0001.HEIC"]["target"], "Photos/2026/01")
        self.assertEqual((i["statement.pdf"]["suggest"], i["statement.pdf"]["target"]), ("keep", "Documents/Finance"))
        self.assertEqual(i["empty.txt"]["suggest"], "delete")
        self.assertEqual(i["plan.docx"]["suggest"], "")
        self.assertEqual(i["clip.mov"]["queue"], "photos")
        self.assertEqual(i["bundle.zip"]["queue"], "other")
        self.assertEqual(i["IMG_0001.HEIC"]["path"], "/00-RAW/icloud/IMG_0001.HEIC")

    def test_target_validation(self):
        t = rs.DEFAULT_TARGETS
        self.assertTrue(rs.target_allowed("Photos/2026/01", t))
        self.assertTrue(rs.target_allowed("documents/finance", t))
        self.assertTrue(rs.target_allowed("", t))
        for bad in ("Secret", "Photos/../Secret", "/etc", "Photosx/1", "Documents"):
            self.assertFalse(rs.target_allowed(bad, t), bad)


@unittest.skipUnless(shutil.which("xsltproc") and (rs.SITE_TEMPLATES / "site.xsl").exists(),
                     "needs xsltproc and silkpage's file-review templates")
class SiteTest(unittest.TestCase):
    def test_source_and_render(self):
        items = rs.review_items(ENTRIES, [], "/00-RAW")
        with tempfile.TemporaryDirectory() as t:
            src, out = Path(t) / "src", Path(t) / "site"
            pages = rs.write_source(items, src, rs.DEFAULT_TARGETS, page_size=5)
            self.assertEqual(pages, ["photos-001", "documents-001", "documents-002", "audio-001", "other-001"])
            layout = (src / "layout.xml").read_text()
            self.assertIn('param="target" value="Documents/Finance" altval="3"', layout)
            page = (src / "queues" / "documents-001.xml").read_text()
            self.assertIn("<webpage", page)
            self.assertIn('<sidebar role="item-metadata">', page)
            self.assertTrue(rs.render(src, out))
            html = (out / "photos-001" / "index.html").read_text()
            self.assertIn('data-next="/documents-001/index.html"', html)
            self.assertIn('class="content video"', html)
            self.assertIn("data-src=\"/api/thumb/", html)
            docs = (out / "documents-001" / "index.html").read_text() + (out / "documents-002" / "index.html").read_text()
            self.assertIn("/api/preview/", docs)          # docx via Dropbox preview
            self.assertIn('class="content text"', docs)   # txt / html shown as text
            self.assertIn("<iframe", docs)                # pdf
            self.assertIn('data-total="12"', html)
            self.assertTrue((out / "review.js").exists() and (out / "index.html").exists())


class ApiTest(unittest.TestCase):
    """Real HTTP against the handler with a fake Dropbox client."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = mock.patch.object(rs, "HOME", Path(self.tmp.name))
        self.patch.start()
        site = Path(self.tmp.name) / "site"
        site.mkdir()
        (site / "index.html").write_text("<p>ok</p>")
        self.items = {it["uuid"]: {k: str(v) for k, v in it.items()}
                      for it in rs.review_items(ENTRIES, [], "/00-RAW")}
        self.uid = {it["name"]: u for u, it in self.items.items()}
        client = mock.Mock()
        client.read_bytes.return_value = b"<script>alert(1)</script>"
        client.read_head.return_value = b"hello"
        client.temporary_link.return_value = "https://dl.example/clip"
        client.preview.return_value = (b"<table/>", "text/html")
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), None)
        port = self.server.server_address[1]
        self.server.RequestHandlerClass = rs.make_handler(site, self.items, client, rs.DEFAULT_TARGETS, port)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.port = port

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.patch.stop()
        self.tmp.cleanup()

    def req(self, method, path, body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port)
        c.request(method, path, body=body, headers=headers or {})
        r = c.getresponse()
        data = r.read()
        c.close()
        return r.status, dict(r.getheaders()), data

    def test_decisions_roundtrip_and_guards(self):
        u = self.uid["IMG_0001.HEIC"]
        ok = {"X-Review": "1"}
        self.assertEqual(self.req("POST", "/api/decisions", f"{u}\tkeep\tPhotos/2026/01")[0], 403)
        self.assertEqual(self.req("GET", "/api/decisions", headers={"Host": "evil:1"})[0], 403)
        self.assertEqual(self.req("POST", "/api/decisions", f"{u}\tkeep\t../x", ok)[0], 400)
        self.assertEqual(self.req("POST", "/api/decisions", f"nope\tkeep\t", ok)[0], 400)
        self.assertEqual(self.req("POST", "/api/decisions", f"{u}\tkeep\tPhotos/2026/01", ok)[0], 200)
        self.assertEqual(self.req("POST", "/api/decisions", f"{u}\tdelete\tPhotos", ok)[0], 200)
        status, _, body = self.req("GET", "/api/decisions")
        self.assertEqual(body.decode(), f"{u}\tdelete\t\n", "last decision wins; delete carries no target")

    def test_content_is_safe(self):
        _, h, body = self.req("GET", f"/api/content/{self.uid['page.html']}")
        self.assertTrue(h["Content-Type"].startswith("text/plain"))
        self.assertEqual(h.get("Content-Security-Policy"), "sandbox")
        self.assertEqual(h.get("X-Content-Type-Options"), "nosniff")
        status, h, _ = self.req("GET", f"/api/content/{self.uid['clip.mov']}")
        self.assertEqual((status, h["Location"]), (302, "https://dl.example/clip"))
        _, h, _ = self.req("GET", f"/api/preview/{self.uid['plan.docx']}")
        self.assertEqual(h.get("Content-Security-Policy"), "sandbox")
        text = self.req("GET", "/api/text/" + self.uid["notes.txt"])[2]
        self.assertTrue(text.startswith(b"hello") and b"first 256 KB shown" in text, "truncation is flagged")
        self.assertEqual(self.req("GET", "/api/thumb/x?size=w2048h1536")[0], 404)
        self.assertEqual(self.req("GET", f"/api/thumb/{self.uid['clip.mov']}?size=huge")[0], 400)


class PlanTest(unittest.TestCase):
    def test_plan(self):
        items = [{k: str(v) for k, v in it.items()} for it in rs.review_items(ENTRIES, [], "/00-RAW")]
        uid = {it["name"]: it["uuid"] for it in items}
        decisions = {
            uid["IMG_0001.HEIC"]: {"decision": "keep", "target": "Photos/2026/01"},
            uid["Screenshot 2026-11-03 at 13.32.50.jpeg"]: {"decision": "keep", "target": "Photos/2026/11"},
            uid["page.html"]: {"decision": "delete", "target": ""},
            uid["notes.txt"]: {"decision": "keep", "target": ""},
            uid["song.mp3"]: {"decision": "skip", "target": ""},
        }
        rows, counts = rs.plan_rows(items, decisions, {"icloud/IMG_0001.AAE": "AAEHASH"}, "/00-RAW")
        by = {(r["action"], r["from_path"]): r for r in rows}
        self.assertEqual(by[("move", "/00-RAW/icloud/IMG_0001.HEIC")]["to_path"], "/Photos/2026/01/IMG_0001.HEIC")
        side = by[("move", "/00-RAW/icloud/IMG_0001.AAE")]
        self.assertEqual((side["to_path"], side["content_hash"]), ("/Photos/2026/01/IMG_0001.AAE", "AAEHASH"))
        self.assertIn("identical to kept", by[("delete", "/00-RAW/Screenshot 2026-11-03 at 13.32.50 (1).jpeg")]["reason"])
        self.assertIn(("delete", "/00-RAW/page.html"), by)
        self.assertEqual(counts["kept in place"], 1)
        self.assertEqual(counts["skipped"], 1)
        self.assertTrue(all(r["content_hash"] for r in rows), "every row carries the reviewed hash")


if __name__ == "__main__":
    unittest.main()
