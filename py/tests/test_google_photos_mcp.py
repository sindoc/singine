"""
Tests for singine-mcp-google-photos MCP server.

Two suites run from one file:
  MockSuite  — always runs; uses an in-process HTTP server that mimics the
               Google Photos REST API.  No credentials required.
  LiveSuite  — skipped unless SINGINE_TEST_LIVE=1 AND real credentials exist
               at ~/.singine/google-photos-client-secret.json.

Run mock suite only (default):
    pytest py/tests/test_google_photos_mcp.py

Run live suite too:
    SINGINE_TEST_LIVE=1 pytest py/tests/test_google_photos_mcp.py

The mock server is self-contained: it needs no external process, no network
access, and no Google credentials.  It serves the same JSON shapes the real
Photos Library API returns, so tests verify the server's parsing and
decision logic directly.
"""

from __future__ import annotations

import csv
import hashlib
import json
import os
import sys
import tempfile
import threading
import types
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

# ---------------------------------------------------------------------------
# Import the MCP server module under test
# ---------------------------------------------------------------------------

_MCP_SRC = Path(__file__).parents[2] / "io.lutino.mcp" / "mcp-google-photos" / "src"
if str(_MCP_SRC) not in sys.path:
    sys.path.insert(0, str(_MCP_SRC))

import server as _gp  # noqa: E402  (must come after sys.path tweak)

# ---------------------------------------------------------------------------
# Fake credentials (bypasses OAuth entirely in mock tests)
# ---------------------------------------------------------------------------

class _FakeCredentials:
    token = "fake-bearer-token-for-testing"
    scopes = frozenset(_gp._SCOPES)
    valid = True
    expired = False
    refresh_token = None


# ---------------------------------------------------------------------------
# Mock Google Photos HTTP server
# ---------------------------------------------------------------------------

# Fixed dataset — keeps tests deterministic
_ALBUMS = [
    {
        "id": "album-001",
        "title": "Family 2022",
        "mediaItemsCount": "3",
        "productUrl": "https://photos.google.com/album/album-001",
    },
    {
        "id": "album-002",
        "title": "Scenery",
        "mediaItemsCount": "2",
        "productUrl": "https://photos.google.com/album/album-002",
    },
]

# album-001 contains photo-001, photo-002, photo-003
# album-002 contains photo-004, photo-005
_ALBUM_ITEMS = {
    "album-001": {"photo-001", "photo-002", "photo-003"},
    "album-002": {"photo-004", "photo-005"},
}

# Deterministic fake JPEG content keyed by photo id
def _fake_jpeg(photo_id: str) -> bytes:
    # Minimal valid JPEG wrapper around a predictable payload
    payload = f"FAKE-JPEG-{photo_id}".encode()
    return b"\xff\xd8\xff\xe0" + payload + b"\xff\xd9"


def _make_item(
    photo_id: str,
    filename: str,
    year: int,
    month: int,
    day: int,
    base_url_prefix: str,
) -> dict:
    return {
        "id": photo_id,
        "filename": filename,
        "mimeType": "image/jpeg",
        "baseUrl": f"{base_url_prefix}/download/{photo_id}",
        "productUrl": f"https://photos.google.com/photo/{photo_id}",
        "mediaMetadata": {
            "creationTime": f"{year:04d}-{month:02d}-{day:02d}T12:00:00Z",
            "width": "4000",
            "height": "3000",
            "photo": {
                "cameraMake": "Canon",
                "cameraModel": "EOS R",
                "focalLength": 50.0,
                "apertureFNumber": 1.8,
                "isoEquivalent": 400,
                "exposureTime": "0.001s",
            },
        },
    }


class MockGooglePhotosServer:
    """Minimal in-process HTTP server that mimics the Photos Library REST API."""

    def __init__(self) -> None:
        self._server: HTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.port: int = 0

    # ------------------------------------------------------------------ start/stop

    def start(self) -> None:
        mock = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):  # silence request logs during tests
                pass

            def _send_json(self, body: dict, status: int = 200) -> None:
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _send_bytes(self, data: bytes, mime: str = "image/jpeg") -> None:
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _media_items(self) -> list[dict]:
                prefix = f"http://127.0.0.1:{mock.port}"
                return [
                    _make_item("photo-001", "family_christmas.jpg", 2022, 12, 25, prefix),
                    _make_item("photo-002", "birthday_party.jpg", 2022, 6, 15, prefix),
                    _make_item("photo-003", "family_beach.jpg", 2022, 8, 10, prefix),
                    _make_item("photo-004", "mountain_sunset.jpg", 2021, 9, 3, prefix),
                    _make_item("photo-005", "city_skyline.jpg", 2021, 11, 20, prefix),
                ]

            def _index_by_id(self) -> dict[str, dict]:
                return {item["id"]: item for item in self._media_items()}

            # ---- GET routing

            def do_GET(self) -> None:
                parsed = urllib.parse.urlparse(self.path)
                path = parsed.path

                # Download route: /download/{id}  or  /download/{id}=d  or  /download/{id}=dv
                if path.startswith("/download/"):
                    raw_id = path[len("/download/"):]
                    photo_id = raw_id.split("=")[0]  # strip =d / =dv suffix
                    self._send_bytes(_fake_jpeg(photo_id))
                    return

                # Albums: GET /v1/albums
                if path == "/v1/albums":
                    prefix = f"http://127.0.0.1:{mock.port}"
                    albums = [
                        {**a, "coverPhotoBaseUrl": f"{prefix}/download/{a['id']}-cover"}
                        for a in _ALBUMS
                    ]
                    self._send_json({"albums": albums})
                    return

                # Single media item: GET /v1/mediaItems/{id}
                if path.startswith("/v1/mediaItems/"):
                    photo_id = path[len("/v1/mediaItems/"):]
                    item = self._index_by_id().get(photo_id)
                    if item:
                        self._send_json(item)
                    else:
                        self._send_json({"error": {"code": 404, "message": "Not found"}}, 404)
                    return

                self._send_json({"error": "unknown route"}, 404)

            # ---- POST routing

            def do_POST(self) -> None:
                parsed = urllib.parse.urlparse(self.path)
                path = parsed.path

                length = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(length)) if length else {}

                # Media search: POST /v1/mediaItems:search
                if path == "/v1/mediaItems:search":
                    items = self._media_items()

                    # Filter by albumId
                    album_id = body.get("albumId")
                    if album_id:
                        allowed = _ALBUM_ITEMS.get(album_id, set())
                        items = [i for i in items if i["id"] in allowed]

                    # Filter by date range (dateFilter.dates[0])
                    date_filter = (
                        body.get("filters", {}).get("dateFilter", {}).get("dates", [{}])[0]
                        if body.get("filters")
                        else {}
                    )
                    start = date_filter.get("startDate")
                    end = date_filter.get("endDate")

                    def _date_tuple(item: dict) -> tuple[int, int, int]:
                        ct = item["mediaMetadata"]["creationTime"]  # "YYYY-MM-DDT..."
                        parts = ct[:10].split("-")
                        return int(parts[0]), int(parts[1]), int(parts[2])

                    if start:
                        sy, sm, sd = start["year"], start["month"], start["day"]
                        items = [i for i in items if _date_tuple(i) >= (sy, sm, sd)]
                    if end:
                        ey, em, ed = end["year"], end["month"], end["day"]
                        items = [i for i in items if _date_tuple(i) <= (ey, em, ed)]

                    page_size = body.get("pageSize", 100)
                    items = items[:page_size]
                    self._send_json({"mediaItems": items})
                    return

                self._send_json({"error": "unknown route"}, 404)

        self._server = HTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._server:
            self._server.shutdown()

    @property
    def api_base(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"


# ---------------------------------------------------------------------------
# Helper: patch/unpatch the server module for a test class
# ---------------------------------------------------------------------------

class _MockContext:
    """Context that redirects the MCP server to the mock and fakes credentials."""

    def __init__(self, staging_dir: str) -> None:
        self._mock = MockGooglePhotosServer()
        self._staging_dir = staging_dir
        self._saved: dict = {}

    def start(self) -> MockGooglePhotosServer:
        self._mock.start()
        self._saved = {
            "_API_BASE": _gp._API_BASE,
            "_load_credentials": _gp._load_credentials,
            "_STAGING_DIR": _gp._STAGING_DIR,
            "_DELETION_MANIFEST_CSV": _gp._DELETION_MANIFEST_CSV,
            "_CREDENTIALS_FILE": _gp._CREDENTIALS_FILE,
            "_TOKEN_FILE": _gp._TOKEN_FILE,
        }
        _gp._API_BASE = self._mock.api_base
        _gp._load_credentials = lambda: _FakeCredentials()
        _gp._STAGING_DIR = Path(self._staging_dir) / "staging"
        _gp._DELETION_MANIFEST_CSV = Path(self._staging_dir) / "deletion-manifest.csv"
        _gp._CREDENTIALS_FILE = Path(self._staging_dir) / "fake-credentials.json"
        _gp._TOKEN_FILE = Path(self._staging_dir) / "fake-token.json"
        return self._mock

    def stop(self) -> None:
        for attr, val in self._saved.items():
            setattr(_gp, attr, val)
        self._mock.stop()


# ---------------------------------------------------------------------------
# Mock test suite
# ---------------------------------------------------------------------------

class TestGooglePhotosMock(unittest.TestCase):
    """Always-running tests using the in-process mock server."""

    _tmpdir: tempfile.TemporaryDirectory
    _ctx: _MockContext

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmpdir = tempfile.TemporaryDirectory()
        cls._ctx = _MockContext(cls._tmpdir.name)
        cls._ctx.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls._ctx.stop()
        cls._tmpdir.cleanup()

    # ---- auth

    def test_auth_status_ok_when_credentials_patched(self) -> None:
        result = _gp.google_photos_auth_status()
        self.assertTrue(result["ok"])
        self.assertTrue(result["authenticated"])
        self.assertIn("token_path", result)

    def test_auth_status_fails_when_credentials_file_missing(self) -> None:
        orig = _gp._load_credentials
        _gp._load_credentials = _gp.__dict__.get(
            "_load_credentials", _gp._load_credentials
        )
        # Temporarily restore the real loader (which will fail — no file)
        real_load = lambda: (_ for _ in ()).throw(  # noqa: E731
            FileNotFoundError(f"Google credentials not found at {_gp._CREDENTIALS_FILE}.")
        )
        _gp._load_credentials = real_load
        try:
            result = _gp.google_photos_auth_status()
            self.assertFalse(result["ok"])
            self.assertFalse(result["authenticated"])
            self.assertIn("setup_steps", result)
            self.assertEqual(len(result["setup_steps"]), 5)
        finally:
            _gp._load_credentials = orig

    # ---- albums

    def test_list_albums_returns_correct_count(self) -> None:
        result = _gp.list_albums()
        self.assertTrue(result["ok"])
        self.assertEqual(result["total"], 2)
        self.assertEqual(len(result["albums"]), 2)

    def test_list_albums_sorted_alphabetically(self) -> None:
        result = _gp.list_albums()
        titles = [a["title"] for a in result["albums"]]
        self.assertEqual(titles, sorted(titles))

    def test_list_albums_contains_expected_fields(self) -> None:
        result = _gp.list_albums()
        album = result["albums"][0]
        for field in ("id", "title", "photo_count", "product_url"):
            self.assertIn(field, album, f"missing field: {field}")

    def test_list_albums_photo_counts(self) -> None:
        result = _gp.list_albums()
        by_title = {a["title"]: a["photo_count"] for a in result["albums"]}
        self.assertEqual(by_title["Family 2022"], 3)
        self.assertEqual(by_title["Scenery"], 2)

    # ---- search

    def test_search_no_filter_returns_all_photos(self) -> None:
        result = _gp.search_photos()
        self.assertTrue(result["ok"])
        self.assertEqual(result["returned"], 5)

    def test_search_limit_respected(self) -> None:
        result = _gp.search_photos(limit=2)
        self.assertTrue(result["ok"])
        self.assertLessEqual(result["returned"], 2)

    def test_search_by_album_id_filters_correctly(self) -> None:
        result = _gp.search_photos(album_id="album-001")
        self.assertTrue(result["ok"])
        ids = {p["id"] for p in result["photos"]}
        self.assertEqual(ids, {"photo-001", "photo-002", "photo-003"})

    def test_search_by_album_scenery(self) -> None:
        result = _gp.search_photos(album_id="album-002")
        ids = {p["id"] for p in result["photos"]}
        self.assertEqual(ids, {"photo-004", "photo-005"})

    def test_search_by_date_from_excludes_earlier(self) -> None:
        result = _gp.search_photos(date_from="2022-01-01")
        self.assertTrue(result["ok"])
        for photo in result["photos"]:
            self.assertGreaterEqual(photo["date_created"][:4], "2022")

    def test_search_by_date_range_2022(self) -> None:
        result = _gp.search_photos(date_from="2022-01-01", date_to="2022-12-31")
        self.assertTrue(result["ok"])
        self.assertEqual(result["returned"], 3)
        for photo in result["photos"]:
            self.assertTrue(photo["date_created"].startswith("2022"))

    def test_search_returns_required_fields(self) -> None:
        result = _gp.search_photos(limit=1)
        photo = result["photos"][0]
        for field in ("id", "filename", "mime_type", "date_created", "base_url", "product_url"):
            self.assertIn(field, photo, f"missing field: {field}")

    def test_search_unknown_album_returns_empty(self) -> None:
        result = _gp.search_photos(album_id="does-not-exist")
        self.assertTrue(result["ok"])
        self.assertEqual(result["returned"], 0)

    # ---- single item metadata

    def test_get_photo_metadata_known_id(self) -> None:
        result = _gp.get_photo_metadata("photo-001")
        self.assertTrue(result["ok"])
        photo = result["photo"]
        self.assertEqual(photo["id"], "photo-001")
        self.assertEqual(photo["filename"], "family_christmas.jpg")
        self.assertEqual(photo["mime_type"], "image/jpeg")
        self.assertEqual(photo["camera_model"], "EOS R")

    def test_get_photo_metadata_unknown_id_returns_error(self) -> None:
        result = _gp.get_photo_metadata("no-such-id")
        self.assertFalse(result["ok"])
        self.assertIn("error", result)

    def test_get_photo_metadata_contains_all_fields(self) -> None:
        result = _gp.get_photo_metadata("photo-003")
        photo = result["photo"]
        for field in ("id", "filename", "mime_type", "date_created",
                      "width", "height", "camera_make", "camera_model",
                      "focal_length", "aperture", "iso", "base_url", "product_url"):
            self.assertIn(field, photo, f"missing field: {field}")

    # ---- download

    def test_download_photo_creates_file(self) -> None:
        out_dir = Path(self._tmpdir.name) / "dl-test"
        result = _gp.download_photo("photo-001", dest_dir=str(out_dir))
        self.assertTrue(result["ok"], result.get("error"))
        self.assertTrue(Path(result["downloaded_path"]).exists())

    def test_download_photo_sha256_matches_content(self) -> None:
        out_dir = Path(self._tmpdir.name) / "dl-sha-test"
        result = _gp.download_photo("photo-002", dest_dir=str(out_dir))
        self.assertTrue(result["ok"], result.get("error"))
        path = Path(result["downloaded_path"])
        actual_sha = hashlib.sha256(path.read_bytes()).hexdigest()
        self.assertEqual(result["sha256"], actual_sha)

    def test_download_photo_sha256_is_deterministic(self) -> None:
        # Same photo downloaded twice → same hash
        out1 = Path(self._tmpdir.name) / "det-1"
        out2 = Path(self._tmpdir.name) / "det-2"
        r1 = _gp.download_photo("photo-003", dest_dir=str(out1))
        r2 = _gp.download_photo("photo-003", dest_dir=str(out2))
        self.assertEqual(r1["sha256"], r2["sha256"])

    def test_download_photo_writes_sidecar_json(self) -> None:
        out_dir = Path(self._tmpdir.name) / "dl-sidecar"
        result = _gp.download_photo("photo-004", dest_dir=str(out_dir))
        self.assertTrue(result["ok"], result.get("error"))
        sidecar = Path(result["sidecar_path"])
        self.assertTrue(sidecar.exists())
        meta = json.loads(sidecar.read_text(encoding="utf-8"))
        self.assertEqual(meta["id"], "photo-004")
        self.assertIn("sha256", meta)
        self.assertIn("downloaded_at", meta)

    def test_download_photo_different_ids_produce_different_content(self) -> None:
        out1 = Path(self._tmpdir.name) / "diff-1"
        out2 = Path(self._tmpdir.name) / "diff-2"
        r1 = _gp.download_photo("photo-001", dest_dir=str(out1))
        r2 = _gp.download_photo("photo-002", dest_dir=str(out2))
        self.assertNotEqual(r1["sha256"], r2["sha256"])

    def test_download_photo_size_bytes_matches_file(self) -> None:
        out_dir = Path(self._tmpdir.name) / "dl-size"
        result = _gp.download_photo("photo-005", dest_dir=str(out_dir))
        self.assertTrue(result["ok"])
        actual_size = Path(result["downloaded_path"]).stat().st_size
        self.assertEqual(result["size_bytes"], actual_size)

    # ---- deletion manifest

    def test_generate_manifest_writes_csv(self) -> None:
        csv_path = Path(self._tmpdir.name) / "manifest-test.csv"
        result = _gp.generate_deletion_manifest(
            ["photo-001", "photo-002"],
            output_csv=str(csv_path),
        )
        self.assertTrue(result["ok"], result.get("error"))
        self.assertTrue(csv_path.exists())

    def test_generate_manifest_csv_has_correct_row_count(self) -> None:
        csv_path = Path(self._tmpdir.name) / "manifest-count.csv"
        _gp.generate_deletion_manifest(
            ["photo-001", "photo-002", "photo-003"],
            output_csv=str(csv_path),
        )
        with open(csv_path, newline="", encoding="utf-8") as fh:
            rows = list(csv.DictReader(fh))
        self.assertEqual(len(rows), 3)

    def test_generate_manifest_csv_contains_expected_fields(self) -> None:
        csv_path = Path(self._tmpdir.name) / "manifest-fields.csv"
        _gp.generate_deletion_manifest(["photo-001"], output_csv=str(csv_path))
        with open(csv_path, newline="", encoding="utf-8") as fh:
            row = next(csv.DictReader(fh))
        for field in ("id", "filename", "date_created", "product_url", "status"):
            self.assertIn(field, row, f"CSV missing column: {field}")

    def test_generate_manifest_ids_match_input(self) -> None:
        csv_path = Path(self._tmpdir.name) / "manifest-ids.csv"
        ids = ["photo-004", "photo-005"]
        _gp.generate_deletion_manifest(ids, output_csv=str(csv_path))
        with open(csv_path, newline="", encoding="utf-8") as fh:
            rows = list(csv.DictReader(fh))
        row_ids = [r["id"] for r in rows]
        self.assertEqual(sorted(row_ids), sorted(ids))

    def test_generate_manifest_status_is_pending_deletion(self) -> None:
        csv_path = Path(self._tmpdir.name) / "manifest-status.csv"
        _gp.generate_deletion_manifest(["photo-001"], output_csv=str(csv_path))
        with open(csv_path, newline="", encoding="utf-8") as fh:
            row = next(csv.DictReader(fh))
        self.assertEqual(row["status"], "pending-deletion")

    def test_generate_manifest_also_writes_json_sidecar(self) -> None:
        csv_path = Path(self._tmpdir.name) / "manifest-json.csv"
        result = _gp.generate_deletion_manifest(["photo-002"], output_csv=str(csv_path))
        json_path = Path(result["manifest_json"])
        self.assertTrue(json_path.exists())
        data = json.loads(json_path.read_text(encoding="utf-8"))
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]["id"], "photo-002")

    def test_generate_manifest_returns_instructions(self) -> None:
        csv_path = Path(self._tmpdir.name) / "manifest-instr.csv"
        result = _gp.generate_deletion_manifest(["photo-001"], output_csv=str(csv_path))
        self.assertIn("instructions", result)
        self.assertGreater(len(result["instructions"]), 0)


# ---------------------------------------------------------------------------
# Live test suite — skipped unless SINGINE_TEST_LIVE=1
# ---------------------------------------------------------------------------

_LIVE = os.environ.get("SINGINE_TEST_LIVE", "").strip() == "1"
_SKIP_LIVE = unittest.skipUnless(_LIVE, "set SINGINE_TEST_LIVE=1 to run against real Google Photos")


@_SKIP_LIVE
class TestGooglePhotosLive(unittest.TestCase):
    """Integration tests against the real Google Photos API.

    These require:
      - ~/.singine/google-photos-client-secret.json  (OAuth2 desktop app credentials)
      - Internet access
      - The user to complete OAuth2 consent once (token is cached afterwards)

    They do NOT modify the library: all operations are read-only.
    """

    def test_live_auth_status_ok(self) -> None:
        result = _gp.google_photos_auth_status()
        self.assertTrue(result["ok"], f"Auth failed: {result.get('error')}")
        self.assertTrue(result["authenticated"])

    def test_live_list_albums_returns_list(self) -> None:
        result = _gp.list_albums()
        self.assertTrue(result["ok"], result.get("error"))
        self.assertIn("albums", result)
        self.assertIsInstance(result["albums"], list)

    def test_live_list_albums_each_has_required_fields(self) -> None:
        result = _gp.list_albums()
        self.assertTrue(result["ok"])
        for album in result["albums"]:
            for field in ("id", "title", "photo_count", "product_url"):
                self.assertIn(field, album)

    def test_live_search_photos_limit_1(self) -> None:
        result = _gp.search_photos(limit=1)
        self.assertTrue(result["ok"], result.get("error"))
        self.assertLessEqual(result["returned"], 1)

    def test_live_search_returns_photos_with_required_fields(self) -> None:
        result = _gp.search_photos(limit=3)
        self.assertTrue(result["ok"])
        for photo in result["photos"]:
            for field in ("id", "filename", "date_created", "base_url", "product_url"):
                self.assertIn(field, photo)

    def test_live_get_metadata_for_first_photo(self) -> None:
        search = _gp.search_photos(limit=1)
        self.assertTrue(search["ok"])
        if not search["photos"]:
            self.skipTest("library is empty")
        photo_id = search["photos"][0]["id"]
        result = _gp.get_photo_metadata(photo_id)
        self.assertTrue(result["ok"], result.get("error"))
        self.assertEqual(result["photo"]["id"], photo_id)

    def test_live_get_metadata_unknown_id_returns_error(self) -> None:
        result = _gp.get_photo_metadata("definitely-not-a-real-id-000")
        self.assertFalse(result["ok"])

    def test_live_generate_manifest_first_photo(self) -> None:
        search = _gp.search_photos(limit=1)
        self.assertTrue(search["ok"])
        if not search["photos"]:
            self.skipTest("library is empty")
        photo_id = search["photos"][0]["id"]
        with tempfile.TemporaryDirectory() as tmp:
            csv_path = Path(tmp) / "live-manifest.csv"
            result = _gp.generate_deletion_manifest([photo_id], output_csv=str(csv_path))
            self.assertTrue(result["ok"], result.get("error"))
            self.assertTrue(csv_path.exists())
            with open(csv_path, newline="", encoding="utf-8") as fh:
                rows = list(csv.DictReader(fh))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["id"], photo_id)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    unittest.main()
