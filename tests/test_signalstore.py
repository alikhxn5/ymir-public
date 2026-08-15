"""_signalstore: actionable-section parsing, append-only dedupe, and the
outcome scoreboard — offline, injected outcomes, no network.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_signalstore -v
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from ymir.plugins import _signalstore as ss

BRIEF = """📈 Market brief, Tuesday, August 4, 2026

Tech led a broad rally; yields eased after the refunding announcement.

🎯 ACTIONABLE UPSIDE (>= 75% conviction):
• NVDA — momentum reset at the 50d with the Aug 12 print as catalyst;
  conviction 80%. Confirms: close over 190. Invalidates: losing 178.
• $TSLA — deliveries beat chatter into the robotaxi day; conviction: 76%.

⚠️ Not advice; conviction is a stated probability, not a guarantee.
"""

BRIEF_NONE = """📈 Market brief

🎯 ACTIONABLE UPSIDE (>= 75% conviction):
NONE — no setup clears the bar today.
"""


class ParseActionableTest(unittest.TestCase):
    def test_parses_ticker_and_conviction(self):
        picks = ss.parse_actionable(BRIEF)
        self.assertEqual(
            picks,
            [{"ticker": "NVDA", "conviction": 80}, {"ticker": "TSLA", "conviction": 76}],
        )

    def test_none_section_is_empty(self):
        self.assertEqual(ss.parse_actionable(BRIEF_NONE), [])

    def test_missing_section_is_empty(self):
        self.assertEqual(ss.parse_actionable("📈 Market brief\nQuiet day."), [])

    def test_macro_acronyms_not_tickers(self):
        text = (
            "🎯 ACTIONABLE UPSIDE (>= 75% conviction):\n"
            "• AI — the theme is 90% of flows this month\n"
            "• CPI — 80% odds the print cools\n"
        )
        self.assertEqual(ss.parse_actionable(text), [])


class ConvictionAnchorTest(unittest.TestCase):
    """The conviction is the percent ANCHORED to the word 'conviction', not
    whichever percent appears first — the brief format puts setup percents
    first ('up 8% premarket … conviction 80%'). With no anchor, only a
    bullet's SOLE percent is trusted; ambiguity is skipped, never guessed."""

    def _parse(self, bullet):
        return ss.parse_actionable(
            "🎯 ACTIONABLE UPSIDE (>= 75% conviction):\n" + bullet + "\n"
        )

    def test_setup_percent_then_conviction(self):
        picks = self._parse("• NVDA — up 8% premarket on the beat; conviction 80%.")
        self.assertEqual(picks, [{"ticker": "NVDA", "conviction": 80}])

    def test_conviction_first_then_setup_percent(self):
        picks = self._parse("• NVDA — conviction 80%; stock ran 8% premarket.")
        self.assertEqual(picks, [{"ticker": "NVDA", "conviction": 80}])

    def test_percent_before_the_word_conviction(self):
        picks = self._parse("• TSLA — deliveries beat chatter; 76% conviction.")
        self.assertEqual(picks, [{"ticker": "TSLA", "conviction": 76}])

    def test_sole_percent_without_anchor_still_accepted(self):
        # legacy bullet shape: no 'conviction' word, exactly one percent
        picks = self._parse("• AMD — datacenter momentum, 70% odds into the print.")
        self.assertEqual(picks, [{"ticker": "AMD", "conviction": 70}])

    def test_multi_percent_no_anchor_skipped(self):
        # two percents, neither anchored — never log a guessed number into
        # the accountability ledger
        picks = self._parse("• AMD — up 8% premarket, bulls see 30% more upside.")
        self.assertEqual(picks, [])

    def test_anchored_beats_three_digit_setup_percent(self):
        # 'up 130% YTD' used to be parsed as conviction 130 and silently
        # dropped by the 1..100 gate — the anchor keeps the pick
        picks = self._parse("• NVDA — up 130% YTD, still momentum; conviction 80%.")
        self.assertEqual(picks, [{"ticker": "NVDA", "conviction": 80}])


class SectionEndLeakTest(unittest.TestCase):
    """A section header immediately after the last bullet (no blank line)
    must still END the actionable section — downside names are not picks."""

    LEAK = (
        "🎯 ACTIONABLE UPSIDE (>= 75% conviction):\n"
        "• NVDA — momentum reset at the 50d; conviction 80%\n"
        "⚠️ DOWNSIDE RISKS:\n"
        "• TSLA — rejection at 340; 60% odds of a fade\n"
        "• AMD — crowded positioning; 55% chance of give-back\n"
    )

    def test_emoji_header_not_absorbed(self):
        self.assertEqual(
            ss.parse_actionable(self.LEAK),
            [{"ticker": "NVDA", "conviction": 80}],
        )

    def test_shouty_header_not_absorbed(self):
        text = (
            "🎯 ACTIONABLE UPSIDE:\n"
            "• NVDA — the setup holds; conviction 80%\n"
            "DOWNSIDE RISKS:\n"
            "• TSLA — fade risk into supply; 60% odds\n"
        )
        self.assertEqual(
            ss.parse_actionable(text), [{"ticker": "NVDA", "conviction": 80}]
        )

    def test_wrapped_bullet_still_accumulates(self):
        # plain prose continuations still belong to the open bullet
        text = (
            "🎯 ACTIONABLE UPSIDE:\n"
            "• NVDA — momentum reset at the 50d with the print as catalyst;\n"
            "  conviction 80%. Invalidates: losing 178.\n"
        )
        self.assertEqual(
            ss.parse_actionable(text), [{"ticker": "NVDA", "conviction": 80}]
        )


class LogDedupeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Path(self.tmp.name) / "signals.jsonl"

    def tearDown(self):
        self.tmp.cleanup()

    def test_append_and_load(self):
        ok = ss.log_pick("markets", "NVDA", 80, "2026-08-04", store=self.store)
        self.assertTrue(ok)
        rows = ss.load_rows(self.store)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["ticker"], "NVDA")
        self.assertEqual(rows[0]["source"], "markets")
        self.assertEqual(rows[0]["horizon_days"], 21)

    def test_same_key_logged_once(self):
        ss.log_pick("markets", "NVDA", 80, "2026-08-04", store=self.store)
        dup = ss.log_pick("markets", "NVDA", 85, "2026-08-04", store=self.store)
        self.assertFalse(dup)
        self.assertEqual(len(ss.load_rows(self.store)), 1)

    def test_different_asof_is_new_row(self):
        ss.log_pick("markets", "NVDA", 80, "2026-08-04", store=self.store)
        ss.log_pick("markets", "NVDA", 80, "2026-08-05", store=self.store)
        self.assertEqual(len(ss.load_rows(self.store)), 2)

    def test_corrupt_lines_skipped(self):
        self.store.write_text('{"source":"m","ticker":"A","as_of":"2026-01-01"}\nnot json\n')
        self.assertEqual(len(ss.load_rows(self.store)), 1)


class LogHelpersTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Path(self.tmp.name) / "signals.jsonl"

    def tearDown(self):
        self.tmp.cleanup()

    def test_log_actionable_writes_picks(self):
        n = ss.log_actionable(BRIEF, "2026-08-04", store=self.store)
        self.assertEqual(n, 2)
        # re-log of the same brief is a no-op
        self.assertEqual(ss.log_actionable(BRIEF, "2026-08-04", store=self.store), 0)

    def test_log_ml_buys(self):
        sig = {
            "as_of_date": "2026-08-04",
            "buys": [
                {"ticker": "AMD", "adj_prob": 0.71, "horizon": "1m"},
                {"ticker": "MSFT", "adj_prob": 0.66, "horizon": "1w"},
            ],
        }
        self.assertEqual(ss.log_ml_buys(sig, store=self.store), 2)
        rows = ss.load_rows(self.store)
        self.assertEqual({r["source"] for r in rows}, {"mlsignals"})
        by_t = {r["ticker"]: r for r in rows}
        self.assertEqual(by_t["AMD"]["horizon_days"], 21)
        self.assertEqual(by_t["MSFT"]["horizon_days"], 5)
        self.assertAlmostEqual(by_t["AMD"]["score"], 71.0)


class ScoreboardTest(unittest.TestCase):
    ROWS = [
        {"source": "markets", "ticker": "AAA", "score": 80, "as_of": "2026-06-01", "horizon_days": 21},
        {"source": "markets", "ticker": "BBB", "score": 76, "as_of": "2026-06-01", "horizon_days": 21},
        {"source": "markets", "ticker": "CCC", "score": 90, "as_of": "2026-08-03", "horizon_days": 21},
        {"source": "mlsignals", "ticker": "DDD", "score": 66, "as_of": "2026-06-01", "horizon_days": 5},
    ]

    @staticmethod
    def outcome_for(row):
        # CCC hasn't matured; AAA won big, BBB lost small, DDD flat vs SPY up
        table = {
            "AAA": (0.10, 0.02),
            "BBB": (-0.03, 0.01),
            "DDD": (0.00, 0.02),
        }
        return table.get(row["ticker"])

    def test_per_source_stats(self):
        board = ss.scoreboard(self.ROWS, self.outcome_for)
        m = board["markets"]
        self.assertEqual(m["n"], 3)
        self.assertEqual(m["matured"], 2)
        self.assertAlmostEqual(m["hit_rate"], 0.5)
        self.assertAlmostEqual(m["avg_excess"], ((0.10 - 0.02) + (-0.03 - 0.01)) / 2)
        ml = board["mlsignals"]
        self.assertEqual(ml["matured"], 1)
        self.assertAlmostEqual(ml["avg_excess"], -0.02)

    def test_calibration_buckets(self):
        board = ss.scoreboard(self.ROWS, self.outcome_for)
        cal = board["markets"]["calibration"]
        self.assertEqual(cal["80s"], {"n": 1, "hit_rate": 1.0})
        self.assertEqual(cal["70s"], {"n": 1, "hit_rate": 0.0})

    def test_format_scoreboard_mentions_sources(self):
        text = ss.format_scoreboard(ss.scoreboard(self.ROWS, self.outcome_for))
        self.assertIn("markets", text)
        self.assertIn("mlsignals", text)
        self.assertIn("not advice", text.lower())


class OutcomeFromBarsTest(unittest.TestCase):
    D = ["2026-01-05", "2026-01-06", "2026-01-07", "2026-01-08", "2026-01-09"]
    BARS = list(zip(D, [100.0, 110.0, 121.0, 133.1, 146.41]))
    SPY = list(zip(D, [100.0, 101.0, 102.0, 103.0, 104.0]))

    def _row(self, as_of, horizon):
        return {"ticker": "AAA", "as_of": as_of, "horizon_days": horizon}

    def test_entry_strictly_after_as_of(self):
        # picked Jan 5 -> entered Jan 6 (110), exited 2 bars later (133.1):
        # the same knowable+1 discipline we demand of congress data
        out = ss.outcome_from_bars(self._row("2026-01-05", 2), self.BARS, self.SPY)
        ret, spy_ret = out
        self.assertAlmostEqual(ret, 133.1 / 110.0 - 1.0)
        self.assertAlmostEqual(spy_ret, 103.0 / 101.0 - 1.0)

    def test_not_matured_is_none(self):
        self.assertIsNone(ss.outcome_from_bars(self._row("2026-01-07", 2), self.BARS, self.SPY))

    def test_no_nearby_bars_is_none(self):
        self.assertIsNone(ss.outcome_from_bars(self._row("2025-12-01", 1), self.BARS, self.SPY))


class SpyWindowGuardTest(unittest.TestCase):
    """A sparse/corrupted SPY cache must yield None, never a nonsense
    benchmark: no inverted windows (SPY entry bar after its exit bar) and
    the same 7-day entry-gap discipline the ticker leg gets."""

    BARS = list(zip(
        ["2026-02-02", "2026-02-03", "2026-02-04"], [100.0, 101.0, 102.0]
    ))

    def test_spy_gap_over_whole_window_is_none(self):
        # no SPY bars inside [entry, exit]: j0 comes from AFTER the window,
        # j1 from BEFORE it — an inverted, meaningless benchmark
        spy = [("2026-01-02", 110.0), ("2026-03-02", 100.0)]
        row = {"ticker": "AAA", "as_of": "2026-02-01", "horizon_days": 2}
        self.assertIsNone(ss.outcome_from_bars(row, self.BARS, spy))

    def test_spy_entry_gap_guarded(self):
        # first SPY bar lands 8 days after entry — same reused-symbol
        # discipline as the ticker leg: no benchmark, return None
        days = [f"2026-02-{d:02d}" for d in range(2, 12)]
        bars = [(d, 100.0 + i) for i, d in enumerate(days)]
        spy = [("2026-02-10", 100.0), ("2026-02-11", 101.0)]
        row = {"ticker": "AAA", "as_of": "2026-02-01", "horizon_days": 8}
        self.assertIsNone(ss.outcome_from_bars(row, bars, spy))


if __name__ == "__main__":
    unittest.main()
