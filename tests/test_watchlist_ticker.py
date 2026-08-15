"""watchlist ticker items: command parsing, symbol-universe validation,
and the price/filings radar check — offline, injected fetchers.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_watchlist_ticker -v
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from ymir import families
from ymir.events import Message
from ymir.plugins import watchlist as wl

SYMDIR = """Symbol|Security Name|Market Category|Test Issue|Financial Status|Round Lot Size|ETF|NextShares
AAPL|Apple Inc. - Common Stock|Q|N|N|100|N|N
NVDA|NVIDIA Corporation - Common Stock|Q|N|N|100|N|N
ZAZZT|Test Pilot - Common|Q|Y|N|100|N|N
File Creation Time: 0804202622:01|||||||
"""

OTHER = """ACT Symbol|Security Name|Exchange|CQS Symbol|ETF|Round Lot Size|Test Issue|NASDAQ Symbol
BRK.B|Berkshire Hathaway Class B|N|BRK B|N|100|N|BRK=B
SPY|SPDR S&P 500 ETF Trust|P|SPY|Y|100|N|SPY
ZTEST|NYSE Test|N|ZTEST|N|100|Y|ZTEST
File Creation Time: 0804202622:01|||||||
"""


class ParseTickerCommandTest(unittest.TestCase):
    def test_watch_ticker(self):
        c = wl.parse_command("watch ticker NVDA")
        self.assertEqual(c, {"action": "add", "type": "ticker", "query": "NVDA", "url": None})

    def test_watch_stock_lowercase_dot_class(self):
        c = wl.parse_command("watch stock brk.b")
        self.assertEqual(c["type"], "ticker")
        self.assertEqual(c["query"], "BRK.B")

    def test_plain_watch_still_a_movie(self):
        self.assertEqual(wl.parse_command("watch Dune")["type"], "movie")


class SymbolUniverseTest(unittest.TestCase):
    def test_parse_skips_test_issues_and_trailer(self):
        syms = wl.parse_symbol_dir(SYMDIR, symbol_col="Symbol")
        self.assertEqual(syms, {"AAPL", "NVDA"})
        other = wl.parse_symbol_dir(OTHER, symbol_col="ACT Symbol")
        self.assertEqual(other, {"BRK.B", "SPY"})

    def test_valid_symbol_dot_dash_equivalence(self):
        universe = {"AAPL", "NVDA", "BRK.B", "SPY"}
        self.assertTrue(wl.symbol_in_universe("NVDA", universe))
        self.assertTrue(wl.symbol_in_universe("BRK.B", universe))
        self.assertTrue(wl.symbol_in_universe("BRK-B", universe))  # Yahoo form
        self.assertFalse(wl.symbol_in_universe("ZZZZZ", universe))


class CountInStateTest(unittest.TestCase):
    def test_counts_dict_shape(self):
        self.assertEqual(wl.count_in_state({"ticker_counts": {"NVDA": 3}}, "NVDA"), 3)

    def test_rows_shape(self):
        st = {"filings": [{"ticker": "NVDA"}, {"ticker": "AMD"}, {"ticker": "NVDA"}]}
        self.assertEqual(wl.count_in_state(st, "NVDA"), 2)

    def test_missing_is_zero(self):
        self.assertEqual(wl.count_in_state({}, "NVDA"), 0)
        self.assertEqual(wl.count_in_state(None, "NVDA"), 0)


# The shape congress.py's _tick actually persists to DATA/congress_state.json
# (docs keyed by DocID, per-doc rows carrying the parsed tickers).
CONGRESS_STATE_REAL = {
    "docs": {
        "20026001": {
            "doc_id": "20026001",
            "filing_type": "P",
            "name": "A Member",
            "filing_date": "2026-08-01",
            "parsed": True,
            "reason": None,
            "rows": [
                {"ticker": "NVDA", "asset": "NVIDIA Corp (NVDA)", "action": "P"},
                {"ticker": "AMD", "asset": "Advanced Micro (AMD)", "action": "S"},
            ],
            "seen": 1754000000,
        },
        "20026002": {
            "doc_id": "20026002",
            "filing_type": "P",
            "name": "B Member",
            "filing_date": "2026-08-02",
            "parsed": True,
            "reason": None,
            "rows": [
                {"ticker": "NVDA", "asset": "NVIDIA Corp (NVDA)", "action": "P"},
            ],
            "seen": 1754100000,
        },
    },
    "alerted": ["20026001:NVDA"],
    "last_run": 1754300000,
    "baselined_at": 1753000000,
}

# The shape insiders.py's apply_new_rows/_tick persists to
# DATA/insiders_state.json (top-level keys ARE the tickers).
INSIDERS_STATE_REAL = {
    "NVDA": {
        "baselined": True,
        "rows": [
            {"date": "2026-08-01", "code": "P", "shares": 1000.0,
             "px": 100.0, "owner": "CEO", "acc": "0001-acc"},
            {"date": "2026-08-02", "code": "S", "shares": 50.0,
             "px": 101.0, "owner": "CFO", "acc": "0002-acc"},
        ],
        "seen": ["0001-acc", "0002-acc"],
        "updated": "2026-08-02",
    },
}


class CountInStateRealProducerShapesTest(unittest.TestCase):
    """count_in_state must read the schemas the sibling plugins ACTUALLY
    write — otherwise _live_counts is (0, 0) forever and the filing-delta
    alert promised by 'watch ticker' is dead code."""

    def test_congress_real_shape_counts_rows_across_docs(self):
        self.assertEqual(wl.count_in_state(CONGRESS_STATE_REAL, "NVDA"), 2)
        self.assertEqual(wl.count_in_state(CONGRESS_STATE_REAL, "AMD"), 1)
        self.assertEqual(wl.count_in_state(CONGRESS_STATE_REAL, "TSLA"), 0)

    def test_insiders_real_shape_counts_rows_under_ticker_key(self):
        self.assertEqual(wl.count_in_state(INSIDERS_STATE_REAL, "NVDA"), 2)
        self.assertEqual(wl.count_in_state(INSIDERS_STATE_REAL, "nvda"), 2)
        self.assertEqual(wl.count_in_state(INSIDERS_STATE_REAL, "AMD"), 0)

    def test_schema_drift_is_zero_never_raises(self):
        self.assertEqual(wl.count_in_state({"docs": "garbage"}, "NVDA"), 0)
        self.assertEqual(wl.count_in_state({"docs": {"1": {"rows": 5}}}, "NVDA"), 0)
        self.assertEqual(wl.count_in_state({"NVDA": {"rows": "nope"}}, "NVDA"), 0)
        self.assertEqual(wl.count_in_state({"NVDA": ["not-a-dict"]}, "NVDA"), 0)


class TickerAddRoundtripTest(unittest.TestCase):
    """The antagonist's roundtrip: parse -> _do_add -> stored type -> radar
    dispatch. Guards the seam the original suite skipped, where 'watch ticker'
    was persisted as a MOVIE item and the whole ticker lane died."""

    def test_add_persists_ticker_type_and_radar_checks_it(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "watchlist.json"
            with mock.patch.object(wl, "WATCHLIST_PATH", path), \
                 mock.patch.object(wl, "DATA", Path(td)), \
                 mock.patch.object(wl, "_ticker_universe", lambda: {"NVDA"}):
                cmd = wl.parse_command("watch ticker NVDA")
                self.assertEqual(cmd["action"], "add")

                reply = wl._do_add(cmd["type"], cmd["query"], cmd["url"])
                # the ticker confirmation branch, not the movie one
                self.assertIn("ticker NVDA", reply.text)
                self.assertNotIn("public-domain", reply.text)

                items = json.loads(path.read_text())
                self.assertEqual(len(items), 1)
                self.assertEqual(items[0]["type"], "ticker")

                # radar must route the stored item to the TICKER check: with
                # the price fn stubbed, the real _check_ticker baselines it.
                with mock.patch(
                    "ymir.plugins._pricecache.refresh",
                    lambda sym, **kw: [("2026-08-04", 100.0)],
                ), mock.patch.object(
                    wl, "_movie_search",
                    lambda *a, **kw: self.fail("ticker item dispatched to movie radar"),
                ):
                    msgs = wl._radar_pass("US")
                self.assertEqual(msgs, [])  # first sighting baselines silently

                stored = json.loads(path.read_text())[0]
                self.assertEqual(stored["last_state"]["baseline_close"], 100.0)


class ConfiguredMovePctTest(unittest.TestCase):
    """The add confirmation must quote the CONFIGURED ticker_move_pct, not a
    hardcoded default — handle() threads it from ctx.extras into _do_add."""

    def _ctx(self, extras):
        class FakeTasks:
            async def run_sync(self, fn, *a, **kw):
                return fn(*a, **kw)

        return SimpleNamespace(tasks=FakeTasks(), extras=extras)

    def test_do_add_quotes_configured_pct(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "watchlist.json"
            with mock.patch.object(wl, "WATCHLIST_PATH", path), \
                 mock.patch.object(wl, "_ticker_universe", lambda: {"NVDA"}):
                reply = wl._do_add("ticker", "NVDA", None, 12.0)
                self.assertIn("12%", reply.text)
                self.assertNotIn("5%", reply.text)

    def test_handle_threads_extras_into_add_reply(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "watchlist.json"
            with mock.patch.object(wl, "WATCHLIST_PATH", path), \
                 mock.patch.object(wl, "_ticker_universe", lambda: {"NVDA"}):
                plugin = wl.WatchlistPlugin()
                msg = Message(chat_id="c", text="watch ticker NVDA", source="web")
                reply = asyncio.run(
                    plugin.handle(msg, {}, self._ctx({"ticker_move_pct": 12}))
                )
                self.assertIn("12%", reply.text)


class RouterLaneTest(unittest.TestCase):
    """A stock-watch message reads as 'finances' to the two-step router, so
    the ticker-add lane must surface there — under a stock-flavored intent —
    while 'watchlist' stays the media (movie/artist) line."""

    def test_watchticker_intent_exists(self):
        self.assertIn("watchticker", wl.WatchlistPlugin.intents)

    def test_watchticker_in_finances_family(self):
        self.assertEqual(families.family_of("watchticker"), "finances")
        self.assertEqual(families.family_of("watchlist"), "media")

    def test_catalog_lines_are_flavored_per_lane(self):
        entries = {e["intent"]: e["description"]
                   for e in wl.WatchlistPlugin().catalog_entries()}
        self.assertIn("watchticker", entries)
        self.assertIn("ticker", entries["watchticker"].lower())
        # the media line no longer advertises the stock lane
        self.assertNotIn("stock", entries["watchlist"].lower())
        self.assertNotEqual(entries["watchlist"], entries["watchticker"])


class CheckTickerTest(unittest.TestCase):
    def _item(self, state=None):
        return {"type": "ticker", "query": "NVDA", "last_state": state}

    def test_first_sighting_baselines_silently(self):
        it = self._item()
        msg = wl._check_ticker(it, price_fn=lambda s: 100.0, counts_fn=lambda s: (0, 0))
        self.assertIsNone(msg)
        self.assertEqual(it["last_state"]["baseline_close"], 100.0)

    def test_small_move_stays_quiet(self):
        it = self._item({"baseline_close": 100.0, "congress_n": 0, "insider_n": 0})
        msg = wl._check_ticker(it, price_fn=lambda s: 103.0, counts_fn=lambda s: (0, 0))
        self.assertIsNone(msg)
        # baseline holds until a real trigger — drift must not creep the anchor
        self.assertEqual(it["last_state"]["baseline_close"], 100.0)

    def test_big_move_alerts_and_rebaselines(self):
        it = self._item({"baseline_close": 100.0, "congress_n": 0, "insider_n": 0})
        msg = wl._check_ticker(it, price_fn=lambda s: 106.0, counts_fn=lambda s: (0, 0))
        self.assertIn("NVDA", msg)
        self.assertIn("+6.0%", msg)
        self.assertEqual(it["last_state"]["baseline_close"], 106.0)

    def test_drop_alerts_too(self):
        it = self._item({"baseline_close": 100.0, "congress_n": 0, "insider_n": 0})
        msg = wl._check_ticker(it, price_fn=lambda s: 94.0, counts_fn=lambda s: (0, 0))
        self.assertIn("-6.0%", msg)

    def test_new_filing_alerts_without_price_move(self):
        it = self._item({"baseline_close": 100.0, "congress_n": 1, "insider_n": 0})
        msg = wl._check_ticker(it, price_fn=lambda s: 100.5, counts_fn=lambda s: (2, 1))
        self.assertIn("filing", msg.lower())
        self.assertEqual(it["last_state"]["congress_n"], 2)
        self.assertEqual(it["last_state"]["insider_n"], 1)

    def test_unreachable_price_skips_round(self):
        it = self._item({"baseline_close": 100.0, "congress_n": 0, "insider_n": 0})
        before = dict(it["last_state"])
        msg = wl._check_ticker(it, price_fn=lambda s: None, counts_fn=lambda s: (5, 5))
        self.assertIsNone(msg)
        self.assertEqual(it["last_state"], before)  # no state churn on outage


if __name__ == "__main__":
    unittest.main()
