"""Offline tests for the watch-alert digest path.

Covers _digest_lib queue/flush mechanics, the severity gate in the markets and
worldbrief watch parsers and jobs, digest-flush job registration, and the
scheduler's repeat-failure streak suppression.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_digest -v
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path

from ymir.events import Reply
from ymir.plugins import _digest_lib as dl
from ymir.plugins import markets, worldbrief
from ymir.plugins.base import Context
from ymir.scheduler import Scheduler


def run(coro):
    return asyncio.run(coro)


# --------------------------------------------------------------------------- #
# fakes
# --------------------------------------------------------------------------- #

class FakeTasks:
    async def run_sync(self, fn, *args, **kwargs):
        return fn(*args, **kwargs)


class FakeBrain:
    cc = True

    def __init__(self, raw="NONE"):
        self.raw = raw

    async def agent(self, prompt, system=None, tools=None, chat_id=None, **kw):
        return self.raw


class FakeScheduler:
    def __init__(self):
        self.jobs = {}

    def register(self, name, run, every_hours=None, at_hour=None):
        self.jobs[name] = {"run": run, "every_hours": every_hours, "at_hour": at_hour}


class FakeIMessage:
    chat_identifier = "owner-chat"
    enabled = False


class FakeConfig:
    imessage = FakeIMessage()


def make_ctx(extras=None, raw="NONE", scheduler=None):
    sent = []

    async def notify(chat_id, reply: Reply):
        sent.append((chat_id, reply.text))

    ctx = Context(
        config=FakeConfig(),
        brain=FakeBrain(raw),
        memory=None,
        tasks=FakeTasks(),
        notify=notify,
        scheduler=scheduler if scheduler is not None else FakeScheduler(),
        extras=extras if extras is not None else {},
    )
    return ctx, sent


# --------------------------------------------------------------------------- #
# _digest_lib mechanics
# --------------------------------------------------------------------------- #

class SevParseTest(unittest.TestCase):
    def test_critical_recognised_case_insensitive(self):
        self.assertEqual(dl.parse_sev({"sev": "critical"}), dl.SEV_CRITICAL)
        self.assertEqual(dl.parse_sev({"sev": " CRITICAL "}), dl.SEV_CRITICAL)

    def test_anything_else_is_notable(self):
        for sev in ("notable", "urgent", "", None, 3, "crit"):
            self.assertEqual(dl.parse_sev({"sev": sev}), dl.SEV_NOTABLE)
        self.assertEqual(dl.parse_sev({}), dl.SEV_NOTABLE)


class DigestConfigTest(unittest.TestCase):
    def test_enabled_defaults_on(self):
        self.assertTrue(dl.digest_enabled({}))
        self.assertFalse(dl.digest_enabled({"digest": False}))

    def test_hours_default_and_validation(self):
        self.assertEqual(dl.digest_hours({}), dl.DEFAULT_DIGEST_HOURS)
        self.assertEqual(dl.digest_hours({"digest_hours": [9, 21]}), [9, 21])
        # garbage, dupes and out-of-range values filtered; empty -> default
        self.assertEqual(dl.digest_hours({"digest_hours": [9, 9, 31, "x"]}), [9])
        self.assertEqual(dl.digest_hours({"digest_hours": "noon"}), dl.DEFAULT_DIGEST_HOURS)
        self.assertEqual(dl.digest_hours({"digest_hours": []}), dl.DEFAULT_DIGEST_HOURS)


class QueueTest(unittest.TestCase):
    def test_queue_then_take_round_trip(self):
        state = {}
        dl.queue_lines(state, ["a", "b"], now=100.0)
        self.assertEqual(len(state["pending"]), 2)
        got = dl.take_pending(state, now=200.0)
        self.assertEqual(got, ["a", "b"])
        self.assertEqual(state["pending"], [])

    def test_cap_keeps_newest(self):
        state = {}
        dl.queue_lines(state, [f"l{i}" for i in range(dl.PENDING_CAP + 5)], now=100.0)
        self.assertEqual(len(state["pending"]), dl.PENDING_CAP)
        self.assertEqual(state["pending"][-1]["line"], f"l{dl.PENDING_CAP + 4}")

    def test_stale_and_duplicate_lines_dropped(self):
        now = time.time()
        state = {}
        dl.queue_lines(state, ["old"], now=now - dl.PENDING_TTL_H * 3600 - 60)
        dl.queue_lines(state, ["fresh", "fresh"], now=now)
        self.assertEqual(dl.take_pending(state, now=now), ["fresh"])

    def test_garbage_state_survives(self):
        state = {"pending": "not-a-list"}
        self.assertEqual(dl.take_pending(state), [])
        state = {"pending": [None, {"ts": "x"}, {"ts": time.time(), "line": ""}]}
        self.assertEqual(dl.take_pending(state), [])

    def test_format_digest(self):
        one = dl.format_digest("📈 Market digest", ["a"])
        self.assertIn("1 update", one)
        self.assertNotIn("updates", one)
        many = dl.format_digest("📈 Market digest", ["a", "b"])
        self.assertIn("2 updates", many)
        self.assertIn("• b", many)


# --------------------------------------------------------------------------- #
# parser severity gate (both plugins)
# --------------------------------------------------------------------------- #

_RAW = json.dumps([
    {"topic": "kospi crash", "line": "KOSPI halted after 11% plunge.", "sev": "critical"},
    {"topic": "chip drift", "line": "AMD slid 3% on sector worries."},
])


class ParseSevTest(unittest.TestCase):
    def test_markets_parse_carries_sev(self):
        items = markets._parse_watch(_RAW)
        self.assertEqual([i["sev"] for i in items], ["critical", "notable"])

    def test_worldbrief_parse_carries_sev(self):
        items = worldbrief._parse_watch(_RAW)
        self.assertEqual([i["sev"] for i in items], ["critical", "notable"])

    def test_none_and_garbage_still_fail_closed(self):
        for parse in (markets._parse_watch, worldbrief._parse_watch):
            self.assertEqual(parse("NONE"), [])
            self.assertEqual(parse("{not json"), [])

    def test_watch_prompts_define_sev(self):
        m = markets._system_watch([], [], "Monday", [], ["BTC"], ["EUR/USD"])
        w = worldbrief._system_watch([], [], "Monday", [])
        for sys_prompt in (m, w):
            self.assertIn('"sev"', sys_prompt)
            self.assertIn("critical", sys_prompt)


# --------------------------------------------------------------------------- #
# startup registration
# --------------------------------------------------------------------------- #

class RegistrationTest(unittest.TestCase):
    def test_markets_registers_digest_flush_jobs(self):
        sch = FakeScheduler()
        ctx, _ = make_ctx(extras={"markets": {"digest_hours": [9, 21]}}, scheduler=sch)
        run(markets.MarketsPlugin().startup(ctx))
        self.assertIn("market_digest_09", sch.jobs)
        self.assertIn("market_digest_21", sch.jobs)
        self.assertEqual(sch.jobs["market_digest_09"]["at_hour"], 9)

    def test_markets_digest_off_registers_none(self):
        sch = FakeScheduler()
        ctx, _ = make_ctx(extras={"markets": {"digest": False}}, scheduler=sch)
        run(markets.MarketsPlugin().startup(ctx))
        self.assertFalse([n for n in sch.jobs if n.startswith("market_digest_")])

    def test_worldbrief_registers_digest_flush_jobs(self):
        sch = FakeScheduler()
        ctx, _ = make_ctx(extras={"worldbrief": {}}, scheduler=sch)
        run(worldbrief.WorldBriefPlugin().startup(ctx))
        for hour in dl.DEFAULT_DIGEST_HOURS:
            self.assertIn(f"world_digest_{hour:02d}", sch.jobs)


# --------------------------------------------------------------------------- #
# watch job severity gate + flush (markets, end to end offline)
# --------------------------------------------------------------------------- #

class WatchGateTest(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory(prefix="digest-test-")
        self.addCleanup(self._tmpdir.cleanup)
        self._tmp = Path(self._tmpdir.name)
        self._saved = markets.STATE_PATH
        markets.STATE_PATH = self._tmp / "markets_state.json"

    def tearDown(self):
        markets.STATE_PATH = self._saved

    def test_critical_breaks_out_notable_queues_then_flushes_once(self):
        ctx, sent = make_ctx(extras={"markets": {}}, raw=_RAW)
        plugin = markets.MarketsPlugin()

        run(plugin._make_watch_job(ctx, "owner-chat")())
        self.assertEqual(len(sent), 1)
        self.assertIn("KOSPI", sent[0][1])  # critical broke out immediately

        state = json.loads(markets.STATE_PATH.read_text())
        self.assertEqual(len(state["pending"]), 1)
        self.assertIn("AMD", state["pending"][0]["line"])

        run(plugin._make_digest_flush_job(ctx, "owner-chat")())
        self.assertEqual(len(sent), 2)
        self.assertIn("Market digest", sent[1][1])
        self.assertIn("AMD", sent[1][1])
        # queue drained on disk; a second flush sends nothing
        run(plugin._make_digest_flush_job(ctx, "owner-chat")())
        self.assertEqual(len(sent), 2)

    def test_all_stale_pending_cleared_on_disk_by_silent_flush(self):
        # Queue entries past the TTL (daemon down over a weekend), then flush:
        # nothing is sendable, but the dead entries must still be drained from
        # the persisted state file — not re-scanned at every future flush.
        stale_ts = time.time() - dl.PENDING_TTL_H * 3600 - 60
        markets.STATE_PATH.write_text(json.dumps({
            "pending": [{"ts": stale_ts, "line": "stale news"}],
        }))
        ctx, sent = make_ctx(extras={"markets": {}})
        run(markets.MarketsPlugin()._make_digest_flush_job(ctx, "owner-chat")())
        self.assertEqual(sent, [])  # silent flush
        state = json.loads(markets.STATE_PATH.read_text())
        self.assertEqual(state["pending"], [])  # drain persisted to disk

    def test_digest_disabled_sends_everything_immediately(self):
        ctx, sent = make_ctx(extras={"markets": {"digest": False}}, raw=_RAW)
        run(markets.MarketsPlugin()._make_watch_job(ctx, "owner-chat")())
        self.assertEqual(len(sent), 2)


class WorldbriefStaleFlushTest(unittest.TestCase):
    def test_all_stale_pending_cleared_on_disk_by_silent_flush(self):
        tmpdir = tempfile.TemporaryDirectory(prefix="digest-test-")
        self.addCleanup(tmpdir.cleanup)
        saved = worldbrief.STATE_PATH
        worldbrief.STATE_PATH = Path(tmpdir.name) / "worldbrief_state.json"
        self.addCleanup(setattr, worldbrief, "STATE_PATH", saved)

        stale_ts = time.time() - dl.PENDING_TTL_H * 3600 - 60
        worldbrief.STATE_PATH.write_text(json.dumps({
            "pending": [{"ts": stale_ts, "line": "stale news"}],
        }))
        ctx, sent = make_ctx(extras={"worldbrief": {}})
        run(worldbrief.WorldBriefPlugin()._make_digest_flush_job(ctx, "owner-chat")())
        self.assertEqual(sent, [])  # silent flush
        state = json.loads(worldbrief.STATE_PATH.read_text())
        self.assertEqual(state["pending"], [])  # drain persisted to disk


# --------------------------------------------------------------------------- #
# scheduler repeat-failure streaks
# --------------------------------------------------------------------------- #

class StreakTest(unittest.TestCase):
    def _bare(self) -> Scheduler:
        s = Scheduler.__new__(Scheduler)  # skip __init__'s disk read
        s._streaks = {}
        return s

    def test_same_signature_advances_streak(self):
        s = self._bare()
        self.assertFalse(s._repeat("j", "E: x"))  # first: loud
        self.assertTrue(s._repeat("j", "E: x"))   # repeat: quiet
        self.assertEqual(s._streaks["j"], ("E: x", 2))

    def test_signature_change_resets_and_is_loud(self):
        s = self._bare()
        s._repeat("j", "E: x")
        s._repeat("j", "E: x")
        self.assertFalse(s._repeat("j", "E: y"))
        self.assertEqual(s._streaks["j"], ("E: y", 1))

    def test_jobs_streak_independently(self):
        s = self._bare()
        s._repeat("a", "E: x")
        self.assertFalse(s._repeat("b", "E: x"))


if __name__ == "__main__":
    unittest.main()
