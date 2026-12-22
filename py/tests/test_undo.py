"""Tests for singine calendar undo: a change to topics' dates is taken back whole, or not at all."""

import json
import unittest
from unittest.mock import patch

from singine import google_calendar as gc, planner, timespace as ts, topicspace, undo
from singine.message import Refused

from py.tests import test_planner
from py.tests.test_planner import SATURDAY


class Undo(test_planner.Planner):
    def state(self):
        return {name: undo.whens(self.space.load(tid)) for name, tid in self.ids.items()}

    def accept(self, **blocks):
        planner.accept(self.space, SATURDAY, {{"a": "10:00", "b": "13:30"}[k]: self.ids[v] for k, v in blocks.items()})

    def test_a_plan_goes_as_a_whole_and_so_does_what_replaced_it(self):
        empty = self.state()
        self.accept(a="Old", b="Page")
        first = self.state()
        self.accept(a="New", b="Page")
        self.assertNotEqual(self.state(), first)
        wanted = gc.wanted(self.space.all())
        undo.undo(self.space)
        self.assertEqual(self.state(), first)
        self.assertNotEqual(gc.wanted(self.space.all()), wanted)                    # so Google follows
        undo.undo(self.space)
        self.assertEqual((self.state(), gc.wanted(self.space.all())), (empty, {}))
        with self.assertRaisesRegex(Refused, "nothing to undo"):
            undo.undo(self.space)

    def test_your_own_dates_come_and_go(self):
        ts.put(self.space, self.ids["Old"], "week", "2026-12-26", "yearly-jalali")
        put = self.state()
        ts.take_off(self.space, self.ids["Old"], put["Old"][0]["id"])
        undo.undo(self.space)
        self.assertEqual(self.state(), put)
        undo.undo(self.space)
        self.assertEqual(self.state()["Old"], [])

    def test_out_of_order_changes_nothing(self):
        self.accept(a="Old", b="Page")
        self.accept(a="New", b="Page")
        self.accept()
        now, (first, second, third) = self.state(), undo.changes()
        for one in (first, second):
            with self.assertRaisesRegex(Refused, "later change first"):
                undo.undo(self.space, one["id"])
        self.assertEqual(self.state(), now)
        undo.undo(self.space, third["id"])
        with self.assertRaisesRegex(Refused, "undone already"):
            undo.undo(self.space, third["id"])

    def test_a_block_that_is_taken_is_not_given_back(self):
        self.accept(a="Old")
        self.accept()
        emptied = undo.changes()[-1]
        self.accept(a="New")
        with self.assertRaisesRegex(Refused, "later change first"):
            undo.undo(self.space, emptied["id"])

    def test_separate_changes_can_go_in_any_order(self):
        self.accept(a="Old")
        ts.put(self.space, self.ids["New"], "day", "2026-12-30")
        undo.undo(self.space, undo.changes()[0]["id"])
        self.assertEqual((len(self.state()["Old"]), len(self.state()["New"])), (0, 1))

    def test_a_dry_run_and_the_same_plan_again_write_nothing(self):
        self.accept(a="Old")
        self.accept(a="Old")
        self.assertEqual(len(undo.changes()), 1)
        now = self.state()
        one = undo.undo(self.space, dry=True)
        self.assertEqual([how for how, _, _ in undo.effect(one)], ["off", "off"])
        self.assertEqual((self.state(), undo.find()["id"]), (now, one["id"]))
        self.assertEqual(undo.store().stat().st_mode & 0o777, 0o600)

    def test_a_crash_while_saving_is_all_or_nothing(self):
        files = 4                                                                   # the intent, two topics, the journal
        real = topicspace.replace
        for survives in range(files):
            with self.subTest(survives=survives):
                empty, left = self.state(), [survives]

                def crash(*given, **more):
                    if not left[0]:
                        raise KeyboardInterrupt
                    left[0] -= 1
                    real(*given, **more)
                with patch.object(topicspace, "replace", crash), self.assertRaises(KeyboardInterrupt):
                    self.accept(a="Old", b="Page")
                again = topicspace.Space(self.space.data)                           # the next program that looks
                plan = planner.accepted(again.snapshot(), SATURDAY)
                self.assertEqual(len(plan), 2 if survives else 0)
                self.assertFalse(again.intent.exists())
                self.assertEqual(sum(not one.get("undone") for one in undo.changes()), 1 if survives else 0)
                if survives:
                    undo.undo(self.space)
                self.assertEqual(self.state(), empty)

    def test_from_the_page(self):
        self.accept(a="Old")
        gc.WAKE.clear()
        shown = undo.as_xml().find("change")
        ts.asked(self.space, json.dumps({"undo": shown.get("id")}).encode())
        self.assertTrue(gc.WAKE.is_set())
        self.assertEqual(self.state()["Old"], [])
        self.assertTrue(undo.as_xml().find("change").get("undone"))


def load_tests(loader, tests, pattern):                  # the planner's own tests run in their own file
    return unittest.TestSuite(Undo(name) for name in vars(Undo) if name.startswith("test"))


if __name__ == "__main__":
    unittest.main()
