"""Tests for fractal memory rollups — plugin cascade + storage + rendering.

Fully offline: a fake brain returns canned summaries (and records every
call), memory is a real Memory on a temp path, and day-dependent logic runs
with time.time patched (the test_meds pattern). The contract pinned here:

  * scheduling honors memory_rollups.enabled/hour; disabled or missing
    block registers ZERO jobs (rollups cost real brain calls);
  * the cascade is self-similar and cheap: daily summarizes raw messages
    (ONE call), weekly (Sundays) summarizes the week's DAILY rollups (ONE
    call, never raw history), monthly (month-end) summarizes the month's
    WEEKLY rollups (ONE call);
  * quiet day / no lower-level rollups -> ZERO calls; re-running a day is
    idempotent (the stored row is the debounce);
  * every call is tools=[] — raw conversation must never meet a tool loop;
  * render_rollups keeps the latest daily exempt from the budget and drops
    whole entries with a stated count (render_facts discipline), and
    Brain._with_facts injects the block next to facts/learnings.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_rollups -v
"""

from __future__ import annotations

import asyncio
import datetime as dt
import pathlib
import tempfile
import time
import unittest
from unittest import mock

from ymir.events import Message
from ymir.memory import Memory
from ymir.plugins.base import Context
from ymir.plugins.rollups import RollupsPlugin, day_key, month_key, week_key


def _ts(day: str, hour: int = 12) -> float:
    d = dt.date.fromisoformat(day)
    return time.mktime((d.year, d.month, d.day, hour, 0, 0, 0, 0, -1))


WEDNESDAY = "2026-07-29"      # plain mid-week, mid-month day
SUNDAY = "2026-07-26"         # closes ISO week 2026-W30
MONTH_END = "2026-07-31"      # Friday — month end without a week end
BOTH_END = "2026-05-31"       # Sunday AND month end — the full cascade


class FakeBrain:
    """Canned summarizer: reply keyed off the system prompt; every call
    (prompt/system/tools) is recorded for assertions."""

    def __init__(self):
        self.calls: list[dict] = []

    async def agent(self, prompt, system="", tools=None, **kw):
        self.calls.append({"prompt": prompt, "system": system, "tools": tools})
        if "ONE DAY" in system:
            return "DAILY-SUM"
        if "DAILY digests" in system:
            return "WEEKLY-SUM"
        return "MONTHLY-SUM"


class FakeTasks:
    async def run_sync(self, fn, *args, **kwargs):
        return fn(*args, **kwargs)


class FakeScheduler:
    def __init__(self):
        self.jobs = {}

    def register(self, name, run, every_hours=None, at_hour=None):
        self.jobs[name] = {"run": run, "every_hours": every_hours, "at_hour": at_hour}


class FakeIMessage:
    chat_identifier = "owner-chat"


class FakeConfig:
    imessage = FakeIMessage()


class NotifySink:
    def __init__(self):
        self.sent = []

    async def __call__(self, chat_id, reply):
        self.sent.append((chat_id, reply))


class RollupsBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.memory = Memory(path=pathlib.Path(self.tmp.name) / "memory.db")
        self.addCleanup(self.memory.close)
        self.brain = FakeBrain()
        self.plugin = RollupsPlugin()

    def make_ctx(self, extras=None):
        return Context(
            config=FakeConfig(),
            brain=self.brain,
            memory=self.memory,
            tasks=FakeTasks(),
            notify=NotifySink(),
            scheduler=FakeScheduler(),
            extras=extras if extras is not None else {"memory_rollups": {"enabled": True}},
        )

    def run_job(self, day: str, hour: int = 23, ctx=None):
        ctx = ctx or self.make_ctx()
        with mock.patch("time.time", return_value=_ts(day, hour)):
            asyncio.run(self.plugin._run_rollups(ctx))
        return ctx

    def seed_messages(self, day: str, texts, hour: int = 10):
        for i, text in enumerate(texts):
            with mock.patch("time.time", return_value=_ts(day, hour) + i):
                self.memory.add("owner-chat", "user", text, source="imessage")


# --------------------------------------------------------------------------- #
# scheduling
# --------------------------------------------------------------------------- #

class SchedulingTest(RollupsBase):
    def test_missing_block_registers_zero_jobs(self):
        ctx = self.make_ctx(extras={})
        asyncio.run(self.plugin.startup(ctx))
        self.assertEqual(ctx.scheduler.jobs, {})

    def test_disabled_registers_zero_jobs(self):
        ctx = self.make_ctx(extras={"memory_rollups": {"enabled": False, "hour": 23}})
        asyncio.run(self.plugin.startup(ctx))
        self.assertEqual(ctx.scheduler.jobs, {})

    def test_enabled_registers_at_configured_hour(self):
        ctx = self.make_ctx(extras={"memory_rollups": {"enabled": True, "hour": 21}})
        asyncio.run(self.plugin.startup(ctx))
        self.assertIn("memory_rollup", ctx.scheduler.jobs)
        self.assertEqual(ctx.scheduler.jobs["memory_rollup"]["at_hour"], 21)

    def test_default_hour_is_23_and_bad_values_clamp(self):
        ctx = self.make_ctx(extras={"memory_rollups": {"enabled": True}})
        asyncio.run(self.plugin.startup(ctx))
        self.assertEqual(ctx.scheduler.jobs["memory_rollup"]["at_hour"], 23)
        ctx2 = self.make_ctx(extras={"memory_rollups": {"enabled": True, "hour": 99}})
        asyncio.run(self.plugin.startup(ctx2))
        self.assertEqual(ctx2.scheduler.jobs["memory_rollup"]["at_hour"], 23)


# --------------------------------------------------------------------------- #
# the cascade
# --------------------------------------------------------------------------- #

class DailyRollupTest(RollupsBase):
    def test_daily_summarizes_the_days_messages_in_one_call(self):
        self.seed_messages(WEDNESDAY, ["fix the deploy", "book dentist"])
        self.run_job(WEDNESDAY)
        self.assertEqual(len(self.brain.calls), 1)
        call = self.brain.calls[0]
        self.assertEqual(call["tools"], [])          # raw text -> no tools, ever
        self.assertIn("fix the deploy", call["prompt"])
        row = self.memory.rollup("day", WEDNESDAY)
        self.assertEqual(row["summary"], "DAILY-SUM")
        self.assertEqual(row["meta"]["messages"], 2)
        # mid-week, mid-month: no weekly/monthly rollup, no extra calls
        self.assertIsNone(self.memory.rollup("week", week_key(dt.date.fromisoformat(WEDNESDAY))))
        self.assertEqual(self.memory.rollups("month"), [])

    def test_quiet_day_makes_zero_calls(self):
        self.run_job(WEDNESDAY)
        self.assertEqual(self.brain.calls, [])
        self.assertIsNone(self.memory.rollup("day", WEDNESDAY))

    def test_rerun_same_day_is_idempotent(self):
        self.seed_messages(WEDNESDAY, ["hello"])
        self.run_job(WEDNESDAY)
        self.run_job(WEDNESDAY)   # restart double-fire
        self.assertEqual(len(self.brain.calls), 1)

    def test_yesterdays_messages_are_not_in_todays_digest(self):
        self.seed_messages("2026-07-28", ["old news"])
        self.seed_messages(WEDNESDAY, ["fresh thing"])
        self.run_job(WEDNESDAY)
        prompt = self.brain.calls[0]["prompt"]
        self.assertIn("fresh thing", prompt)
        self.assertNotIn("old news", prompt)


class WeeklyRollupTest(RollupsBase):
    def _seed_week_dailies(self, sunday: str):
        d = dt.date.fromisoformat(sunday)
        monday = d - dt.timedelta(days=6)
        for i in range(6):  # Mon..Sat
            day = (monday + dt.timedelta(days=i)).isoformat()
            self.memory.add_rollup("day", day, f"daily digest {day}")

    def test_sunday_rolls_up_the_weeks_dailies_not_raw_history(self):
        self._seed_week_dailies(SUNDAY)
        self.seed_messages(SUNDAY, ["sunday secret plan"])
        self.run_job(SUNDAY)
        # exactly two calls: today's daily + the weekly
        self.assertEqual(len(self.brain.calls), 2)
        weekly = self.brain.calls[1]
        self.assertEqual(weekly["tools"], [])
        self.assertIn("daily digest 2026-07-20", weekly["prompt"])   # Monday
        self.assertIn("DAILY-SUM", weekly["prompt"])                 # today's daily
        # the weekly NEVER sees raw history — only prior rollups
        self.assertNotIn("sunday secret plan", weekly["prompt"])
        row = self.memory.rollup("week", "2026-W30")
        self.assertEqual(row["summary"], "WEEKLY-SUM")
        self.assertEqual(row["meta"]["end"], SUNDAY)

    def test_sunday_with_no_dailies_makes_no_weekly_call(self):
        self.run_job(SUNDAY)   # quiet day too -> zero calls at all
        self.assertEqual(self.brain.calls, [])
        self.assertIsNone(self.memory.rollup("week", "2026-W30"))

    def test_midweek_never_makes_a_weekly(self):
        self._seed_week_dailies(SUNDAY)
        self.seed_messages(WEDNESDAY, ["hello"])
        self.run_job(WEDNESDAY)
        self.assertEqual(len(self.brain.calls), 1)   # daily only


class MonthlyRollupTest(RollupsBase):
    def _seed_july_weeklies(self):
        self.memory.add_rollup("week", "2026-W28", "weekly digest W28",
                               meta={"start": "2026-07-06", "end": "2026-07-12"})
        self.memory.add_rollup("week", "2026-W29", "weekly digest W29",
                               meta={"start": "2026-07-13", "end": "2026-07-19"})

    def test_month_end_rolls_up_the_months_weeklies(self):
        self._seed_july_weeklies()
        # a weekly ending in AUGUST must not leak into July's rollup
        self.memory.add_rollup("week", "2026-W31", "weekly digest W31",
                               meta={"start": "2026-07-27", "end": "2026-08-02"})
        self.run_job(MONTH_END)   # quiet Friday: no daily call, month end
        self.assertEqual(len(self.brain.calls), 1)
        call = self.brain.calls[0]
        self.assertEqual(call["tools"], [])
        self.assertIn("weekly digest W28", call["prompt"])
        self.assertIn("weekly digest W29", call["prompt"])
        self.assertNotIn("weekly digest W31", call["prompt"])
        row = self.memory.rollup("month", "2026-07")
        self.assertEqual(row["summary"], "MONTHLY-SUM")
        self.assertEqual(row["meta"]["weeks"], 2)

    def test_month_end_without_weeklies_makes_no_call(self):
        self.run_job(MONTH_END)
        self.assertEqual(self.brain.calls, [])
        self.assertEqual(self.memory.rollups("month"), [])

    def test_full_cascade_on_a_sunday_month_end(self):
        # 2026-05-31: Sunday AND last day of May -> day + week + month,
        # exactly three calls, each level feeding the next.
        self.seed_messages(BOTH_END, ["wrap up May"])
        self.memory.add_rollup("day", "2026-05-30", "daily digest sat")
        self.memory.add_rollup("week", "2026-W20", "weekly digest W20",
                               meta={"start": "2026-05-11", "end": "2026-05-17"})
        self.run_job(BOTH_END)
        self.assertEqual(len(self.brain.calls), 3)
        self.assertIsNotNone(self.memory.rollup("day", BOTH_END))
        week = self.memory.rollup("week", "2026-W22")
        self.assertIsNotNone(week)
        month = self.memory.rollup("month", "2026-05")
        self.assertIsNotNone(month)
        # monthly saw the freshly-stored W22 weekly (end 2026-05-31) too
        self.assertIn("WEEKLY-SUM", self.brain.calls[2]["prompt"])
        self.assertIn("weekly digest W20", self.brain.calls[2]["prompt"])


class StageIsolationTest(RollupsBase):
    def test_a_crashing_daily_does_not_block_the_weekly(self):
        async def boom(self, ctx, today, now):
            raise RuntimeError("daily exploded")

        self.memory.add_rollup("day", "2026-07-20", "daily digest mon")
        with mock.patch.object(RollupsPlugin, "_daily", new=boom):
            self.run_job(SUNDAY)
        self.assertIsNotNone(self.memory.rollup("week", "2026-W30"))


# --------------------------------------------------------------------------- #
# storage + rendering (budget discipline)
# --------------------------------------------------------------------------- #

class StorageTest(RollupsBase):
    def test_upsert_replaces_not_duplicates(self):
        self.memory.add_rollup("day", "2026-07-29", "v1")
        self.memory.add_rollup("day", "2026-07-29", "v2")
        rows = self.memory.rollups("day")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["summary"], "v2")

    def test_invalid_period_or_empty_fields_rejected(self):
        self.assertFalse(self.memory.add_rollup("year", "2026", "s"))
        self.assertFalse(self.memory.add_rollup("day", "", "s"))
        self.assertFalse(self.memory.add_rollup("day", "2026-07-29", "  "))

    def test_messages_between_is_a_window_not_everything(self):
        self.seed_messages("2026-07-28", ["before"])
        self.seed_messages(WEDNESDAY, ["inside"])
        start = _ts(WEDNESDAY, 0)
        rows = self.memory.messages_between(start, start + 86400)
        self.assertEqual([r["content"] for r in rows], ["inside"])


class RenderTest(RollupsBase):
    def test_empty_renders_empty(self):
        self.assertEqual(self.memory.render_rollups(), "")

    def test_latest_daily_is_budget_exempt(self):
        self.memory.add_rollup("day", "2026-07-29", "latest daily " + "x" * 400)
        out = self.memory.render_rollups(max_chars=50)   # far under the entry size
        self.assertIn("latest daily", out)
        self.assertIn("[day 2026-07-29]", out)

    def test_overflow_drops_whole_entries_with_a_count(self):
        self.memory.add_rollup("day", "2026-07-29", "tiny")
        self.memory.add_rollup("day", "2026-07-28", "older daily " + "y" * 300)
        self.memory.add_rollup("week", "2026-W30", "weekly " + "z" * 300)
        out = self.memory.render_rollups(max_chars=60)
        self.assertIn("tiny", out)                        # exempt latest daily
        self.assertNotIn("y" * 50, out)                   # dropped whole
        self.assertIn("older digests not shown", out)
        # no mid-line truncation: every kept line is complete
        for line in out.splitlines():
            self.assertFalse(line.endswith("…") and "digests not shown" not in line)

    def test_all_levels_render_newest_first_within_budget(self):
        self.memory.add_rollup("day", "2026-07-29", "day new")
        self.memory.add_rollup("day", "2026-07-28", "day old")
        self.memory.add_rollup("week", "2026-W30", "week sum")
        self.memory.add_rollup("month", "2026-06", "month sum")
        out = self.memory.render_rollups(max_chars=4000)
        for frag in ("day new", "day old", "week sum", "month sum"):
            self.assertIn(frag, out)
        self.assertLess(out.index("day new"), out.index("week sum"))

    def test_brain_with_facts_injects_the_digest_block(self):
        from ymir.brain import Brain
        self.memory.add_rollup("day", "2026-07-29", "the day digest")
        b = Brain.__new__(Brain)   # _with_facts touches only self.memory
        b.memory = self.memory
        out = b._with_facts("BASE-SYSTEM", "owner-chat")
        self.assertIn("Conversation digests", out)
        self.assertIn("the day digest", out)
        self.assertTrue(out.endswith("BASE-SYSTEM"))

    def test_stubbed_memory_without_render_rollups_still_works(self):
        from ymir.brain import Brain

        class OldMemory:
            def render_facts(self, chat_id, query=""):
                return "FACTS"

            def render_learnings(self, query="", intent=""):
                return ""

        b = Brain.__new__(Brain)
        b.memory = OldMemory()
        out = b._with_facts("SYS", "chat-1")
        self.assertIn("FACTS", out)
        self.assertTrue(out.endswith("SYS"))


# --------------------------------------------------------------------------- #
# on-demand status card
# --------------------------------------------------------------------------- #

class HandleTest(RollupsBase):
    def _handle(self, extras=None):
        ctx = self.make_ctx(extras=extras)
        msg = Message(chat_id="owner-chat", text="show my memory rollups",
                      source="imessage")
        return asyncio.run(self.plugin.handle(msg, {}, ctx))

    def test_status_reports_counts_and_latest(self):
        self.memory.add_rollup("day", "2026-07-29", "the daily digest")
        self.memory.add_rollup("week", "2026-W30", "the weekly digest")
        reply = self._handle()
        self.assertIn("daily: 1 stored, latest 2026-07-29", reply.text)
        self.assertIn("weekly: 1 stored", reply.text)
        self.assertIn("monthly: none yet", reply.text)
        self.assertIn("the daily digest", reply.text)

    def test_status_never_calls_the_brain(self):
        self._handle()
        self.assertEqual(self.brain.calls, [])

    def test_status_says_off_when_disabled(self):
        reply = self._handle(extras={})
        self.assertIn("off", reply.text)


if __name__ == "__main__":
    unittest.main()
