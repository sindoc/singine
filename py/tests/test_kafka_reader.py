"""Tests for singine.kafka_reader that need no broker."""

import importlib.util
import json
import unittest
import xml.etree.ElementTree as ET
from collections import namedtuple
from unittest.mock import patch

from singine import kafka_reader as k
from singine import message

Record = namedtuple("Record", "offset timestamp timestamp_type key value headers")


def record(value, key=b"k", headers=(), offset=3):
    return k.describe(Record(offset, 1797590803926, 0, key, value, list(headers)))


class DescribeTest(unittest.TestCase):
    def test_media_types(self):
        for value, headers, expected in ((b'{"a": 1}', {}, "application/json"),
                                         (b"  <q/>", {}, "application/xml"),
                                         (b"{not json", {}, "text/plain"),
                                         (bytes(range(256)), {}, "application/octet-stream"),
                                         (b"x", {"content-type": b"application/pdf"}, "application/pdf"),
                                         (b"x", {"content-type": b"bad type\n"}, "text/plain")):
            with self.subTest(value=value[:10], headers=headers):
                self.assertEqual(k.media_type(value, headers), expected)

    def test_describe(self):
        r = record(b'{"a": 1}', headers=[("content-type", b"application/json"), ("trace", b"\xff")])
        self.assertEqual((r["time"], r["timestamptype"], r["key"], r["size"]),
                         ("2026-12-18T10:46:43Z", "create", "k", 8))
        self.assertEqual(r["headers"], [("content-type", "application/json"), ("trace", "0xff")])
        tombstone = record(None, key=None)
        self.assertEqual((tombstone["tombstone"], tombstone["key"], tombstone["value"]), (True, None, b""))

    def test_shown(self):
        self.assertEqual(k.shown(b'{"a":1}', "application/json"), '{\n  "a": 1\n}')
        self.assertIsNone(k.shown(b"\xff\xfe", "application/octet-stream"))
        self.assertEqual(k.shown(b"a\x07b", "text/plain"), "a\ufffdb")
        self.assertEqual(len(k.shown("é".encode() * 40000, "text/plain")), k.SHOWN // 2)   # cut cleanly

    def test_xml_is_well_formed_and_previews_are_short(self):
        e = k.record_xml(record(b"<script>\x01</script>" + b"x" * 1000))
        ET.fromstring(ET.tostring(e))
        self.assertEqual((len(e.find("value").text), e.find("value").get("cut")), (300, "yes"))
        self.assertIsNone(k.record_xml(record(bytes(range(256)))).find("value"))
        self.assertEqual(k.record_xml(record(None)).get("tombstone"), "yes")


class RequestTest(unittest.TestCase):
    def test_topic_names(self):
        for bad in ("", ".", "..", "a/b", "a b", "x" * 250, "é"):
            with self.subTest(bad), self.assertRaises(message.Refused):
                k.topic_name(bad)
        self.assertEqual(k.topic_name("singine.events.activity"), "singine.events.activity")

    def test_paths(self):
        with patch.object(k, "topics_xml", return_value="all"), \
                patch.object(k, "read_xml", side_effect=lambda t, q: (t, q)), \
                patch.object(k, "record", return_value={**record(b"v"), "topic": "t", "partition": 0}):
            self.assertEqual(k.answer("", {}), "all")
            self.assertEqual(k.answer("t", {"offset": "5"}), ("t", {"offset": "5"}))
            self.assertEqual(k.answer("t/0/3/value", {}), (b"v", "application/octet-stream"))
            self.assertEqual(k.answer("t/0/3", {}).get("offset"), "3")
            for bad in ("t/0", "t/x/3", "t/0/3/other", "t/0/3/value/more"):
                with self.subTest(bad), self.assertRaises(KeyError):
                    k.answer(bad, {})

    def test_query_numbers_only(self):
        with patch.object(k, "read", return_value={"topic": "t", "partition": 0, "partitions": 1, "begin": 0,
                                                   "end": 0, "offset": 0, "records": []}) as read:
            k.read_xml("t", {"partition": "2", "offset": "-1", "limit": "1e9"})
            read.assert_called_with("t", 2, None, k.PAGE)

    def test_forward_needs_whole_coordinates(self):
        for ask in ({}, {"topic": "t", "partition": "0", "offset": 1, "about": "a"},
                    {"topic": "t", "partition": 0, "offset": -1, "about": "a"}):
            with self.subTest(ask), self.assertRaises(message.Refused):
                k.asked_forward(json.dumps(ask).encode())

    @unittest.skipUnless(importlib.util.find_spec("kafka"), "needs kafka-python")
    def test_no_broker(self):
        with patch.object(k, "BOOTSTRAP", "localhost:1"), \
                patch("kafka.KafkaConsumer", side_effect=__import__("kafka").errors.KafkaTimeoutError("x")):
            with self.assertRaises(k.KafkaDown):
                k.topics()


if __name__ == "__main__":
    unittest.main()
