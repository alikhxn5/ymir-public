"""almanac plugin: deterministic rendering and notice selection."""

import unittest
from datetime import date

from ymir.plugins import almanac


class TestTodayNotices(unittest.TestCase):
    def test_labor_day_is_holiday_and_belmont_day(self):
        notices = almanac._today_notices(date(2026, 9, 7))
        keys = [k for k, _ in notices]
        texts = " | ".join(t for _, t in notices)
        self.assertIn("2026-09-07:holiday", keys)
        self.assertIn("Labor Day", texts)
        self.assertIn("NYSE is closed", texts)
        self.assertIn("next trading day is Tue Sep 8", texts)
        self.assertTrue(any(k.startswith("2026-09-07:belmont") for k in keys))

    def test_fall_break_start_also_columbus_day(self):
        notices = almanac._today_notices(date(2026, 10, 12))
        texts = " | ".join(t for _, t in notices)
        self.assertIn("Columbus Day", texts)
        # Columbus Day is federal but NYSE trades: markets-open wording.
        self.assertIn("Markets are open", texts)
        self.assertIn("Fall Break", texts)
        self.assertIn("through Tue Oct 13", texts)

    def test_plain_day_is_silent(self):
        self.assertEqual(almanac._today_notices(date(2026, 8, 20)), [])

    def test_nyse_only_closure_good_friday(self):
        notices = almanac._today_notices(date(2027, 3, 26))
        texts = " | ".join(t for _, t in notices)
        self.assertIn("Good Friday", texts)
        self.assertIn("NYSE is closed", texts)


class TestRendering(unittest.TestCase):
    def test_upcoming_academic_filters_past(self):
        lines = almanac._upcoming_academic(date(2027, 1, 1))
        joined = "\n".join(lines)
        self.assertIn("Spring Break", joined)
        self.assertNotIn("Fall Break", joined)

    def test_upcoming_holidays_window(self):
        lines = almanac._upcoming_holidays(date(2026, 11, 1), days=60)
        joined = "\n".join(lines)
        self.assertIn("Thanksgiving", joined)
        self.assertIn("Veterans Day", joined)
        self.assertIn("Christmas", joined)
        self.assertNotIn("Martin Luther King", joined)

    def test_seed_dates_parse(self):
        for item in almanac.SEED_ACADEMIC:
            s, e, label, _ = almanac._parse_item(item)
            self.assertTrue(label)
            if e is not None:
                self.assertLessEqual(s, e)


class TestPluginShape(unittest.TestCase):
    def test_intents_and_description(self):
        p = almanac.AlmanacPlugin()
        self.assertIn("holidays", p.intents)
        self.assertTrue(p.description)


if __name__ == "__main__":
    unittest.main()
