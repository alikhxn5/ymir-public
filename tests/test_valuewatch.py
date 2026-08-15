"""valuewatch: Graham formula, growth fit, quoteSummary parsing, zone/crossing
state machine, watch-set discovery, evaluate() and message formatting — all
pure functions, offline, no network.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_valuewatch -v
"""

from __future__ import annotations

import unittest

from ymir.plugins import valuewatch as vw

# Quarter-end dates and an EPS series growing exactly 10%/yr in the module's
# own year convention (days/365.25), so the log-linear fit recovers 10.0.
_QDATES = ["2025-03-31", "2025-06-30", "2025-09-30", "2025-12-31", "2026-03-31"]


def _series(rate: float, dates: list[str] | None = None) -> list[tuple[str, float]]:
    from datetime import date

    dates = dates or _QDATES
    d0 = date.fromisoformat(dates[0])
    out = []
    for d in dates:
        years = (date.fromisoformat(d) - d0).days / 365.25
        out.append((d, 1.0 * (1.0 + rate) ** years))
    return out


class GrahamValueTest(unittest.TestCase):
    def test_known_inputs(self):
        # V = EPS * (8.5 + 2g) * 4.4 / Y ; Y=4.4 cancels the 4.4 factor
        self.assertAlmostEqual(vw.graham_value(10.0, 0.0, 4.4), 85.0)
        self.assertAlmostEqual(vw.graham_value(5.0, 7.5, 4.4), 117.5)

    def test_growth_capped_at_15(self):
        self.assertAlmostEqual(
            vw.graham_value(5.0, 40.0, 4.4), vw.graham_value(5.0, 15.0, 4.4)
        )

    def test_growth_floored_at_0(self):
        self.assertAlmostEqual(
            vw.graham_value(5.0, -10.0, 4.4), vw.graham_value(5.0, 0.0, 4.4)
        )

    def test_nonpositive_eps_skipped(self):
        self.assertIsNone(vw.graham_value(0.0, 5.0, 4.4))
        self.assertIsNone(vw.graham_value(-1.2, 5.0, 4.4))

    def test_nonpositive_yield_skipped(self):
        self.assertIsNone(vw.graham_value(5.0, 5.0, 0.0))
        self.assertIsNone(vw.graham_value(5.0, 5.0, -0.1))


class EstimateGrowthTest(unittest.TestCase):
    def test_recovers_exact_exponential_growth(self):
        self.assertAlmostEqual(vw.estimate_growth(_series(0.10)), 10.0, delta=0.5)

    def test_flat_series_is_zero(self):
        flat = [(d, 2.0) for d in _QDATES]
        self.assertAlmostEqual(vw.estimate_growth(flat), 0.0, delta=1e-6)

    def test_declining_series_floors_at_zero(self):
        self.assertEqual(vw.estimate_growth(_series(-0.30)), 0.0)

    def test_huge_growth_caps_at_15(self):
        self.assertEqual(vw.estimate_growth(_series(2.0)), 15.0)

    def test_fewer_than_4_positive_quarters_is_zero(self):
        self.assertEqual(vw.estimate_growth(_series(0.10)[:3]), 0.0)
        # 5 quarters but only 3 positive -> conservative 0
        mixed = _series(0.10)
        mixed[1] = (mixed[1][0], -0.5)
        mixed[3] = (mixed[3][0], 0.0)
        self.assertEqual(vw.estimate_growth(mixed), 0.0)

    def test_empty_is_zero(self):
        self.assertEqual(vw.estimate_growth([]), 0.0)


class ParseQuoteSummaryTest(unittest.TestCase):
    def _payload(self):
        return {
            "quoteSummary": {
                "result": [
                    {
                        "defaultKeyStatistics": {"trailingEps": {"raw": 6.52}},
                        "earnings": {
                            "earningsChart": {
                                "quarterly": [
                                    {
                                        "actual": {"raw": 1.05},
                                        "periodEndDate": {"fmt": "2025-07-31"},
                                    },
                                    {
                                        "actual": {"raw": 1.30},
                                        "periodEndDate": {"fmt": "2025-10-31"},
                                    },
                                    {  # missing actual -> dropped
                                        "actual": None,
                                        "periodEndDate": {"fmt": "2026-01-31"},
                                    },
                                ]
                            }
                        },
                    }
                ],
                "error": None,
            }
        }

    def test_happy_path(self):
        out = vw.parse_quote_summary(self._payload())
        self.assertEqual(out["eps_ttm"], 6.52)
        self.assertEqual(
            out["quarterly_eps"], [("2025-07-31", 1.05), ("2025-10-31", 1.30)]
        )

    def test_missing_eps_is_none(self):
        p = self._payload()
        p["quoteSummary"]["result"][0]["defaultKeyStatistics"] = {}
        self.assertIsNone(vw.parse_quote_summary(p))

    def test_garbage_is_none(self):
        self.assertIsNone(vw.parse_quote_summary({}))
        self.assertIsNone(vw.parse_quote_summary({"quoteSummary": {"result": None}}))


class ZoneCrossingTest(unittest.TestCase):
    def test_zones(self):
        self.assertEqual(vw.zone_of(49.0, 100.0), "bargain")  # < 0.5x
        self.assertEqual(vw.zone_of(50.0, 100.0), "watch")
        self.assertEqual(vw.zone_of(100.0, 100.0), "watch")
        self.assertEqual(vw.zone_of(101.0, 100.0), "above")

    def test_baseline_is_silent(self):
        self.assertIsNone(vw.crossing(None, "bargain"))
        self.assertIsNone(vw.crossing(None, "above"))

    def test_alert_on_entering_bargain(self):
        self.assertEqual(vw.crossing("watch", "bargain"), "bargain")
        self.assertEqual(vw.crossing("above", "bargain"), "bargain")
        self.assertIsNone(vw.crossing("bargain", "bargain"))

    def test_alert_on_recovering_above_value(self):
        self.assertEqual(vw.crossing("watch", "above"), "above")
        self.assertEqual(vw.crossing("bargain", "above"), "above")
        self.assertIsNone(vw.crossing("above", "above"))

    def test_no_alert_on_drift_into_watch(self):
        self.assertIsNone(vw.crossing("above", "watch"))
        self.assertIsNone(vw.crossing("bargain", "watch"))


class DiscoverTickersTest(unittest.TestCase):
    def test_merges_ticker_items_and_extras(self):
        items = [
            {"type": "movie", "query": "Up"},  # not a ticker item
            {"type": "ticker", "query": "nvda"},
            {"type": "ticker", "query": "BRK.B"},
            {"type": "artist", "query": "fakemink"},
            "garbage",
        ]
        out = vw.discover_tickers(items, ["msft", "NVDA", "", 42])
        self.assertEqual(out, ["NVDA", "BRK-B", "MSFT"])

    def test_empty_inputs(self):
        self.assertEqual(vw.discover_tickers([], []), [])


class ScoreTest(unittest.TestCase):
    def test_score_combines_inputs(self):
        s = vw.score_ticker("NVDA", 100.0, 10.0, _series(0.10), 4.4)
        self.assertEqual(s["ticker"], "NVDA")
        self.assertAlmostEqual(s["growth_pct"], 10.0, delta=0.5)
        # V = 10 * (8.5 + 2*~10) * 4.4/4.4 ~ 285
        self.assertAlmostEqual(s["value"], 285.0, delta=10.0)
        self.assertEqual(s["zone"], "bargain")

    def test_negative_eps_returns_none(self):
        self.assertIsNone(vw.score_ticker("XYZ", 100.0, -1.0, [], 4.4))

    def test_manual_override_beats_fit(self):
        s = vw.score_ticker(
            "NVDA", 100.0, 10.0, [], 4.4, growth_override=12.0
        )
        self.assertAlmostEqual(s["growth_pct"], 12.0)
        self.assertAlmostEqual(s["value"], 10.0 * (8.5 + 24.0))


class EvaluateTest(unittest.TestCase):
    def _score(self, sym, zone, ratio=0.4):
        return {
            "ticker": sym,
            "price": 40.0,
            "value": 100.0,
            "ratio": ratio,
            "zone": zone,
            "growth_pct": 5.0,
            "eps_ttm": 4.0,
        }

    def test_first_run_baselines_silently(self):
        state, alerts = vw.evaluate({}, [self._score("NVDA", "bargain")], now_ts=1.0)
        self.assertEqual(alerts, [])
        self.assertEqual(state["tickers"]["NVDA"]["zone"], "bargain")
        self.assertEqual(state["bargain_count"], 1)

    def test_alerts_only_on_crossings(self):
        prev = {"tickers": {"NVDA": {"zone": "watch"}, "MSFT": {"zone": "watch"}}}
        state, alerts = vw.evaluate(
            prev,
            [self._score("NVDA", "bargain"), self._score("MSFT", "watch", 0.8)],
            now_ts=2.0,
        )
        self.assertEqual(len(alerts), 1)
        self.assertIn("NVDA", alerts[0])
        self.assertIn("bargain", alerts[0].lower())
        self.assertEqual(state["bargain_count"], 1)

    def test_unscored_requested_ticker_keeps_prior_state(self):
        prev = {"tickers": {"NVDA": {"zone": "bargain"}, "OLD": {"zone": "watch"}}}
        state, alerts = vw.evaluate(prev, [], requested=["NVDA"], now_ts=3.0)
        self.assertEqual(alerts, [])
        self.assertEqual(state["tickers"]["NVDA"]["zone"], "bargain")
        self.assertNotIn("OLD", state["tickers"])  # dropped from watch set
        self.assertEqual(state["bargain_count"], 1)

    def test_total_outage_keeps_the_stale_updated_stamp(self):
        # every requested ticker failed to score (Yahoo block, curl_cffi
        # gone): the carried-forward state must NOT be stamped fresh, or
        # morningbrief serves a frozen bargain count as today's number.
        prev = {
            "tickers": {"NVDA": {"zone": "bargain", "ts": 1_000_000.0}},
            "bargain_count": 1,
            "updated": 1_000_000.0,
        }
        state, alerts = vw.evaluate(
            prev, [], requested=["NVDA"], now_ts=99_999_999.0
        )
        self.assertEqual(alerts, [])
        self.assertEqual(state["tickers"]["NVDA"]["zone"], "bargain")
        self.assertEqual(state["updated"], 1_000_000.0)  # not refreshed

    def test_partial_round_still_stamps_fresh(self):
        prev = {
            "tickers": {"NVDA": {"zone": "watch"}},
            "bargain_count": 0,
            "updated": 1_000_000.0,
        }
        state, _ = vw.evaluate(
            prev,
            [self._score("NVDA", "watch", 0.8)],
            requested=["NVDA", "MSFT"],
            now_ts=2_000_000.0,
        )
        self.assertEqual(state["updated"], 2_000_000.0)


class HandleOffloadTest(unittest.TestCase):
    """handle()'s watchlist read is blocking file IO and must run inside
    ctx.tasks.run_sync (repo rule: never block the event loop)."""

    def test_watchlist_load_runs_inside_run_sync(self):
        import asyncio
        from types import SimpleNamespace

        violations: list[str] = []

        class _Tasks:
            def __init__(self):
                self.inside = False

            async def run_sync(self, fn, *a, **k):
                self.inside = True
                try:
                    return fn(*a, **k)
                finally:
                    self.inside = False

        tasks = _Tasks()

        def _spy_load():
            if not tasks.inside:
                violations.append("_watchlist._load called on the event loop")
            return []

        ctx = SimpleNamespace(extras={}, tasks=tasks)
        msg = SimpleNamespace(text="value watch")
        real_load = vw._watchlist._load
        vw._watchlist._load = _spy_load
        try:
            reply = asyncio.run(vw.ValueWatchPlugin().handle(msg, {}, ctx))
        finally:
            vw._watchlist._load = real_load
        self.assertEqual(violations, [])
        self.assertIn("Nothing on the value watch set", reply.text)


class FormatTest(unittest.TestCase):
    def test_every_message_carries_disclaimer(self):
        s = {
            "ticker": "NVDA",
            "price": 40.0,
            "value": 100.0,
            "ratio": 0.4,
            "zone": "bargain",
            "growth_pct": 5.0,
            "eps_ttm": 4.0,
        }
        self.assertIn(vw.DISCLAIMER, vw.format_table([s]))
        self.assertIn(vw.DISCLAIMER, vw.format_table([]))
        self.assertIn(vw.DISCLAIMER, vw.format_alerts(["x"]))
        self.assertIn(vw.DISCLAIMER, vw.format_check(s))
        self.assertIn(vw.DISCLAIMER, vw.format_check(None, ticker="ZZZ"))

    def test_table_shows_ratio_and_zone(self):
        s = {
            "ticker": "NVDA",
            "price": 40.0,
            "value": 100.0,
            "ratio": 0.4,
            "zone": "bargain",
            "growth_pct": 5.0,
            "eps_ttm": 4.0,
        }
        text = vw.format_table([s])
        self.assertIn("NVDA", text)
        self.assertIn("0.40", text)
        self.assertIn("bargain", text)


class ParseCommandTest(unittest.TestCase):
    def test_check_one_ticker(self):
        self.assertEqual(vw.parse_command("value check NVDA"), ("check", "NVDA"))
        self.assertEqual(vw.parse_command("check brk.b value"), ("check", "BRK-B"))

    def test_watch_table_default(self):
        self.assertEqual(vw.parse_command("value watch"), ("watch", None))
        self.assertEqual(vw.parse_command("show intrinsic values"), ("watch", None))


if __name__ == "__main__":
    unittest.main()
