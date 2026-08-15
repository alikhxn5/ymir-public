"""wsbbuzz: symbol-universe parsing, two-pass ticker extraction with
stoplists, distinct-post counting, top-5 ranking with day-over-day deltas,
watch-set discovery/overlap, and the state transition (silent first-run
baseline, same-day rerun debounce) — all offline, no network.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_wsbbuzz -v
"""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import date
from pathlib import Path

from ymir.plugins import wsbbuzz as wb

# Synthetic Nasdaq-style symbol directory: one test-issue row, one trailer
# row, one non-alpha symbol — only clean live rows should survive.
_NASDAQ_TXT = "\n".join(
    [
        "Symbol|Security Name|Market Category|Test Issue|Financial Status|Round Lot Size|ETF|NextShares",
        "AAPL|Apple Inc. - Common Stock|Q|N|N|100|N|N",
        "ZAZZT|Tick Pilot Test|G|Y|N|100|N|N",
        "GME|GameStop Corp - Class A|Q|N|N|100|N|N",
        "File Creation Time: 0804202609:31|||||||",
    ]
)

# otherlisted.txt puts Test Issue in a different column; the parser must find
# it by header name, not position.
_OTHER_TXT = "\n".join(
    [
        "ACT Symbol|Security Name|Exchange|CQS Symbol|ETF|Round Lot Size|Test Issue|NASDAQ Symbol",
        "TSLA|Tesla Inc Common Stock|N|TSLA|N|100|N|TSLA",
        "ATEST|Tick Pilot Test Control|A|ATEST|N|100|Y|ATEST",
        "BRK$A|Berkshire Pfd|N|BRK$A|N|100|N|BRK-A",
        "File Creation Time: 0804202609:31|||||||",
    ]
)

# A universe where stoplist collisions are real symbols, so the tests prove
# the stoplists (not the universe) do the filtering.
_UNI = {"AAPL", "GME", "TSLA", "NVDA", "CASH", "OPEN", "AI", "DD", "PLTR", "F"}


class ParseUniverseTest(unittest.TestCase):
    def test_nasdaqlisted_shape(self):
        syms = wb.parse_universe(_NASDAQ_TXT)
        self.assertEqual(syms, {"AAPL", "GME"})  # test issue + trailer dropped

    def test_otherlisted_shape(self):
        syms = wb.parse_universe(_OTHER_TXT)
        # ATEST is a test issue; BRK$A is not a plain 1-5 letter symbol
        self.assertEqual(syms, {"TSLA"})

    def test_garbage_is_empty(self):
        self.assertEqual(wb.parse_universe(""), set())
        self.assertEqual(wb.parse_universe("no pipes here\njust noise"), set())


class ExtractTest(unittest.TestCase):
    def test_cashtag_pass(self):
        self.assertEqual(wb.extract_tickers("YOLO into $TSLA calls", _UNI), {"TSLA"})

    def test_cashtag_lowercase_normalized(self):
        self.assertEqual(wb.extract_tickers("buying $tsla today", _UNI), {"TSLA"})

    def test_cashtag_must_be_in_universe(self):
        self.assertEqual(wb.extract_tickers("$ZZZZZ to the moon", _UNI), set())

    def test_jargon_stops_both_passes(self):
        # AI and DD are real symbols in _UNI, but WSB usage swamps them.
        self.assertEqual(wb.extract_tickers("$AI is the future, great DD", _UNI), set())

    def test_common_word_stops_bare_caps_only(self):
        # CASH/OPEN are symbols in _UNI: a cashtag is an explicit ticker
        # reference and passes; the same word bare is noise and is stopped.
        self.assertEqual(wb.extract_tickers("$CASH looks good", _UNI), {"CASH"})
        self.assertEqual(wb.extract_tickers("CASH OPEN and HOLD", _UNI), set())

    def test_bare_caps_pass(self):
        self.assertEqual(
            wb.extract_tickers("NVDA and PLTR earnings this week", _UNI),
            {"NVDA", "PLTR"},
        )

    def test_bare_caps_needs_all_caps_and_universe(self):
        self.assertEqual(wb.extract_tickers("nvda pltr Tsla", _UNI), set())
        self.assertEqual(wb.extract_tickers("QQZZ WXYZ", _UNI), set())

    def test_bare_caps_length_two_to_five(self):
        # F is in the universe but single letters are cashtag-only.
        self.assertEqual(wb.extract_tickers("press F to pay respects", _UNI), set())
        self.assertEqual(wb.extract_tickers("$F is cheap", _UNI), {"F"})

    def test_cashtag_span_stripped_before_pass_two(self):
        # $ZZZZZ fails validation, but its span must not leak into pass 2
        # where a substring could be re-read as a bare-caps word.
        self.assertEqual(wb.extract_tickers("$GMEGME", _UNI), set())


class CountTest(unittest.TestCase):
    def test_distinct_post_counting(self):
        posts = [
            {"title": "$GME $GME GME", "selftext": "GME again"},
            {"title": "boring day", "selftext": "watching $GME and $TSLA"},
            {"title": "no tickers here", "selftext": ""},
        ]
        self.assertEqual(wb.count_mentions(posts, _UNI), {"GME": 2, "TSLA": 1})

    def test_title_and_selftext_both_scanned(self):
        posts = [{"title": "$NVDA", "selftext": "$PLTR"}]
        self.assertEqual(wb.count_mentions(posts, _UNI), {"NVDA": 1, "PLTR": 1})

    def test_malformed_posts_skipped(self):
        posts = [None, "junk", {"title": None, "selftext": None}, {"title": "$GME"}]
        self.assertEqual(wb.count_mentions(posts, _UNI), {"GME": 1})


class RankTest(unittest.TestCase):
    def test_top_n_with_deltas(self):
        counts = {"GME": 10, "TSLA": 8, "NVDA": 8, "AAPL": 2, "PLTR": 1, "CASH": 1}
        prev = {"GME": 4, "TSLA": 9, "AAPL": 2}
        top = wb.rank_top(counts, prev, n=5)
        self.assertEqual(len(top), 5)
        self.assertEqual(top[0], ("GME", 10, 6))
        # count ties break alphabetically
        self.assertEqual([t[0] for t in top[1:3]], ["NVDA", "TSLA"])
        self.assertEqual(dict((s, d) for s, _c, d in top)["TSLA"], -1)
        # NVDA absent yesterday: delta None means "new"
        self.assertIsNone(dict((s, d) for s, _c, d in top)["NVDA"])

    def test_empty_counts(self):
        self.assertEqual(wb.rank_top({}, {"GME": 3}), [])


class WatchTest(unittest.TestCase):
    def test_overlap_sorted(self):
        self.assertEqual(
            wb.overlap({"GME": 3, "TSLA": 1, "AAPL": 2}, {"TSLA", "GME", "NVDA"}),
            ["GME", "TSLA"],
        )

    def test_watch_set_from_extras_and_watchlist(self):
        wcfg = {"tickers": ["tsla", "GME", "", 42, "NOTREAL"]}
        items = [
            {"query": "PLTR"},  # uppercase ticker-shaped and in universe -> in
            {"query": "Up"},  # movie title, not all-caps -> out
            {"query": "NVDA extra words"},  # not a bare symbol -> out
            {"query": "ZZZZZ"},  # not in universe -> out
            "junk",  # malformed -> out
        ]
        self.assertEqual(
            wb.watch_set(wcfg, items, _UNI), {"TSLA", "GME", "PLTR"}
        )


class DigestTest(unittest.TestCase):
    def test_format_digest(self):
        top = [("GME", 10, 6), ("TSLA", 8, -1), ("NVDA", 3, None)]
        text = wb.format_digest("2026-08-03", top, ["TSLA"])
        self.assertIn("2026-08-03", text)
        self.assertIn("1. $GME — 10 posts (+6)", text)
        self.assertIn("2. $TSLA — 8 posts (-1)", text)
        self.assertIn("3. $NVDA — 3 posts (new)", text)
        self.assertIn("watchlist: $TSLA", text)

    def test_no_posts_no_digest(self):
        self.assertIsNone(wb.format_digest("2026-08-03", [], []))

    def test_singular_post(self):
        text = wb.format_digest("2026-08-03", [("GME", 1, None)], [])
        self.assertIn("1 post (new)", text)


class AdvanceTest(unittest.TestCase):
    def test_first_run_baselines_silently(self):
        state, text = wb.advance({}, "2026-08-03", {"GME": 5}, set(), now=100.0)
        self.assertIsNone(text)  # no alert flood on install
        self.assertEqual(state["day"], "2026-08-03")
        self.assertEqual(state["counts"], {"GME": 5})
        self.assertIn("$GME", state["digest"])  # handle() can still answer

    def test_second_day_notifies_with_delta(self):
        prev = {"day": "2026-08-02", "counts": {"GME": 5}, "digest": "x", "ts": 1.0}
        state, text = wb.advance(prev, "2026-08-03", {"GME": 9}, set(), now=200.0)
        self.assertIsNotNone(text)
        self.assertIn("$GME — 9 posts (+4)", text)
        self.assertEqual(state["counts"], {"GME": 9})

    def test_same_day_rerun_is_noop(self):
        prev = {"day": "2026-08-03", "counts": {"GME": 9}, "digest": "d", "ts": 1.0}
        state, text = wb.advance(prev, "2026-08-03", {"GME": 99}, set(), now=300.0)
        self.assertIsNone(text)
        self.assertEqual(state, prev)  # state untouched: restart debounce

    def test_watch_overlap_flagged(self):
        prev = {"day": "2026-08-02", "counts": {}, "digest": "", "ts": 1.0}
        _state, text = wb.advance(
            prev, "2026-08-03", {"TSLA": 3}, {"TSLA"}, now=400.0
        )
        self.assertIn("watchlist: $TSLA", text)

    def test_empty_day_advances_state_without_text(self):
        prev = {"day": "2026-08-02", "counts": {"GME": 1}, "digest": "x", "ts": 1.0}
        state, text = wb.advance(prev, "2026-08-03", {}, set(), now=500.0)
        self.assertIsNone(text)
        self.assertEqual(state["day"], "2026-08-03")


class GapDeltaTest(unittest.TestCase):
    def test_delta_after_gap_names_the_baseline_day(self):
        # outage skipped two days: the delta is vs the last STORED day, and
        # must say so instead of dressing a 3-day drift as a one-day spike
        prev = {"day": "2026-07-28", "counts": {"TSLA": 12}, "digest": "x", "ts": 1.0}
        _state, text = wb.advance(prev, "2026-07-31", {"TSLA": 41}, set(), now=2.0)
        self.assertIn("$TSLA — 41 posts (+29 vs 2026-07-28)", text)

    def test_consecutive_days_stay_plain(self):
        prev = {"day": "2026-08-02", "counts": {"TSLA": 12}, "digest": "x", "ts": 1.0}
        _state, text = wb.advance(prev, "2026-08-03", {"TSLA": 20}, set(), now=2.0)
        self.assertIn("$TSLA — 20 posts (+8)", text)
        self.assertNotIn("vs 2026-08-02", text)

    def test_new_symbol_after_gap_still_reads_new(self):
        prev = {"day": "2026-07-28", "counts": {"GME": 3}, "digest": "x", "ts": 1.0}
        _state, text = wb.advance(prev, "2026-07-31", {"TSLA": 5}, set(), now=2.0)
        self.assertIn("$TSLA — 5 posts (new)", text)


class UniverseCacheTest(unittest.TestCase):
    def test_wsb_has_its_own_universe_cache(self):
        # watchlist needs dotted class shares (BRK.B) in ITS cache and
        # wsb's parse_universe strips them — sharing one file corrupts
        # whichever plugin reads second, so the caches must be separate.
        from ymir.plugins import watchlist as wl

        self.assertEqual(wb.UNIVERSE_PATH.name, "wsb_universe.txt")
        self.assertNotEqual(wb.UNIVERSE_PATH, wl.UNIVERSE_PATH)


class FetchBudgetTest(unittest.TestCase):
    def test_page_budget_covers_frenzy_days(self):
        # 1000 truncated a 2,400-post frenzy day to its earliest UTC hours
        # (missing the whole US session) and cached that cut permanently.
        self.assertGreaterEqual(wb.MAX_POSTS, 4000)

    @staticmethod
    def _pager(all_posts: list[dict], page_limit: int):
        calls = {"n": 0}

        def fake(url: str) -> bytes:
            i = calls["n"] * page_limit
            calls["n"] += 1
            return json.dumps({"data": all_posts[i:i + page_limit]}).encode()

        return fake

    def _fetch(self, n_posts: int, cache_dir: Path) -> list[dict]:
        posts = [
            {"id": f"p{i}", "created_utc": 1000 + i, "title": "", "selftext": ""}
            for i in range(n_posts)
        ]
        saved = (wb._http_get, wb.PAGE_LIMIT, wb.MAX_POSTS, wb.PAGE_SLEEP_S)
        wb._http_get = self._pager(posts, 5)
        wb.PAGE_LIMIT = 5
        wb.MAX_POSTS = 10
        wb.PAGE_SLEEP_S = 0.0
        try:
            return wb.fetch_day_posts("2026-08-03", cache_dir=cache_dir)
        finally:
            wb._http_get, wb.PAGE_LIMIT, wb.MAX_POSTS, wb.PAGE_SLEEP_S = saved

    def test_capped_day_is_not_cached(self):
        # when even the raised budget is hit, the pull is INCOMPLETE — a
        # cached file would freeze the truncation forever, so skip the write
        with tempfile.TemporaryDirectory() as d:
            got = self._fetch(20, Path(d))
            self.assertEqual(len(got), 10)  # budget honoured
            self.assertFalse((Path(d) / "2026-08-03.json").exists())

    def test_complete_day_is_cached(self):
        with tempfile.TemporaryDirectory() as d:
            got = self._fetch(7, Path(d))
            self.assertEqual(len(got), 7)
            self.assertTrue((Path(d) / "2026-08-03.json").exists())


class PruneCacheTest(unittest.TestCase):
    def test_old_day_caches_deleted(self):
        with tempfile.TemporaryDirectory() as d:
            dd = Path(d)
            (dd / "2026-05-01.json").write_text("[]")
            (dd / "2026-08-01.json").write_text("[]")
            (dd / "notaday.json").write_text("[]")
            n = wb.prune_day_caches(dd, today=date(2026, 8, 4))
            self.assertEqual(n, 1)
            self.assertFalse((dd / "2026-05-01.json").exists())
            self.assertTrue((dd / "2026-08-01.json").exists())
            self.assertTrue((dd / "notaday.json").exists())  # not a day file

    def test_missing_dir_is_fine(self):
        n = wb.prune_day_caches(
            Path("/nonexistent/wsb-prune-test"), today=date(2026, 8, 4)
        )
        self.assertEqual(n, 0)


if __name__ == "__main__":
    unittest.main()
