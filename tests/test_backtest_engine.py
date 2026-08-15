"""backtest engine (honesty kit): equity curve, entry-mode guard, control
arms, factor harness, entity stats — synthetic data, hand-computed answers.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_backtest_engine -v
"""

from __future__ import annotations

import unittest

import numpy as np

from ymir.plugins import backtest as bt

_D = [f"2026-01-{d:02d}" for d in range(5, 10)]  # d0..d4, Mon..Fri


def _series(closes):
    return bt.bars_to_series(list(zip(_D, closes)))


SPY = _series([100.0, 101.0, 102.0, 103.0, 104.0])


class BarsToSeriesTest(unittest.TestCase):
    def test_bridge_shape(self):
        s = _series([1.0, 2.0, 3.0, 4.0, 5.0])
        self.assertEqual(list(s["closes"]), [1.0, 2.0, 3.0, 4.0, 5.0])
        self.assertEqual(s["idx"]["2026-01-07"], 2)
        self.assertEqual(s["dates"][0], "2026-01-05")


class EquityCurveTest(unittest.TestCase):
    """Two overlapping positions, hand-computed daily-rebalanced curve.

    A (+10%/day) contributes returns d1..d4; B (flat) contributes d2..d3.
    daily = d1:10%, d2:mean(10,0)=5%, d3:5%, d4:10%
    curve = 10000, 11000, 11550, 12127.5, 13340.25
    """

    PRICES = {
        "AAA": _series([10.0, 11.0, 12.1, 13.31, 14.641]),
        "BBB": _series([20.0, 20.0, 20.0, 20.0, 20.0]),
    }
    TRADES = [
        {"ticker": "AAA", "entry_date": "2026-01-05", "exit_date": "2026-01-09"},
        {"ticker": "BBB", "entry_date": "2026-01-06", "exit_date": "2026-01-08"},
    ]

    def test_hand_computed_curve(self):
        c = bt.equity_curve(self.TRADES, self.PRICES, SPY, start_capital=10_000.0)
        np.testing.assert_allclose(
            c["portfolio"], [10000.0, 11000.0, 11550.0, 12127.5, 13340.25]
        )

    def test_spy_benchmark_same_window(self):
        c = bt.equity_curve(self.TRADES, self.PRICES, SPY)
        self.assertAlmostEqual(c["spy"][-1], 10_000.0 * 104.0 / 100.0)

    def test_open_position_counts(self):
        c = bt.equity_curve(self.TRADES, self.PRICES, SPY)
        self.assertEqual(list(c["open_positions"]), [0, 1, 2, 2, 1])

    def test_no_trades_flat_curve(self):
        c = bt.equity_curve([], self.PRICES, SPY)
        np.testing.assert_allclose(c["portfolio"], [10000.0] * 5)


class RunTradesTest(unittest.TestCase):
    PRICES = {"AAA": _series([100.0, 110.0, 121.0, 133.1, 146.41])}

    def _sig(self, signal="2026-01-05", knowable="2026-01-05"):
        return {"ticker": "AAA", "signal_date": signal, "knowable_date": knowable}

    def test_knowable_mode_enters_next_trading_day(self):
        # knowable Jan 5 -> entry Jan 6 (110), exit 2 tds later Jan 8 (133.1)
        rows = bt.run_trades(
            [self._sig()], self.PRICES, SPY, entry_mode="knowable", hold_days=2
        )
        self.assertAlmostEqual(rows[0]["ret"], 133.1 / 110.0 - 1.0)
        self.assertEqual(rows[0]["entry_date"], "2026-01-06")

    def test_signal_mode_refused_when_knowable_differs(self):
        # signal-date entry on disclosure-shaped data is the false peak
        with self.assertRaises(ValueError):
            bt.run_trades(
                [self._sig(knowable="2026-01-07")], self.PRICES, SPY,
                entry_mode="signal_date", hold_days=1,
            )

    def test_signal_mode_override_allows_it(self):
        rows = bt.run_trades(
            [self._sig(knowable="2026-01-07")], self.PRICES, SPY,
            entry_mode="signal_date", hold_days=1, i_know_this_is_impossible=True,
        )
        self.assertAlmostEqual(rows[0]["ret"], 0.10)

    def test_open_trade_marked_not_dropped(self):
        rows = bt.run_trades(
            [self._sig()], self.PRICES, SPY, entry_mode="knowable",
            hold_days=30, allow_open=True,
        )
        self.assertTrue(rows[0]["open"])
        # marked to the last bar: 146.41 from a 110 entry
        self.assertAlmostEqual(rows[0]["ret"], 146.41 / 110.0 - 1.0)

    def test_open_trade_dropped_without_allow_open(self):
        rows = bt.run_trades(
            [self._sig()], self.PRICES, SPY, entry_mode="knowable", hold_days=30
        )
        self.assertEqual(rows, [])

    def test_spy_excess_same_window(self):
        rows = bt.run_trades(
            [self._sig()], self.PRICES, SPY, entry_mode="knowable", hold_days=2
        )
        spy_ret = 103.0 / 101.0 - 1.0  # Jan 6 -> Jan 8, same window
        self.assertAlmostEqual(rows[0]["spy_ret"], spy_ret)
        self.assertAlmostEqual(rows[0]["excess"], rows[0]["ret"] - spy_ret)


class ExitDateBeyondDataTest(unittest.TestCase):
    """exit_date months past the end of the price data (delisting, short
    vendor history) must behave like the hold_days path: dropped, or marked
    open under allow_open — never booked as a realized close. Guards the
    docstring's 'never silently clamped' contract."""

    PRICES = {"AAA": _series([100.0, 110.0, 121.0, 133.1, 146.41])}

    def _sig(self, exit_date="2026-06-01"):
        return {
            "ticker": "AAA", "signal_date": "2026-01-05",
            "knowable_date": "2026-01-05", "exit_date": exit_date,
        }

    def test_exit_past_data_dropped_without_allow_open(self):
        rows = bt.run_trades([self._sig()], self.PRICES, SPY, entry_mode="knowable")
        self.assertEqual(rows, [])

    def test_exit_past_data_marked_open_with_allow_open(self):
        rows = bt.run_trades(
            [self._sig()], self.PRICES, SPY, entry_mode="knowable", allow_open=True
        )
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["open"])
        # marked to the last bar: 146.41 from a 110 entry
        self.assertAlmostEqual(rows[0]["ret"], 146.41 / 110.0 - 1.0)

    def test_exit_within_gap_still_closes(self):
        # exit Sunday Jan 11 with the last bar Friday Jan 9: a weekend gap
        # is a normal close at the prior bar, not beyond-data
        rows = bt.run_trades(
            [self._sig(exit_date="2026-01-11")], self.PRICES, SPY,
            entry_mode="knowable",
        )
        self.assertEqual(len(rows), 1)
        self.assertFalse(rows[0]["open"])
        self.assertEqual(rows[0]["exit_date"], "2026-01-09")


class RandomBaselineTest(unittest.TestCase):
    def test_deterministic_and_centered(self):
        rets = {f"T{i}": 0.01 * i for i in range(10)}  # 0% .. 9%
        a = bt.random_baseline(rets, n_picks=3, n_trials=50, seed=7)
        b = bt.random_baseline(rets, n_picks=3, n_trials=50, seed=7)
        self.assertEqual(a["mean"], b["mean"])  # seeded -> reproducible
        self.assertAlmostEqual(a["mean"], 0.045, delta=0.01)  # ~universe mean

    def test_zscore_flags_luck(self):
        rets = {f"T{i}": 0.01 * i for i in range(10)}
        z = bt.random_baseline(rets, n_picks=3, n_trials=200, seed=1,
                               strategy_ret=0.08)
        self.assertGreater(z["z"], 2.0)  # picking the top names isn't luck


class FactorHarnessTest(unittest.TestCase):
    TABLE = {
        "AAA": {"lobby": 10.0, "contracts": 100.0},
        "BBB": {"lobby": 20.0, "contracts": 200.0},
        "CCC": {"lobby": 30.0, "contracts": 300.0},
        "DDD": {"lobby": 0.0, "contracts": 0.0},
    }

    def test_composite_topk(self):
        ranked = bt.composite_rank(self.TABLE)
        self.assertEqual([t for t, _ in ranked[:2]], ["CCC", "BBB"])
        self.assertEqual(bt.top_k(ranked, 2), ["CCC", "BBB"])

    def test_zscores_scale_free(self):
        # scaling one factor by 1000x must not change the ranking
        scaled = {t: {"lobby": f["lobby"] * 1000, "contracts": f["contracts"]}
                  for t, f in self.TABLE.items()}
        self.assertEqual(
            [t for t, _ in bt.composite_rank(self.TABLE)],
            [t for t, _ in bt.composite_rank(scaled)],
        )

    def test_monthly_ic_sign(self):
        scores = {"AAA": 1.0, "BBB": 2.0, "CCC": 3.0, "DDD": 4.0}
        aligned = {"AAA": 0.01, "BBB": 0.02, "CCC": 0.03, "DDD": 0.04}
        inverted = {"AAA": 0.04, "BBB": 0.03, "CCC": 0.02, "DDD": 0.01}
        self.assertAlmostEqual(bt.monthly_ic(scores, aligned), 1.0)
        self.assertAlmostEqual(bt.monthly_ic(scores, inverted), -1.0)


class EntityStatsTest(unittest.TestCase):
    ROWS = (
        [{"entity": "pelosi", "excess": 0.05, "ret": 0.10} for _ in range(5)]
        + [{"entity": "pelosi", "excess": -0.01, "ret": -0.02}]
        + [{"entity": "oneoff", "excess": 0.50, "ret": 0.60}]
    )

    def test_min_trades_gate(self):
        stats = bt.entity_stats(self.ROWS, min_trades=5)
        self.assertIn("pelosi", stats)
        self.assertNotIn("oneoff", stats)  # 1 lucky trade != a track record

    def test_win_and_beat_rates(self):
        s = bt.entity_stats(self.ROWS, min_trades=5)["pelosi"]
        self.assertEqual(s["n"], 6)
        self.assertAlmostEqual(s["win_rate"], 5 / 6)
        self.assertAlmostEqual(s["beat_spy_rate"], 5 / 6)
        self.assertAlmostEqual(s["avg_excess"], (0.05 * 5 - 0.01) / 6)


if __name__ == "__main__":
    unittest.main()
