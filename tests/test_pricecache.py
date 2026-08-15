"""_pricecache: chart parsing, CSV cache round-trip, gap guard, forward
returns, FRED parsing, and event-study math — all offline, no network.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_pricecache -v
"""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from ymir.plugins import _pricecache as pc


def _chart_payload(ts, adj=None, close=None):
    """Yahoo v8 chart JSON shape, trimmed to what the parser reads."""
    ind = {}
    if close is not None:
        ind["quote"] = [{"close": close}]
    if adj is not None:
        ind["adjclose"] = [{"adjclose": adj}]
    return {"chart": {"result": [{"timestamp": ts, "indicators": ind}], "error": None}}


# 2026-01-05 .. 2026-01-09 (Mon..Fri), midnight UTC
_TS = [1767571200 + i * 86400 for i in range(5)]
_D = ["2026-01-05", "2026-01-06", "2026-01-07", "2026-01-08", "2026-01-09"]


class ParseChartTest(unittest.TestCase):
    def test_prefers_adjclose(self):
        bars = pc.parse_chart(_chart_payload(_TS, adj=[1, 2, 3, 4, 5], close=[9, 9, 9, 9, 9]))
        self.assertEqual([b[1] for b in bars], [1.0, 2.0, 3.0, 4.0, 5.0])
        self.assertEqual([b[0] for b in bars], _D)

    def test_falls_back_to_close(self):
        bars = pc.parse_chart(_chart_payload(_TS, close=[9, 8, 7, 6, 5]))
        self.assertEqual([b[1] for b in bars], [9.0, 8.0, 7.0, 6.0, 5.0])

    def test_skips_null_bars(self):
        bars = pc.parse_chart(_chart_payload(_TS, adj=[1, None, 3, None, 5]))
        self.assertEqual([b[0] for b in bars], [_D[0], _D[2], _D[4]])

    def test_empty_result_is_empty(self):
        self.assertEqual(pc.parse_chart({"chart": {"result": None, "error": {"code": "Not Found"}}}), [])
        self.assertEqual(pc.parse_chart({}), [])


class MergeBarsTest(unittest.TestCase):
    def test_new_wins_on_same_date_and_sorted(self):
        old = [("2026-01-05", 10.0), ("2026-01-06", 11.0)]
        new = [("2026-01-06", 11.5), ("2026-01-07", 12.0)]
        self.assertEqual(
            pc.merge_bars(old, new),
            [("2026-01-05", 10.0), ("2026-01-06", 11.5), ("2026-01-07", 12.0)],
        )

    def test_merge_with_empty(self):
        bars = [("2026-01-05", 10.0)]
        self.assertEqual(pc.merge_bars([], bars), bars)
        self.assertEqual(pc.merge_bars(bars, []), bars)


class CacheRoundTripTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_save_then_load(self):
        bars = [("2026-01-05", 10.0), ("2026-01-06", 11.25)]
        pc.save_closes("NVDA", bars, cache_dir=self.dir)
        self.assertEqual(pc.load_closes("NVDA", cache_dir=self.dir), bars)

    def test_load_missing_is_empty(self):
        self.assertEqual(pc.load_closes("NOPE", cache_dir=self.dir), [])

    def test_ticker_normalized_to_filename(self):
        pc.save_closes("brk.b", [("2026-01-05", 1.0)], cache_dir=self.dir)
        self.assertTrue((self.dir / "BRK-B.csv").exists())
        self.assertEqual(pc.load_closes("BRK-B", cache_dir=self.dir), [("2026-01-05", 1.0)])

    def test_load_skips_malformed_rows(self):
        (self.dir / "BAD.csv").write_text("date,close\n2026-01-05,10.0\ngarbage\n,\n2026-01-06,x\n")
        self.assertEqual(pc.load_closes("BAD", cache_dir=self.dir), [("2026-01-05", 10.0)])


class PriceOnOrAfterTest(unittest.TestCase):
    BARS = [("2026-01-05", 100.0), ("2026-01-06", 101.0), ("2026-01-20", 150.0)]

    def test_exact_date(self):
        self.assertEqual(pc.price_on_or_after(self.BARS, "2026-01-05"), 100.0)

    def test_next_available_within_gap(self):
        # Jan 4 is a Sunday; first mark Jan 5 is 1 day later — inside the gap
        self.assertEqual(pc.price_on_or_after(self.BARS, "2026-01-04"), 100.0)

    def test_gap_guard_returns_none(self):
        # first mark after Jan 7 is Jan 20 — 13 days, beyond max_gap_days=7.
        # This is the symbol-reuse guard: no fake near-zero returns.
        self.assertIsNone(pc.price_on_or_after(self.BARS, "2026-01-07"))

    def test_gap_widened_explicitly(self):
        self.assertEqual(pc.price_on_or_after(self.BARS, "2026-01-07", max_gap_days=14), 150.0)

    def test_after_series_end_is_none(self):
        self.assertIsNone(pc.price_on_or_after(self.BARS, "2026-02-01"))


class ForwardReturnTest(unittest.TestCase):
    BARS = [(d, c) for d, c in zip(_D, [100.0, 110.0, 121.0, 133.1, 146.41])]

    def test_one_trading_day(self):
        self.assertAlmostEqual(pc.forward_return_from(self.BARS, "2026-01-05", 1), 0.10)

    def test_multi_trading_days_skip_weekend_semantics(self):
        # trading days are POSITIONS in the series, not calendar days
        self.assertAlmostEqual(pc.forward_return_from(self.BARS, "2026-01-05", 4), 0.4641)

    def test_beyond_end_is_none(self):
        self.assertIsNone(pc.forward_return_from(self.BARS, "2026-01-08", 2))

    def test_entry_respects_gap_guard(self):
        self.assertIsNone(pc.forward_return_from(self.BARS, "2025-11-01", 1))


class FredParseTest(unittest.TestCase):
    def test_parses_and_skips_missing(self):
        text = "DATE,DGS10\n2026-01-05,4.21\n2026-01-06,.\n2026-01-07,4.18\n"
        self.assertEqual(
            pc.parse_fred_csv(text),
            [("2026-01-05", 4.21), ("2026-01-07", 4.18)],
        )

    def test_garbage_is_empty(self):
        self.assertEqual(pc.parse_fred_csv("<html>nope</html>"), [])


class EventStudyTest(unittest.TestCase):
    BARS = [(1000, 100.0), (1060, 102.0), (1120, 101.0), (1180, 105.0)]

    def test_pct_move_between_timestamps(self):
        # first bar at/after t0=1000 → 100.0; last bar at/before t1=1120 → 101.0
        self.assertAlmostEqual(pc.pct_move(self.BARS, 1000, 1120), 0.01)

    def test_t0_between_bars_snaps_forward(self):
        self.assertAlmostEqual(pc.pct_move(self.BARS, 1001, 1180), 105.0 / 102.0 - 1.0)

    def test_empty_window_is_none(self):
        self.assertIsNone(pc.pct_move(self.BARS, 1181, 2000))
        self.assertIsNone(pc.pct_move([], 0, 10**10))


class DailyUrlTest(unittest.TestCase):
    def test_full_history_uses_period1_zero_never_range_max(self):
        # range=max silently downgrades interval=1d to 3mo bars (observed live
        # 2026-08-04: 168 quarterly bars) — explicit periods keep 1d granularity
        url = pc._daily_url("AAPL", None, now=1754300000)
        self.assertIn("period1=0", url)
        self.assertIn("period2=1754300000", url)
        self.assertIn("interval=1d", url)
        self.assertNotIn("range=", url)

    def test_incremental_starts_at_start_date(self):
        url = pc._daily_url("BRK.B", "2026-07-01", now=1754300000)
        self.assertIn("/BRK-B?", url)
        self.assertIn("period1=1782864000", url)  # 2026-07-01 UTC midnight
        self.assertIn("interval=1d", url)

    def test_minute_url_uses_range_style(self):
        # period1/period2 with interval=1m 422s ("1m data not available for
        # startTime=...", observed live 2026-08-04); range=5d keeps 1m bars
        url = pc._minute_url("spy")
        self.assertIn("/SPY?", url)
        self.assertIn("range=5d", url)
        self.assertIn("interval=1m", url)
        self.assertNotIn("period1", url)


class RefreshRebaseTest(unittest.TestCase):
    """Yahoo re-bases the WHOLE adjusted-close history on splits/dividends.
    The incremental fetch starts AT the last cached date, so the overlapping
    bar is a basis probe: a >0.5% mismatch means the cache is on a stale
    basis — discard and refetch full history, never merge a phantom cliff."""

    # post-10:1-split rebased history as Yahoo would serve it today
    REBASED = [("2026-01-05", 100.0), ("2026-01-06", 101.0), ("2026-01-07", 102.0)]

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.calls: list = []

    def tearDown(self):
        self.tmp.cleanup()

    def _fake_fetch(self, ticker, start_iso=None):
        self.calls.append(start_iso)
        if start_iso is None:
            return list(self.REBASED)
        return [b for b in self.REBASED if b[0] >= start_iso]

    def test_basis_mismatch_discards_cache_and_refetches_full(self):
        # cache still on the pre-split basis (10x scale)
        pc.save_closes("AAA", [("2026-01-05", 1000.0), ("2026-01-06", 1010.0)],
                       cache_dir=self.dir)
        with mock.patch.object(pc, "fetch_daily", side_effect=self._fake_fetch):
            bars = pc.refresh("AAA", cache_dir=self.dir)
        self.assertEqual(bars, self.REBASED)  # no -90% phantom cliff
        self.assertEqual(self.calls, ["2026-01-06", None])
        self.assertEqual(pc.load_closes("AAA", cache_dir=self.dir), self.REBASED)

    def test_matching_overlap_merges_incrementally(self):
        pc.save_closes("AAA", [("2026-01-05", 100.0), ("2026-01-06", 101.0)],
                       cache_dir=self.dir)
        with mock.patch.object(pc, "fetch_daily", side_effect=self._fake_fetch):
            bars = pc.refresh("AAA", cache_dir=self.dir)
        self.assertEqual(bars, self.REBASED)
        self.assertEqual(self.calls, ["2026-01-06"])  # one incremental fetch

    def test_sub_tolerance_drift_merges(self):
        # a 0.05% overlap drift (float noise, tiny vendor revision) is not a
        # re-base — keep the incremental path
        pc.save_closes("AAA", [("2026-01-05", 100.0), ("2026-01-06", 101.05)],
                       cache_dir=self.dir)
        with mock.patch.object(pc, "fetch_daily", side_effect=self._fake_fetch):
            bars = pc.refresh("AAA", cache_dir=self.dir)
        self.assertEqual(self.calls, ["2026-01-06"])
        self.assertEqual(bars, self.REBASED)  # newer fetch wins the overlap


class FinalClosesOnlyTest(unittest.TestCase):
    """The daily cache stores FINAL closes only: a bar dated on a still-open
    US/Eastern session is a live quote Yahoo keeps rewriting — it must never
    be persisted as that day's close."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    @staticmethod
    def _fetch(ticker, start_iso=None):
        # Yahoo includes the in-progress Wednesday bar mid-session
        return [("2026-01-06", 101.0), ("2026-01-07", 102.5)]

    def _refresh(self, now_utc):
        pc.save_closes("AAA", [("2026-01-05", 100.0)], cache_dir=self.dir)
        with mock.patch.object(pc, "fetch_daily", side_effect=self._fetch), \
                mock.patch.object(pc, "_utcnow", return_value=now_utc, create=True):
            return pc.refresh("AAA", cache_dir=self.dir)

    def test_open_session_bar_dropped(self):
        # Wed 2026-01-07 15:00 UTC = 10:00 ET — session open
        bars = self._refresh(datetime(2026, 1, 7, 15, 0, tzinfo=timezone.utc))
        self.assertEqual(bars, [("2026-01-05", 100.0), ("2026-01-06", 101.0)])
        self.assertEqual(pc.load_closes("AAA", cache_dir=self.dir), bars)

    def test_after_close_bar_kept(self):
        # Wed 21:30 UTC = 16:30 ET — session closed, the bar is final
        bars = self._refresh(datetime(2026, 1, 7, 21, 30, tzinfo=timezone.utc))
        self.assertIn(("2026-01-07", 102.5), bars)

    def test_weekend_always_closed(self):
        # Sat: nothing is in progress, whatever Yahoo returned is final
        bars = self._refresh(datetime(2026, 1, 10, 15, 0, tzinfo=timezone.utc))
        self.assertIn(("2026-01-07", 102.5), bars)


class NeedsRefreshTest(unittest.TestCase):
    def test_fresh_friday_close_ok_over_weekend(self):
        # Sat/Sun with Friday's bar cached → no refresh needed
        self.assertFalse(pc.needs_refresh("2026-01-09", today="2026-01-10"))
        self.assertFalse(pc.needs_refresh("2026-01-09", today="2026-01-11"))

    def test_stale_midweek(self):
        self.assertTrue(pc.needs_refresh("2026-01-06", today="2026-01-08"))

    def test_empty_cache_always_refreshes(self):
        self.assertTrue(pc.needs_refresh(None, today="2026-01-08"))


if __name__ == "__main__":
    unittest.main()
