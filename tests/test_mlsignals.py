"""mlsignals bridge: reading/formatting the external LSTM model's signal CSVs
(pure stdlib, no TF) and the refresh guardrails. Synthetic CSVs match the real
run_live_signals.py schema.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_mlsignals -v
"""

from __future__ import annotations

import csv
import tempfile
import unittest
from datetime import date
from pathlib import Path

from ymir.plugins import mlsignals

_COLS = [
    "run_date", "date", "as_of_close_date", "ticker", "status",
    "best_horizon", "best_pred_prob", "best_pred_std", "best_adj_prob", "close",
]


def _write_scores(repo: Path, run_date: str, rows: list[dict]) -> Path:
    sig = repo / "signals"
    sig.mkdir(parents=True, exist_ok=True)
    path = sig / f"live_scores_{run_date}.csv"
    with path.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=_COLS)
        w.writeheader()
        for r in rows:
            base = {c: "" for c in _COLS}
            base.update(r)
            w.writerow(base)
    return path


def _buy(ticker, prob, std, adj, horizon="1w", close=100.0, run_date="2026-07-21"):
    return {
        "run_date": run_date, "date": run_date, "as_of_close_date": run_date,
        "ticker": ticker, "status": "buy_candidate", "best_horizon": horizon,
        "best_pred_prob": prob, "best_pred_std": std, "best_adj_prob": adj,
        "close": close,
    }


class ReadSignalsTest(unittest.TestCase):
    def setUp(self):
        self._d = tempfile.TemporaryDirectory()
        self.repo = Path(self._d.name)

    def tearDown(self):
        self._d.cleanup()

    def test_none_when_no_signals(self):
        self.assertIsNone(mlsignals.read_latest_signals(self.repo))

    def test_parses_and_sorts_buy_candidates(self):
        _write_scores(self.repo, "2026-07-21", [
            _buy("NVDA", 0.81, 0.05, 0.81),
            {"run_date": "2026-07-21", "ticker": "XYZ", "status": "no_buy",
             "best_pred_prob": 0.10, "best_adj_prob": 0.10},
            _buy("AMD", 0.90, 0.04, 0.90),
            {"run_date": "2026-07-21", "ticker": "ERR", "status": "error:ValueError"},
        ])
        sig = mlsignals.read_latest_signals(self.repo, today=date(2026, 7, 21))
        self.assertIsNotNone(sig)
        self.assertEqual(sig["total"], 4)
        # only buy_candidates, sorted by adj_prob desc
        self.assertEqual([b["ticker"] for b in sig["buys"]], ["AMD", "NVDA"])
        self.assertEqual(sig["buys"][0]["prob"], 0.90)
        self.assertFalse(sig["stale"])
        self.assertEqual(sig["age_days"], 0)
        self.assertEqual(sig["data_through"], "2026-07-21")

    def test_picks_newest_file(self):
        _write_scores(self.repo, "2026-07-18", [_buy("OLD", 0.99, 0.01, 0.99, run_date="2026-07-18")])
        _write_scores(self.repo, "2026-07-21", [_buy("NEW", 0.80, 0.05, 0.80)])
        sig = mlsignals.read_latest_signals(self.repo, today=date(2026, 7, 21))
        self.assertEqual([b["ticker"] for b in sig["buys"]], ["NEW"])

    def test_staleness_flagged(self):
        _write_scores(self.repo, "2026-07-01", [_buy("OLD", 0.9, 0.02, 0.9, run_date="2026-07-01")])
        sig = mlsignals.read_latest_signals(self.repo, max_age_days=5, today=date(2026, 7, 21))
        self.assertTrue(sig["stale"])
        self.assertEqual(sig["age_days"], 20)

    def test_nan_probs_dropped(self):
        _write_scores(self.repo, "2026-07-21", [
            {"run_date": "2026-07-21", "ticker": "BAD", "status": "buy_candidate",
             "best_pred_prob": "nan", "best_adj_prob": "nan"},
            _buy("GOOD", 0.77, 0.03, 0.77),
        ])
        sig = mlsignals.read_latest_signals(self.repo, today=date(2026, 7, 21))
        self.assertEqual([b["ticker"] for b in sig["buys"]], ["GOOD"])


class FormatBlockTest(unittest.TestCase):
    def test_buys_rendered_with_uncertainty(self):
        sig = {"as_of_date": "2026-07-21", "total": 3, "stale": False, "age_days": 0,
               "buys": [{"ticker": "AMD", "prob": 0.90, "std": 0.04, "adj_prob": 0.90, "horizon": "1w"}]}
        block = mlsignals.format_signal_block(sig)
        self.assertIn("AMD", block)
        self.assertIn("90%", block)
        self.assertIn("±4%", block)
        self.assertIn("1w", block)
        self.assertIn("not advice", block.lower())

    def test_no_buys_message(self):
        sig = {"as_of_date": "2026-07-21", "total": 50, "stale": False, "buys": []}
        block = mlsignals.format_signal_block(sig)
        self.assertIn("No BUY candidates", block)

    def test_stale_marker(self):
        sig = {"as_of_date": "2026-07-01", "total": 1, "stale": True, "age_days": 20,
               "buys": [{"ticker": "X", "prob": 0.8, "std": 0.05, "adj_prob": 0.8, "horizon": "1m"}]}
        self.assertIn("STALE", mlsignals.format_signal_block(sig))

    def test_data_through_shown_when_lagging_run_date(self):
        # run/decision date is today but the price data is months old — the
        # header must say so rather than implying fresh data.
        sig = {"as_of_date": "2026-07-22", "data_through": "2026-04-23",
               "total": 1, "stale": False, "age_days": 0,
               "buys": [{"ticker": "AIFU", "prob": 0.21, "std": 0.02, "adj_prob": 0.21, "horizon": "6m"}]}
        block = mlsignals.format_signal_block(sig)
        self.assertIn("data through 2026-04-23", block)

    def test_data_through_hidden_when_same_as_run(self):
        sig = {"as_of_date": "2026-07-22", "data_through": "2026-07-22",
               "total": 1, "stale": False, "age_days": 0,
               "buys": [{"ticker": "X", "prob": 0.8, "std": 0.05, "adj_prob": 0.8, "horizon": "1m"}]}
        self.assertNotIn("data through", mlsignals.format_signal_block(sig))


class LedgerStaleGuardTest(unittest.TestCase):
    """A stale signal file must never be ledgered: log_ml_buys keys rows to
    the model's as_of_date, so logging a days-old file would credit the
    scoreboard with returns earned before the pick was ever surfaced."""

    @staticmethod
    def _ctx(calls: list):
        from types import SimpleNamespace

        async def run_sync(fn, *a, **k):
            calls.append((fn, a))
            return 0

        return SimpleNamespace(tasks=SimpleNamespace(run_sync=run_sync))

    def test_stale_signal_logs_nothing(self):
        import asyncio

        calls: list = []
        sig = {"as_of_date": "2026-07-27", "stale": True,
               "buys": [{"ticker": "NVDA", "adj_prob": 0.8, "horizon": "1w"}]}
        asyncio.run(mlsignals._ledger(self._ctx(calls), sig))
        self.assertEqual(calls, [])

    def test_fresh_signal_still_logs(self):
        import asyncio

        calls: list = []
        sig = {"as_of_date": "2026-08-04", "stale": False,
               "buys": [{"ticker": "NVDA", "adj_prob": 0.8, "horizon": "1w"}]}
        asyncio.run(mlsignals._ledger(self._ctx(calls), sig))
        self.assertEqual(len(calls), 1)


class RefreshGuardTest(unittest.TestCase):
    def test_refresh_needs_repo(self):
        ok, msg = mlsignals.refresh_signals({"repo": "", "python": "/x/py"})
        self.assertFalse(ok)
        self.assertIn("repo", msg)

    def test_refresh_needs_python(self):
        with tempfile.TemporaryDirectory() as d:
            ok, msg = mlsignals.refresh_signals({"repo": d, "python": ""})
            self.assertFalse(ok)
            self.assertIn("python", msg)


if __name__ == "__main__":
    unittest.main()
