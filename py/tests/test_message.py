"""Tests for the Decision Hub message and its certificates. Need openssl, but no Docker or network."""

import base64
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from singine import certs
from singine import message as m

TOPIC = "0123456789abcdef"


def stamper(event, digest):
    """What governance.watermark signs, without asking the life engine."""
    return m.sign("singine", m.WATERMARK, {
        **{k: event[k] for k in ("id", "source", "subject")}, "digest": digest, "authority": "singine",
        "topic": {"title": "A topic", "stream": "S", "mandate": "entity", "strength": "2"}})


class MessageTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        homes = patch.dict(m.HOMES, {"singine": Path(tmp.name) / "a", "silkpage": Path(tmp.name) / "b"})
        homes.start()
        self.addCleanup(homes.stop)
        certs.ensure()

    def pack(self, data=b"<q/>", media_type="application/xml", sender="singine", to="silkpage", **more):
        return m.pack(sender, to, m.REQUESTED, TOPIC, data, media_type, stamper, **more)

    def receive(self, message, party="silkpage"):
        return m.receive(party, json.dumps(message).encode())

    def refused(self, message, party="silkpage"):
        with self.assertRaises(m.Refused):
            self.receive(message, party)

    def test_payload_survives_byte_for_byte(self):
        for data, kind, field in ((b"<q>\r\n\xc3\xa9</q>", "application/xml", "data"),
                                  (b"<q>\xe9</q>", "application/xml", "data_base64"),
                                  (b'{"a": 1}', "application/json", "data_base64"),
                                  (bytes(range(256)), "application/pdf", "data_base64"),
                                  (b"", "text/plain", "data")):
            with self.subTest(kind=kind, data=data[:10]):
                message = self.pack(data, kind)
                self.assertIn(field, message)
                got = self.receive(message)
                self.assertEqual(m.payload(m.load("silkpage", got["key"])[0]), data)

    def test_any_change_is_refused(self):
        good = self.pack(correlation="c-1")
        other = self.pack()
        for change in ({"data": "<r/>"}, {"type": m.MADE}, {"subject": "f" * 16}, {"correlationid": "c-2"},
                       {"extra": "x"}, {"watermark": other["watermark"]}, {"proof": other["proof"]},
                       {"proof": good["watermark"]}, {"proof": "a.b.c"}, {"data_base64": "eA=="}, {"id": 7},
                       {"source": m.PARTY + "silkpage"}):
            with self.subTest(change=list(change)):
                self.refused({**good, **change})
        for missing in ("watermark", "proof", "data", "correlationid"):
            with self.subTest(missing=missing):
                self.refused({k: v for k, v in good.items() if k != missing})
        self.receive(good)

    def test_watermark_must_come_from_singine(self):
        def own(event, digest):
            return m.sign("silkpage", m.WATERMARK, {"id": event["id"], "source": event["source"],
                                                    "subject": event["subject"], "digest": digest})
        self.refused(m.pack("silkpage", "singine", m.REQUESTED, TOPIC, b"x", "text/plain", own), "singine")

    def test_wrong_recipient_and_repeated_keys_are_refused(self):
        self.refused(self.pack(), "singine")
        body = json.dumps(self.pack())[:-1] + ', "type": "a.b"}'
        with self.assertRaises(m.Refused):
            m.receive("silkpage", body.encode())

    def test_receiving_twice_keeps_one_even_after_reading(self):
        message = self.pack()
        first = self.receive(message)
        self.assertEqual((first["duplicate"], self.receive(message)["duplicate"]), (False, True))
        m.mark_read("silkpage", first["key"])
        self.assertTrue(self.receive(message)["duplicate"])
        self.assertEqual([x["state"] for x in m.listing("silkpage")], ["read"])

    def test_revoked_and_foreign_certificates_are_refused(self):
        certs.issue("mule")
        message = self.pack(sender="mule")
        certs.revoke("mule")
        self.refused(message)
        good = self.pack()
        certs.make_root()                       # another root: nothing signed before counts
        for name in certs.BUILT_IN:
            certs.issue(name)
        self.refused(good)

    def test_undelivered_waits_and_retry_sends_it(self):
        with self.assertRaises(m.Undelivered):
            m.send(self.pack())
        self.assertEqual(m.retry("singine"), (0, 1))
        with patch.object(m, "deliver", lambda message: self.receive(message)):
            self.assertEqual(m.retry("singine"), (1, 0))
        self.assertEqual(len(m.listing("silkpage")), 1)
        self.assertEqual(m.retry("singine"), (0, 0))

    def test_signature_conversion(self):
        for r, s in ((1, 1), (2 ** 255, 2 ** 256 - 1), (2 ** 248 - 1, 127)):
            raw = r.to_bytes(32, "big") + s.to_bytes(32, "big")
            self.assertEqual(m.raw_signature(m.der_signature(raw)), raw)

    def test_addresses_stay_on_this_machine(self):
        certs.issue("mule")
        for url in ("https://example.com/x", "http://localhost:1/x", "https://localhost:1@example.com/", None,
                    "https://127.0.0.1.example.com:1/x"):
            with self.subTest(url), self.assertRaises(m.Refused):
                certs.announce("mule", url)
        certs.announce("mule", "http://127.0.0.1:8460/inbox")

    def test_private_files_and_renewal(self):
        self.assertEqual((m.tls() / "root.key").stat().st_mode & 0o777, 0o600)
        root = (m.tls() / "root.crt").read_bytes()
        with patch.object(certs, "RENEW_BEFORE", 398 * 86400):
            self.assertEqual(certs.ensure(), "issued singine, issued silkpage")
        self.assertEqual((m.tls() / "root.crt").read_bytes(), root)
        self.assertEqual(certs.ensure(), "")


if __name__ == "__main__":
    unittest.main()
