"""backtest evaluator: forward returns, Spearman rank IC, and per-horizon edge
metrics — all on synthetic prices/signals (no TF, no model load).

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_backtest -v
"""

from __future__ import annotations

import unittest

import numpy as np

from ymir.plugins import backtest as bt

_DATES = [f"2026-01-{d:02d}" for d in range(1, 8)]  # d0..d6


def _prices(closes_by_ticker: dict) -> dict:
    idx = {d: i for i, d in enumerate(_DATES)}
    return {
        t.upper(): {"closes": np.asarray(cs, dtype=float), "idx": dict(idx)}
        for t, cs in closes_by_ticker.items()
    }


def _row(ticker, prob, horizon="1w", status="buy_candidate", as_of="2026-01-01"):
    return {
        "ticker": ticker, "best_pred_prob": prob, "best_horizon": horizon,
        "status": status, "as_of_close_date": as_of,
    }


class ForwardReturnTest(unittest.TestCase):
    def setUp(self):
        self.p = _prices({"AAA": [100, 105, 108, 110, 112, 121, 130]})

    def test_one_day_forward(self):
        self.assertAlmostEqual(bt.forward_return(self.p, "AAA", "2026-01-01", 1), 0.05)

    def test_multi_day_forward(self):
        self.assertAlmostEqual(bt.forward_return(self.p, "AAA", "2026-01-01", 5), 0.21)

    def test_beyond_series_is_none(self):
        # d6 is the last bar; +1 has no forward data
        self.assertIsNone(bt.forward_return(self.p, "AAA", "2026-01-07", 1))

    def test_unknown_ticker_or_date(self):
        self.assertIsNone(bt.forward_return(self.p, "ZZZ", "2026-01-01", 1))
        self.assertIsNone(bt.forward_return(self.p, "AAA", "1999-01-01", 1))

    def test_case_insensitive_ticker(self):
        self.assertAlmostEqual(bt.forward_return(self.p, "aaa", "2026-01-01", 1), 0.05)


class SpearmanTest(unittest.TestCase):
    def test_perfect_positive(self):
        self.assertAlmostEqual(bt._spearman(np.array([1., 2, 3, 4]), np.array([1., 2, 3, 4])), 1.0)

    def test_perfect_negative(self):
        self.assertAlmostEqual(bt._spearman(np.array([1., 2, 3, 4]), np.array([4., 3, 2, 1])), -1.0)

    def test_constant_is_none(self):
        self.assertIsNone(bt._spearman(np.array([1., 2, 3]), np.array([5., 5, 5])))

    def test_too_few_is_none(self):
        self.assertIsNone(bt._spearman(np.array([1., 2]), np.array([1., 2])))


class EvaluateTest(unittest.TestCase):
    def setUp(self):
        # 1w horizon (5 trading days): forward from d0 uses index 5.
        self.p = _prices({
            "G": [100, 0, 0, 0, 0, 110],   # +10%
            "M": [100, 0, 0, 0, 0, 100],   #   0%
            "B": [100, 0, 0, 0, 0, 90],    # -10%
        })
        self.rows = [
            _row("G", 0.9, status="buy_candidate"),
            _row("M", 0.5, status="no_buy"),
            _row("B", 0.1, status="no_buy"),
        ]

    def test_perfect_ranking_ic_is_one(self):
        m = bt.evaluate(self.rows, self.p)["horizons"]["1w"]
        self.assertEqual(m["n"], 3)
        self.assertEqual(m["n_buys"], 1)
        self.assertAlmostEqual(m["rank_ic"], 1.0)

    def test_buy_vs_universe_edge(self):
        m = bt.evaluate(self.rows, self.p)["horizons"]["1w"]
        self.assertAlmostEqual(m["buy_mean_fwd"], 0.10)
        self.assertAlmostEqual(m["universe_mean_fwd"], 0.0)   # (0.10+0-0.10)/3
        self.assertAlmostEqual(m["edge_vs_universe"], 0.10)
        self.assertAlmostEqual(m["buy_hit_rate"], 1.0)
        self.assertAlmostEqual(m["universe_hit_rate"], 1 / 3)

    def test_rows_without_forward_data_are_skipped(self):
        # a horizon with no completable forward return contributes nothing
        rows = [_row("G", 0.9, horizon="6m")]  # 126d forward not in a 6-bar series
        out = bt.evaluate(rows, self.p)
        self.assertEqual(out["n_evaluated"], 0)
        self.assertNotIn("6m", out["horizons"])

    def test_nan_prob_dropped(self):
        rows = self.rows + [_row("G", float("nan"))]
        m = bt.evaluate(rows, self.p)["horizons"]["1w"]
        self.assertEqual(m["n"], 3)  # the NaN row is ignored


class ReportTest(unittest.TestCase):
    def test_report_has_caveat_and_horizon(self):
        p = _prices({"G": [100, 0, 0, 0, 0, 110], "B": [100, 0, 0, 0, 0, 90]})
        rows = [_row("G", 0.9), _row("B", 0.1, status="no_buy")]
        report = bt.format_report(bt.evaluate(rows, p))
        self.assertIn("[1w]", report)
        self.assertIn("rank IC", report)
        self.assertIn("leakage", report.lower())

    def test_empty_report_is_graceful(self):
        report = bt.format_report({"horizons": {}, "n_rows": 0, "n_evaluated": 0})
        self.assertIn("No horizon", report)


if __name__ == "__main__":
    unittest.main()
