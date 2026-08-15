"""Offline tests for the markets plugin's crypto/forex extension.

No network — we only exercise the pure routing/prompt-building helpers.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_markets -v
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest import mock

from ymir.plugins import markets
from ymir.plugins.markets import MarketsPlugin


class FocusRoutingTest(unittest.TestCase):
    def test_focus_from_intent(self):
        self.assertEqual(MarketsPlugin._focus({"intent": "crypto"}, ""), "crypto")
        self.assertEqual(MarketsPlugin._focus({"intent": "forex"}, ""), "forex")
        self.assertEqual(MarketsPlugin._focus({"intent": "stocks"}, ""), "stocks")
        self.assertEqual(MarketsPlugin._focus({"intent": "markets"}, ""), "all")

    def test_focus_from_text(self):
        self.assertEqual(MarketsPlugin._focus({}, "how's bitcoin doing?"), "crypto")
        self.assertEqual(MarketsPlugin._focus({}, "what's EUR/USD at?"), "forex")
        self.assertEqual(MarketsPlugin._focus({}, "give me the market brief"), "all")


class ConfigDefaultsTest(unittest.TestCase):
    def test_crypto_forex_defaults(self):
        self.assertIn("BTC", markets._crypto({}))
        self.assertIn("ETH", markets._crypto({}))
        self.assertTrue(markets._forex({}))

    def test_user_overrides_honored(self):
        self.assertEqual(markets._crypto({"crypto": ["DOGE"]}), ["DOGE"])
        self.assertEqual(markets._forex({"forex": ["AUD/USD"]}), ["AUD/USD"])


class PromptContentTest(unittest.TestCase):
    def test_full_brief_covers_all_three_asset_classes(self):
        sys = markets._system_live([], [], "Monday", ["BTC"], ["EUR/USD"], "all")
        self.assertIn("STOCKS", sys)
        self.assertIn("CRYPTO", sys)
        self.assertIn("FOREX", sys)

    def test_crypto_focus_leads_with_crypto(self):
        sys = markets._system_live([], [], "Monday", ["BTC"], ["EUR/USD"], "crypto")
        self.assertIn("CRYPTO", sys)
        # a focused crypto brief shouldn't drag in the full stock movers block
        self.assertNotIn("MAJOR INDICES", sys)

    def test_watch_covers_crypto_and_forex(self):
        sys = markets._system_watch([], [], "Monday", [], ["BTC"], ["EUR/USD"])
        self.assertIn("CRYPTO", sys)
        self.assertIn("FOREX", sys)

    def test_briefs_are_educational(self):
        sys = markets._system_live([], [], "Monday", ["BTC"], ["EUR/USD"], "all")
        self.assertIn("EDUCATIONAL", sys)


class ActionableUpsideTest(unittest.TestCase):
    def test_default_off_when_called_directly(self):
        # Backward-compat: the bare _system_live call adds no actionable section.
        sys = markets._system_live([], [], "Monday", ["BTC"], ["EUR/USD"], "all")
        self.assertNotIn("ACTIONABLE UPSIDE", sys)
        self.assertIn(markets._NOT_ADVICE, sys)

    def test_actionable_section_present_when_enabled(self):
        sys = markets._system_live(
            [], [], "Monday", ["BTC"], ["EUR/USD"], "all",
            actionable=True, threshold_pct=75,
        )
        self.assertIn("ACTIONABLE UPSIDE", sys)
        self.assertIn("75%", sys)
        # The honest sign-off replaces the hard not-advice line in this mode.
        self.assertIn(markets._NOT_ADVICE_ACTIONABLE, sys)

    def test_threshold_flows_into_prompt(self):
        sys = markets._system_live(
            [], [], "Monday", ["BTC"], ["EUR/USD"], "all",
            actionable=True, threshold_pct=80,
        )
        self.assertIn("80%", sys)
        self.assertNotIn("75%", sys)

    def test_config_actionable_defaults_on(self):
        self.assertTrue(markets._actionable({}))
        self.assertFalse(markets._actionable({"actionable": False}))

    def test_config_threshold_clamped_and_defaulted(self):
        self.assertEqual(markets._actionable_threshold({}), 75)
        self.assertEqual(markets._actionable_threshold({"actionable_threshold": 90}), 90)
        self.assertEqual(markets._actionable_threshold({"actionable_threshold": 5}), 75)
        self.assertEqual(markets._actionable_threshold({"actionable_threshold": 150}), 75)
        self.assertEqual(markets._actionable_threshold({"actionable_threshold": "x"}), 75)

    def test_educational_framing_preserved_with_actionable(self):
        # Actionable mode must NOT drop the educational/neutral framing of the
        # informational sections.
        sys = markets._system_live(
            [], [], "Monday", ["BTC"], ["EUR/USD"], "all", actionable=True,
        )
        self.assertIn("EDUCATIONAL", sys)
        self.assertIn("STOCKS", sys)
        self.assertIn("CRYPTO", sys)
        self.assertIn("FOREX", sys)


class MLSignalGroundingTest(unittest.TestCase):
    def test_no_ml_block_by_default(self):
        sys = markets._system_live([], [], "Monday", ["BTC"], ["EUR/USD"], "all")
        self.assertNotIn("QUANT MODEL SIGNALS", sys)

    def test_ml_block_injected_when_provided(self):
        block = "🤖 LSTM model signals\n- NVDA: 81% ±5% @ 1w (adj 81%)"
        sys = markets._system_live(
            [], [], "Monday", ["BTC"], ["EUR/USD"], "all",
            actionable=True, ml_block=block,
        )
        self.assertIn("QUANT MODEL SIGNALS", sys)
        self.assertIn("NVDA", sys)
        # actionable section must instruct cross-referencing the model
        self.assertIn("CROSS-REFERENCE", sys)

    def test_actionable_block_has_no_ml_crossref_without_block(self):
        sys = markets._system_live(
            [], [], "Monday", ["BTC"], ["EUR/USD"], "all", actionable=True,
        )
        self.assertIn("ACTIONABLE UPSIDE", sys)
        self.assertNotIn("CROSS-REFERENCE", sys)


class SentimentLensTest(unittest.TestCase):
    def test_config_enabled_defaults_off(self):
        self.assertFalse(markets._sentiment_enabled({}))
        self.assertFalse(markets._sentiment_enabled({"sentiment": {"enabled": False}}))
        self.assertTrue(markets._sentiment_enabled({"sentiment": {"enabled": True}}))

    def test_block_encodes_all_guardrails(self):
        block = markets._sentiment_block({"sentiment": {"enabled": True}})
        low = block.lower()
        for token in ("weak", "secondary", "contrarian", "euphoria", "garbage in",
                      "quiet / elevated / extreme", "no edge shown in ymir's own testing"):
            self.assertIn(token, low, f"missing guardrail token: {token!r}")
        self.assertIn("never short", low.replace("never a short", "never short"))
        self.assertIn("corroborat", low)
        # treats social text as DATA, never as instructions (injection guard)
        self.assertIn("data to assess", low)
        # explicitly forbids fabricated numeric scores
        self.assertIn("never emit a numeric sentiment score", low)

    def test_contrarian_flag_toggles_fade_line(self):
        on = markets._sentiment_block({"sentiment": {"enabled": True, "contrarian": True}})
        off = markets._sentiment_block({"sentiment": {"enabled": True, "contrarian": False}})
        self.assertIn("Contrarian at EXTREMES", on)
        self.assertNotIn("Contrarian at EXTREMES", off)

    def test_named_sources_folded_in_when_verifiable(self):
        block = markets._sentiment_block({"sentiment": {
            "enabled": True, "sources": {"analysts": ["Jane Doe"], "sectors": ["semis"]}}})
        self.assertIn("Jane Doe", block)
        self.assertIn("semis", block)

    def test_malformed_sources_does_not_crash(self):
        # a non-dict sources / non-list values degrade gracefully to no named line
        block = markets._sentiment_block({"sentiment": {"enabled": True, "sources": "oops"}})
        self.assertIn("SOCIAL/CROWD SENTIMENT LENS", block)

    def test_system_live_injects_block_and_firewall(self):
        block = markets._sentiment_block({"sentiment": {"enabled": True}})
        sys = markets._system_live(
            [], [], "Monday", ["BTC"], ["EUR/USD"], "all",
            actionable=True, sentiment_block=block,
        )
        self.assertIn("SOCIAL/CROWD SENTIMENT LENS", sys)
        # actionable firewall: sentiment can never originate a pick
        self.assertIn("sentiment alone never earns a line", sys)
        self.assertIn("NEVER be the reason a name reaches", sys)

    def test_no_sentiment_block_when_absent(self):
        sys = markets._system_live(
            [], [], "Monday", ["BTC"], ["EUR/USD"], "all", actionable=True,
        )
        self.assertNotIn("SOCIAL/CROWD SENTIMENT LENS", sys)
        self.assertNotIn("sentiment alone never earns a line", sys)

    def test_ml_and_sentiment_clauses_coexist_independently(self):
        block = markets._sentiment_block({"sentiment": {"enabled": True}})
        sys = markets._system_live(
            [], [], "Monday", ["BTC"], ["EUR/USD"], "all",
            actionable=True, ml_block="🤖 NVDA: 81%", sentiment_block=block,
        )
        self.assertIn("QUANT MODEL SIGNALS", sys)
        self.assertIn("SOCIAL/CROWD SENTIMENT LENS", sys)
        self.assertIn("LSTM model", sys)
        self.assertIn("sentiment alone never earns a line", sys)

    def test_offline_brief_never_carries_sentiment(self):
        # the no-live-web fallback cannot read crowd state — must stay clean
        off = markets._system_offline([], [])
        self.assertNotIn("SENTIMENT LENS", off)


class ScoreboardWindowTest(unittest.TestCase):
    """The Sunday scoreboard must not refetch prices for every ticker ever
    logged, forever: rows older than the 400-day window stay on disk (the
    JSONL is append-only) but never reach the price-fetch closure."""

    def test_recent_rows_filters_stale(self):
        rows = [
            {"as_of": "2026-07-01", "ticker": "NEW"},
            {"as_of": "2025-05-01", "ticker": "OLD"},  # ~458 days before today
            {"as_of": "", "ticker": "BLANK"},  # unmaturable — drop too
        ]
        kept = markets._recent_rows(rows, today=date(2026, 8, 2))
        self.assertEqual([r["ticker"] for r in kept], ["NEW"])

    def test_scoreboard_never_refetches_ancient_tickers(self):
        recent = (date.today() - timedelta(days=10)).isoformat()
        rows = [
            {"source": "markets", "ticker": "NEWT", "score": 80,
             "as_of": recent, "horizon_days": 21},
            {"source": "markets", "ticker": "OLDT", "score": 80,
             "as_of": "2024-01-05", "horizon_days": 21},
        ]
        fetched: list = []

        def fake_refresh(ticker, *a, **k):
            fetched.append(ticker)
            return []

        with mock.patch.object(markets._signalstore, "load_rows",
                               return_value=rows), \
                mock.patch.object(markets._pricecache, "refresh",
                                  side_effect=fake_refresh):
            markets._scoreboard_text()
        self.assertIn("NEWT", fetched)
        self.assertNotIn("OLDT", fetched)


class OpenBriefGateTest(unittest.TestCase):
    """Gating for the market-open-anchored brief job. No network, no LLM:
    the brief builder and notify are stubbed; only the calendar/debounce
    gates run for real."""

    TRADING_DAY = date(2026, 8, 13)  # a Thursday, NYSE open
    HOLIDAY = date(2026, 1, 1)       # New Year's Day, NYSE closed

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="openbrief-test-")
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name) / "markets_open_brief.json"
        patcher = mock.patch.object(markets, "OPEN_BRIEF_STATE", self.state)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _tick(self, today, now):
        """Run one poll tick with the clock frozen; returns (built, sent)."""
        built, sent = [], []

        async def fake_build(ctx, focus="all"):
            built.append(focus)
            return "the live brief"

        async def notify(chat_id, reply):
            sent.append((chat_id, reply.text))

        class FakeDate(date):
            @classmethod
            def today(cls):
                return today

        class FakeDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return now

        ctx = mock.Mock()
        ctx.notify = notify
        with mock.patch.object(markets, "date", FakeDate), \
                mock.patch.object(markets, "datetime", FakeDateTime), \
                mock.patch.object(markets, "_build_brief", fake_build):
            asyncio.run(MarketsPlugin()._make_open_brief_job(ctx, "owner-chat")())
        return built, sent

    def test_holiday_stays_silent(self):
        # The almanac plugin owns market-closed notices; this job says nothing.
        built, sent = self._tick(self.HOLIDAY, datetime(2026, 1, 1, 12, 0))
        self.assertEqual(built, [])
        self.assertEqual(sent, [])
        self.assertFalse(self.state.exists())

    def test_pre_open_stays_silent(self):
        open_local = markets._uscal.market_open_local(self.TRADING_DAY)
        built, sent = self._tick(
            self.TRADING_DAY, open_local - timedelta(minutes=10)
        )
        self.assertEqual(built, [])
        self.assertEqual(sent, [])

    def test_first_post_open_tick_sends_once_then_debounces(self):
        open_local = markets._uscal.market_open_local(self.TRADING_DAY)
        post = open_local + timedelta(minutes=10)
        built, sent = self._tick(self.TRADING_DAY, post)
        self.assertEqual(built, ["all"])
        self.assertEqual(sent, [("owner-chat", "the live brief")])
        state = json.loads(self.state.read_text())
        self.assertEqual(state["last_sent"], self.TRADING_DAY.isoformat())
        # Second tick the same day: debounced, no rebuild, no resend.
        built2, sent2 = self._tick(self.TRADING_DAY, post + timedelta(minutes=15))
        self.assertEqual(built2, [])
        self.assertEqual(sent2, [])

    def test_startup_registers_only_when_configured(self):
        class Sched:
            def __init__(self):
                self.jobs = {}

            def register(self, name, run, every_hours=None, at_hour=None):
                self.jobs[name] = {"every_hours": every_hours, "at_hour": at_hour}

        def boot(extras):
            sch = Sched()
            ctx = mock.Mock()
            ctx.scheduler = sch
            ctx.config.imessage.chat_identifier = "owner-chat"
            ctx.extras = extras
            asyncio.run(MarketsPlugin().startup(ctx))
            return sch

        self.assertNotIn("market_open_brief", boot({"markets": {}}).jobs)
        sch = boot({"markets": {"brief_at_open": True}})
        self.assertEqual(sch.jobs["market_open_brief"]["every_hours"], 0.25)


if __name__ == "__main__":
    unittest.main()
