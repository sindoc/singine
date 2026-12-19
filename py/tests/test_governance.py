"""Tests for singine governance that need openssl but no Docker: the life engine is faked."""

import json
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import patch

from singine import certs, message, topicspace
from singine import governance as g


def engine_xml(entity):
    live = "yes" if entity > 0 else "no"
    return (f'<topics><topic live="{live}" next="{live}" strength="{entity}" mandate="entity" stream="Admin" '
            f'status="To do" added="2026-12-17T10:05" recurrence="">Belgian entity &amp; co</topic></topics>')


class GovernanceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.paths = patch.dict(message.HOMES, {"singine": Path(cls.tmp.name)})
        cls.paths.start()
        data = Path(cls.tmp.name) / "data"                 # never the real life-engine data
        data.mkdir()
        (data / "topics.csv").write_text(
            "Topic,Stream,Status,Mandate (source of legitimacy),Next action,Last reviewed,Added,Recurrence\n"
            "Belgian entity management,Admin,To do,entity,,,2026-12-17T10:05,weekly\n")
        cls.space = patch.object(g, "SPACE", topicspace.Space(data))
        cls.space.start()
        certs.ensure()

    @classmethod
    def tearDownClass(cls):
        cls.space.stop()
        cls.paths.stop()
        cls.tmp.cleanup()

    def setUp(self):
        self.strength = 2
        self.ran = []

        def action(topic):
            self.ran.append(topic.text)
            return True, "Done.", ["A"], [["1"]]

        for p in (patch.object(g, "engine", lambda *a, **k: engine_xml(self.strength)),
                  patch.dict(g.ACTIONS, {"test": ("Test", action)})):
            p.start()
            self.addCleanup(p.stop)

    def request(self, action="test"):
        topic = g.topics().find("topic").get("id")
        return ET.tostring(ET.Element("request", topic=topic, action=action))

    def test_live_topic_gets_a_mandate_and_a_result(self):
        mandate = g.issue(self.request())
        out = ET.fromstring(g.act(mandate))
        self.assertEqual((out.get("ok"), out.findtext("summary")), ("yes", "Done."))
        self.assertEqual(self.ran, ["Belgian entity & co"])
        self.assertEqual(ET.fromstring(g.result(ET.fromstring(mandate).get("id"))).get("ok"), "yes")

    def test_topic_list(self):
        doc = ET.fromstring(
            '<topics><topic id="a" live="yes" mandate="m" strength="2" status="To do" nextaction="Call">Second</topic>'
            '<topic id="b" live="yes" next="yes" mandate="m" strength="2" status="Active">First</topic>'
            '<topic id="c" live="no" mandate="self" strength="0" status="To do">Asleep</topic>'
            '<topic id="d" live="no" scheduled="yes" due="2026-12-20" mandate="m" strength="2" status="To do">Again</topic>'
            '<topic id="e" live="no" mandate="m" strength="2" status="Done">Over</topic></topics>')
        text = g.topic_list(doc)
        order = [text.index(w) for w in ("Needs attention (2)", "* b  First", "  a  Second", "Next: Call",
                                         "Parked (1)", "Asleep", "Back later (1)", "back on 2026-12-20", "1 done")]
        self.assertEqual(order, sorted(order))
        self.assertNotIn("Over", text)
        self.assertIn("Over", g.topic_list(doc, everything=True))
        self.assertNotIn("First", g.topic_list(doc, mandate="Self"))
        self.assertEqual(g.topic_list(doc, mandate="none"), "No open topics under none.")

    def test_parked_topic_gets_no_mandate(self):
        self.strength = 0
        with self.assertRaises(g.Refused):
            g.issue(self.request())

    def test_mandate_is_refused(self):
        def parked():
            self.strength = 0

        cases = {
            "altered": (lambda m: m.replace(b"entity", b"other"), None),
            "not issued here": (lambda m: b'<mandate id="0123456789abcdef"/>', None),
            "path in id": (lambda m: b'<mandate id="../../x"/>', None),
            "parked since": (lambda m: m, parked),
        }
        for name, (change, before) in cases.items():
            with self.subTest(name):
                self.strength = 2
                mandate = g.issue(self.request())
                if before:
                    before()
                with self.assertRaises(g.Refused):
                    g.act(change(mandate))
        self.assertEqual(self.ran, [])

    def test_mandate_works_once(self):
        mandate = g.issue(self.request())
        g.act(mandate)
        with self.assertRaises(g.Refused):
            g.act(mandate)
        self.assertEqual(len(self.ran), 1)

    def test_mandate_expires(self):
        with patch.object(g, "MANDATE_MINUTES", -1):
            mandate = g.issue(self.request())
        with self.assertRaises(g.Refused):
            g.act(mandate)

    def test_a_failing_action_is_recorded_as_a_result(self):
        def broken(topic):
            raise RuntimeError("no network")

        with patch.dict(g.ACTIONS, {"test": ("Test", broken)}):
            out = ET.fromstring(g.act(g.issue(self.request())))
        self.assertEqual(out.get("ok"), "no")
        self.assertIn("no network", out.findtext("summary"))

    def test_unknown_action_and_entity_declarations_are_refused(self):
        for body in (self.request("rm"), b'<!DOCTYPE request [<!ENTITY a "b">]><request/>', b"<request", b"<other/>"):
            with self.subTest(body), self.assertRaises(g.Refused):
                g.issue(body)

    def event(self, **more):
        return {"specversion": "1.0", "id": "m-1", "source": message.PARTY + "silkpage",
                "recipient": message.PARTY + "singine", "type": message.REQUESTED, "time": "2026-12-17T10:00:00Z",
                "subject": g.topics().find("topic").get("id"), "datacontenttype": "text/plain", **more}

    def test_watermark_states_the_mandate_and_needs_a_live_topic(self):
        token = g.watermark(self.event(), message.digest(b"x"))
        self.assertEqual(message.unsign(message.WATERMARK, token)[1]["topic"]["mandate"], "entity")
        self.strength = 0
        with self.assertRaises(g.Refused):
            g.watermark(self.event(), message.digest(b"x"))

    def test_watermark_from_collibra(self):
        asset = "01234567-89ab-cdef-0123-456789abcdef"
        found = {"name": "Customer", "type": {"name": "Data Set"}, "domain": {"name": "Sales"},
                 "status": {"name": "Accepted"}}
        with patch("singine.collibra_rest.check_env", return_value={"ok": True}), \
                patch("singine.collibra_rest._get", return_value=found):
            claims = message.claims(g.watermark(self.event(collibraasset=asset), message.digest(b"x")))
        self.assertEqual((claims["authority"], claims["asset"]["status"]), ("collibra", "Accepted"))
        with patch("singine.collibra_rest.check_env", return_value={"ok": False}), self.assertRaises(g.Refused):
            g.watermark(self.event(collibraasset=asset), message.digest(b"x"))

    def test_a_party_cannot_ask_for_another(self):
        body = json.dumps({"event": self.event(), "digest": message.digest(b"x")}).encode()
        self.assertIn("watermark", g.asked_watermark("silkpage", body))
        with self.assertRaises(g.Refused):
            g.asked_watermark("mule", body)


if __name__ == "__main__":
    unittest.main()
