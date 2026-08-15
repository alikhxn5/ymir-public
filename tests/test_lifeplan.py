"""lifeplan — parsing, date math, and the brief block.

Everything here is pure: no brain call, no disk beyond a tmp file. The
plan file is a human document the owner edits by hand, so most of these
tests are about tolerating what a person will actually do to it.
"""

import unittest
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
import time

from ymir.plugins import lifeplan


PLAN = """# Operating plan

## North star

An engineering offer in the Bay Area, Boston, or NYC, signed
before graduation in May 2027.

Everything below serves that.

## Rules

1. One project at a time.
2. Ship dates are fixed, scope is not.

## Milestones

- [x] 2026-08-11 Resume rebuilt
- [ ] 2026-08-18 First 10 applications out
- [ ] 2026-09-15 Ymir shipped publicly
- [ ] 2027-05 Graduate

## This week

- [ ] Pull the Ymir README into shape
- [x] Already handled this one

## Standing context for the daily brief

- Works roughly 7am to 2pm except Sunday.
- Senior year at Belmont.
"""


class TestParse(unittest.TestCase):
    def setUp(self):
        self.p = lifeplan.parse(PLAN, today=date(2026, 8, 4))

    def test_north_star_is_first_paragraph_only(self):
        self.assertIn("Bay Area", self.p["north_star"])
        self.assertNotIn("Everything below", self.p["north_star"])

    def test_milestones_and_done_count(self):
        self.assertEqual(len(self.p["milestones"]), 4)
        self.assertEqual(self.p["done_count"], 1)

    def test_next_is_first_unchecked_in_file_order(self):
        self.assertEqual(self.p["next"]["text"], "First 10 applications out")
        self.assertEqual(self.p["next_due"], "in 14 days")

    def test_week_drops_checked_items(self):
        self.assertEqual([i["text"] for i in self.p["week"]],
                         ["Pull the Ymir README into shape"])

    def test_rules_and_context_parse_both_bullet_styles(self):
        self.assertEqual(len(self.p["rules"]), 2)
        self.assertEqual(len(self.p["context"]), 2)

    def test_undated_milestone_keeps_text_and_empty_due(self):
        # "2027-05" is not a full ISO date, so it stays part of the text.
        last = self.p["milestones"][-1]
        self.assertIn("Graduate", last["text"])
        self.assertIsNone(last["date"])

    def test_empty_input_yields_same_shape(self):
        p = lifeplan.parse("")
        self.assertIsNone(p["next"])
        self.assertEqual(p["week"], [])
        self.assertEqual(p["milestones"], [])


class TestDates(unittest.TestCase):
    def test_days_until(self):
        t = date(2026, 8, 4)
        self.assertEqual(lifeplan.days_until("2026-08-18", t), 14)
        self.assertEqual(lifeplan.days_until("2026-08-04", t), 0)
        self.assertEqual(lifeplan.days_until("2026-08-01", t), -3)

    def test_days_until_bad_input(self):
        self.assertIsNone(lifeplan.days_until(None))
        self.assertIsNone(lifeplan.days_until("2027-05"))
        self.assertIsNone(lifeplan.days_until("not a date"))

    def test_fmt_due(self):
        self.assertEqual(lifeplan.fmt_due(0), "today")
        self.assertEqual(lifeplan.fmt_due(1), "in 1 day")
        self.assertEqual(lifeplan.fmt_due(14), "in 14 days")
        self.assertEqual(lifeplan.fmt_due(-1), "1 day overdue")
        self.assertEqual(lifeplan.fmt_due(-3), "3 days overdue")
        self.assertEqual(lifeplan.fmt_due(None), "")


class TestPlanMaterial(unittest.TestCase):
    def test_block_carries_milestone_and_open_loop(self):
        block = lifeplan.plan_material(PLAN, today=date(2026, 8, 4))
        self.assertIn("First 10 applications out", block)
        self.assertIn("in 14 days", block)
        self.assertIn("1 of 4", block)
        self.assertIn("Pull the Ymir README into shape", block)

    def test_overdue_is_stated_not_hidden(self):
        block = lifeplan.plan_material(PLAN, today=date(2026, 8, 25))
        self.assertIn("overdue", block)

    def test_empty_when_nothing_open(self):
        done = PLAN.replace("- [ ]", "- [x]")
        self.assertEqual(lifeplan.plan_material(done), "")

    def test_garbage_never_raises(self):
        for bad in ("", "no headings at all", "## Milestones\n\n## This week\n"):
            self.assertIsInstance(lifeplan.plan_material(bad), str)


class TestReadAndPath(unittest.TestCase):
    def test_missing_file_returns_empty(self):
        self.assertEqual(lifeplan.read_plan(Path("/nope/definitely/absent.md")), "")

    def test_reads_real_file(self):
        with TemporaryDirectory() as d:
            f = Path(d) / "plan.md"
            f.write_text(PLAN, encoding="utf-8")
            self.assertIn("North star", lifeplan.read_plan(f))

    def test_path_default_and_override(self):
        self.assertTrue(str(lifeplan.plan_path({})).endswith("reading/plan.md"))
        got = lifeplan.plan_path({"lifeplan": {"path": "~/elsewhere/p.md"}})
        self.assertTrue(str(got).endswith("elsewhere/p.md"))
        self.assertNotIn("~", str(got))

    def test_enabled_gate(self):
        self.assertFalse(lifeplan.enabled({}))
        self.assertFalse(lifeplan.enabled({"lifeplan": {"enabled": False}}))
        self.assertTrue(lifeplan.enabled({"lifeplan": {"enabled": True}}))


class TestDayShape(unittest.TestCase):
    @staticmethod
    def _at(y, m, d, hour):
        return time.struct_time((y, m, d, hour, 0, 0,
                                 date(y, m, d).weekday(), 1, -1))

    def test_weekday_work_hours_vs_after(self):
        # 2026-08-04 is a Tuesday.
        self.assertIn("at work", lifeplan.day_shape(self._at(2026, 8, 4, 9)))
        self.assertIn("best build block",
                      lifeplan.day_shape(self._at(2026, 8, 4, 15)))

    def test_sunday_is_called_out(self):
        # 2026-08-09 is a Sunday.
        self.assertIn("Sunday", lifeplan.day_shape(self._at(2026, 8, 9, 10)))

    def test_every_hour_returns_a_sentence(self):
        for wd in range(7):
            for hour in range(24):
                d = 3 + wd  # 2026-08-03 is a Monday
                self.assertTrue(lifeplan.day_shape(self._at(2026, 8, d, hour)))


if __name__ == "__main__":
    unittest.main()
