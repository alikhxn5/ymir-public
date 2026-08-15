"""bizreviews: manual-entry parsing, ledger dedupe, window stats
(dispersion over means — the Glassdoor lesson), and shift-only alerts.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_bizreviews -v
"""

from __future__ import annotations

import tempfile
import unittest
from datetime import date
from pathlib import Path

from ymir.plugins import bizreviews as br

BIZ = {"tire": "Family Tire Shop", "mech": "Mechanic Shop", "lot": "Dealership"}


class ParseLogCommandTest(unittest.TestCase):
    def test_full_form(self):
        c = br.parse_log("log review tire 2 slow service, waited two hours on 2026-08-01", BIZ)
        self.assertEqual(c, {
            "biz": "tire", "stars": 2,
            "text": "slow service, waited two hours", "date": "2026-08-01",
        })

    def test_date_defaults_to_today(self):
        c = br.parse_log("log review mech 5 fixed same day", BIZ, today="2026-08-04")
        self.assertEqual(c["date"], "2026-08-04")
        self.assertEqual(c["stars"], 5)

    def test_unknown_business_or_bad_stars(self):
        self.assertIsNone(br.parse_log("log review nails 5 great", BIZ))
        self.assertIsNone(br.parse_log("log review tire 9 what", BIZ))
        self.assertIsNone(br.parse_log("weather tomorrow", BIZ))


class LedgerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Path(self.tmp.name) / "bizreviews.jsonl"

    def tearDown(self):
        self.tmp.cleanup()

    def test_append_and_dedupe(self):
        row = {"biz": "tire", "stars": 2, "text": "slow", "date": "2026-08-01", "source": "manual"}
        self.assertTrue(br.log_review(row, store=self.store))
        self.assertFalse(br.log_review(dict(row), store=self.store))  # same content
        rows = br.load_reviews(self.store)
        self.assertEqual(len(rows), 1)

    def test_same_day_different_text_kept(self):
        br.log_review({"biz": "tire", "stars": 2, "text": "a", "date": "2026-08-01", "source": "manual"}, store=self.store)
        br.log_review({"biz": "tire", "stars": 1, "text": "b", "date": "2026-08-01", "source": "manual"}, store=self.store)
        self.assertEqual(len(br.load_reviews(self.store)), 2)


class WindowStatsTest(unittest.TestCase):
    ROWS = [
        {"biz": "tire", "stars": 5, "date": "2026-08-01"},
        {"biz": "tire", "stars": 1, "date": "2026-08-02"},
        {"biz": "tire", "stars": 3, "date": "2026-08-03"},
        {"biz": "tire", "stars": 3, "date": "2026-06-01"},  # outside 30d window
        {"biz": "mech", "stars": 5, "date": "2026-08-01"},
    ]

    def test_stats_carry_dispersion_not_just_mean(self):
        s = br.window_stats(self.ROWS, "tire", days=30, today=date(2026, 8, 4))
        self.assertEqual(s["n"], 3)
        self.assertAlmostEqual(s["mean"], 3.0)
        self.assertGreater(s["std"], 1.5)  # 5,1,3 — high dispersion is the signal
        self.assertAlmostEqual(s["neutral_share"], 1 / 3)  # the 3-star review
        self.assertEqual(s["days_since_last"], 1)

    def test_empty_window(self):
        s = br.window_stats(self.ROWS, "lot", days=30, today=date(2026, 8, 4))
        self.assertEqual(s["n"], 0)
        self.assertIsNone(s["mean"])


class ShiftDetectionTest(unittest.TestCase):
    BASE = {"n": 2, "mean": 4.5, "std": 0.5, "neutral_share": 0.0}

    def test_first_run_baselines_silently(self):
        cur = {"n": 3, "mean": 2.8, "std": 1.9, "neutral_share": 0.3}
        self.assertEqual(br.detect_shifts(None, cur), [])

    def test_velocity_doubling(self):
        cur = {"n": 5, "mean": 4.4, "std": 0.5, "neutral_share": 0.0}
        shifts = br.detect_shifts(self.BASE, cur)
        self.assertTrue(any("5 review" in s for s in shifts))

    def test_mean_drop(self):
        cur = {"n": 2, "mean": 3.9, "std": 0.6, "neutral_share": 0.0}
        shifts = br.detect_shifts(self.BASE, cur)
        self.assertTrue(any("4.5" in s and "3.9" in s for s in shifts))

    def test_dispersion_spike(self):
        cur = {"n": 2, "mean": 4.4, "std": 1.6, "neutral_share": 0.5}
        shifts = br.detect_shifts(self.BASE, cur)
        self.assertTrue(any("split" in s.lower() or "dispersion" in s.lower() for s in shifts))

    def test_quiet_week_no_shifts(self):
        cur = {"n": 2, "mean": 4.4, "std": 0.6, "neutral_share": 0.0}
        self.assertEqual(br.detect_shifts(self.BASE, cur), [])


class ZeroBaselineVelocityTest(unittest.TestCase):
    """A quiet month stores a REAL prev with n=0 (not the prev=None first
    sighting) — a review burst from that baseline must still alert."""

    @staticmethod
    def _quiet_prev() -> dict:
        # exactly what _weekly_tick stores after a review-less window
        return br.window_stats([], "tire", days=30, today=date(2026, 8, 4))

    def test_burst_from_zero_fires(self):
        prev = self._quiet_prev()
        self.assertEqual(prev["n"], 0)
        cur = {"n": 3, "mean": 1.0, "std": 0.0, "neutral_share": 0.0}
        shifts = br.detect_shifts(prev, cur)
        self.assertTrue(any("3 reviews vs 0" in s for s in shifts), shifts)

    def test_single_review_from_zero_stays_quiet(self):
        cur = {"n": 1, "mean": 5.0, "std": 0.0, "neutral_share": 0.0}
        self.assertEqual(br.detect_shifts(self._quiet_prev(), cur), [])


if __name__ == "__main__":
    unittest.main()
