"""Tests for the meds plugin — daily dose check-in + one watched symptom.

The symptom is configuration, not code (see the plugin docstring), so the
fixtures below set watch_for the way a real install does. "itch" is a
stand-in chosen for the tests and means nothing.

Deterministic and offline: no network, no brain, no osascript. State is
redirected to a temp dir; day-dependent logic runs with time.time patched
inside a with-block (the pattern test_gates uses).

The contract these tests pin: a missing/disabled config block registers no
job; the job fires at the configured hour, never texts twice in one local
day, and stays silent once today's dose is logged (quiet_after_logged);
the symptom question rides along only while the watch period is active; dose and note
logging via handle() update state, mirror into memory, and reply with the
streak / the calm prescriber line; the log is capped at 400 entries.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_meds -v
"""

from __future__ import annotations

import asyncio
import pathlib
import tempfile
import time
import unittest
from unittest import mock

from ymir.events import Message
from ymir.plugins import meds as meds_mod
from ymir.plugins.base import Context
from ymir.plugins.meds import MedsPlugin


def _ts(y, mo, d, h=12) -> float:
    return time.mktime((y, mo, d, h, 0, 0, 0, 0, -1))


TUESDAY = _ts(2026, 8, 4, 10)       # during the seeded watch window
LATER = _ts(2026, 8, 20, 10)        # after watch_until in the gating test


class FakeTasks:
    async def run_sync(self, fn, *args, **kwargs):
        return fn(*args, **kwargs)


class FakeScheduler:
    def __init__(self):
        self.jobs = {}

    def register(self, name, run, every_hours=None, at_hour=None):
        self.jobs[name] = {"run": run, "every_hours": every_hours, "at_hour": at_hour}


class FakeIMessage:
    def __init__(self, chat_identifier="owner-chat"):
        self.chat_identifier = chat_identifier


class FakeConfig:
    def __init__(self, chat_identifier="owner-chat"):
        self.imessage = FakeIMessage(chat_identifier)


class NotifySink:
    def __init__(self):
        self.sent = []

    async def __call__(self, chat_id, reply):
        self.sent.append((chat_id, reply))


class FakeMemory:
    def __init__(self):
        self.rows = []

    def add(self, chat_id, role, content, source="", meta=None):
        self.rows.append((chat_id, role, content, source, meta or {}))


def make_ctx(extras=None, chat="owner-chat", memory=None):
    sink = NotifySink()
    ctx = Context(
        config=FakeConfig(chat),
        brain=None,
        memory=memory,
        tasks=FakeTasks(),
        notify=sink,
        scheduler=FakeScheduler(),
        extras=extras or {},
    )
    return ctx, sink


class MedsBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self._orig = meds_mod.MEDS_PATH
        meds_mod.MEDS_PATH = pathlib.Path(self.tmp.name) / "meds_state.json"
        self.addCleanup(setattr, meds_mod, "MEDS_PATH", self._orig)
        self.plugin = MedsPlugin()

    def _handle(self, text, ctx=None):
        ctx = ctx or make_ctx(extras={"meds": {"enabled": True, "watch_for": "itch"}})[0]
        msg = Message(chat_id="owner-chat", text=text, source="imessage")
        return asyncio.run(self.plugin.handle(msg, {}, ctx))


class MedsStartupTest(MedsBase):
    def test_missing_block_registers_nothing(self):
        ctx, _ = make_ctx(extras={})
        asyncio.run(self.plugin.startup(ctx))
        self.assertEqual(ctx.scheduler.jobs, {})

    def test_disabled_registers_nothing(self):
        ctx, _ = make_ctx(extras={"meds": {"enabled": False}})
        asyncio.run(self.plugin.startup(ctx))
        self.assertEqual(ctx.scheduler.jobs, {})

    def test_enabled_registers_at_configured_hour(self):
        ctx, _ = make_ctx(extras={"meds": {"enabled": True, "watch_for": "itch", "hour": 21}})
        asyncio.run(self.plugin.startup(ctx))
        self.assertIn("meds_checkin", ctx.scheduler.jobs)
        self.assertEqual(ctx.scheduler.jobs["meds_checkin"]["at_hour"], 21)


class MedsJobTest(MedsBase):
    def _job(self, extras):
        ctx, sink = make_ctx(extras=extras)
        asyncio.run(self.plugin.startup(ctx))
        return ctx.scheduler.jobs["meds_checkin"]["run"], sink

    def test_job_sends_once_per_day(self):
        # Explicit fake name via extras — the check-in must render the
        # configured name, never a hardcoded default.
        job, sink = self._job({"meds": {"enabled": True, "watch_for": "itch", "name": "TestMed"}})
        with mock.patch("time.time", return_value=TUESDAY):
            asyncio.run(job())
            asyncio.run(job())  # restart double-fire on the same date
        self.assertEqual(len(sink.sent), 1)
        chat, reply = sink.sent[0]
        self.assertEqual(chat, "owner-chat")
        self.assertIn("TestMed", reply.text)
        # watch_until empty -> watch assumed active -> symptom question
        self.assertIn("itch", reply.text.lower())

    def test_quiet_after_logged_dose_silences_the_job(self):
        job, sink = self._job({"meds": {"enabled": True, "watch_for": "itch"}})
        with mock.patch("time.time", return_value=TUESDAY):
            self._handle("meds done")
            asyncio.run(job())
        self.assertEqual(sink.sent, [])

    def test_quiet_false_still_texts_once(self):
        job, sink = self._job({"meds": {"enabled": True, "watch_for": "itch", "quiet_after_logged": False}})
        with mock.patch("time.time", return_value=TUESDAY):
            self._handle("meds done")
            asyncio.run(job())
            asyncio.run(job())
        self.assertEqual(len(sink.sent), 1)

    def test_watch_until_gates_the_symptom_question(self):
        extras = {"meds": {"enabled": True, "watch_for": "itch", "watch_until": "2026-08-10"}}
        job, sink = self._job(extras)
        with mock.patch("time.time", return_value=TUESDAY):  # 8/4 <= 8/10
            asyncio.run(job())
        with mock.patch("time.time", return_value=LATER):    # 8/20 > 8/10
            asyncio.run(job())
        self.assertEqual(len(sink.sent), 2)
        self.assertIn("itch", sink.sent[0][1].text.lower())
        self.assertNotIn("itch", sink.sent[1][1].text.lower())
        self.assertIn("taken today", sink.sent[1][1].text.lower())


class MedsHandleTest(MedsBase):
    def test_done_logs_dose_and_replies_streak(self):
        reply = self._handle("meds done")
        self.assertIn("Streak: 1 day", reply.text)
        state = meds_mod._load()
        self.assertEqual(len(state["log"]), 1)
        self.assertTrue(state["log"][0]["dose"])
        self.assertEqual(state["log"][0]["date"], meds_mod._today())

    def test_done_twice_says_already_logged(self):
        self._handle("took my meds")
        reply = self._handle("meds done")
        self.assertIn("already logged", reply.text.lower())

    def test_symptom_note_logs_and_replies_the_safety_line(self):
        reply = self._handle("meds itch small red patch on forearm")
        self.assertIn("same-day call", reply.text)
        self.assertIn("urgent care", reply.text)
        state = meds_mod._load()
        self.assertEqual(state["log"][0]["note"], "small red patch on forearm")

    def test_symptom_note_beats_dose_keywords(self):
        # "yes" is a dose keyword; the itch note must win the parse.
        reply = self._handle("itch yes, spreading on my arm")
        self.assertIn("urgent care", reply.text)

    def test_status_summarizes_last_7_days(self):
        self._handle("meds done")
        reply = self._handle("meds status")
        self.assertIn("last 7 days", reply.text)
        self.assertIn("Taken 1/7", reply.text)

    def test_unrecognized_gives_usage_hint(self):
        reply = self._handle("meds")
        self.assertIn("meds done", reply.text)
        self.assertIn("meds note", reply.text)

    def test_log_entries_mirror_into_memory(self):
        mem = FakeMemory()
        ctx, _ = make_ctx(extras={"meds": {"enabled": True, "watch_for": "itch"}}, memory=mem)
        self._handle("meds done", ctx=ctx)
        self._handle("meds itch red patch", ctx=ctx)
        self.assertEqual(len(mem.rows), 2)
        chat, role, content, source, meta = mem.rows[0]
        self.assertEqual((chat, source), ("owner-chat", "meds"))
        self.assertIn("dose logged", content)
        self.assertIn("symptom note", mem.rows[1][2])


class MedsStateTest(MedsBase):
    def test_log_cap_enforced(self):
        def _fill(state):
            for i in range(410):
                day = time.strftime("%Y-%m-%d", time.localtime(TUESDAY - i * meds_mod.DAY))
                meds_mod._entry(state, day, TUESDAY)

        meds_mod._mutate(_fill)
        state = meds_mod._load()
        self.assertEqual(len(state["log"]), meds_mod.LOG_CAP)

    def test_corrupt_file_loads_blank(self):
        meds_mod.MEDS_PATH.parent.mkdir(parents=True, exist_ok=True)
        meds_mod.MEDS_PATH.write_text("{not json")
        state = meds_mod._load()
        self.assertEqual(state, {"log": [], "last_sent_date": ""})

    def test_watch_active_rules(self):
        self.assertTrue(meds_mod._watch_active("", "2026-08-04"))
        self.assertTrue(meds_mod._watch_active("2026-08-04", "2026-08-04"))
        self.assertFalse(meds_mod._watch_active("2026-08-03", "2026-08-04"))
        # unparseable date fails toward "still watching"
        self.assertTrue(meds_mod._watch_active("soonish", "2026-08-04"))


class MedsUnderstandingTest(MedsBase):
    """Pins the 2026-08-03 misunderstanding fixes: 'log it' records a dose
    (the bare word 'log' used to hijack the STATUS branch and answer with
    the chart), and dose messages naming past dates backfill those dates
    instead of logging today."""

    def _at(self, ts, text):
        with mock.patch("time.time", return_value=ts):
            return self._handle(text)

    def test_log_it_records_a_dose_not_status(self):
        reply = self._at(TUESDAY, "Log it please!")
        self.assertIn("Logged", reply.text)
        state = meds_mod._load()
        self.assertTrue(state["log"][0]["dose"])
        self.assertEqual(state["log"][0]["date"], "2026-08-04")

    def test_show_my_log_is_still_status(self):
        reply = self._at(TUESDAY, "show my meds log")
        self.assertIn("last 7 days", reply.text)

    def test_named_past_dates_backfill(self):
        reply = self._at(
            TUESDAY,
            "No, I've taken it on the 28th, the 31st, and the first as well",
        )
        state = meds_mod._load()
        have = {e["date"] for e in state["log"] if e["dose"]}
        self.assertEqual(have, {"2026-07-28", "2026-07-31", "2026-08-01"})
        self.assertIn("2026-07-28", reply.text)
        self.assertIn("2026-08-01", reply.text)

    def test_yesterday_backfills(self):
        self._at(TUESDAY, "took my meds yesterday")
        state = meds_mod._load()
        have = {e["date"] for e in state["log"] if e["dose"]}
        self.assertEqual(have, {"2026-08-03"})

    def test_future_ordinals_resolve_to_the_past(self):
        # Said on Aug 4, "the 28th" means July 28, never Aug 28.
        self._at(TUESDAY, "took it on the 28th")
        state = meds_mod._load()
        self.assertEqual(state["log"][0]["date"], "2026-07-28")

    def test_streak_recomputes_after_backfill(self):
        self._at(TUESDAY, "meds done")
        reply = self._at(TUESDAY, "I took it yesterday too")
        self.assertIn("Streak: 2 days", reply.text)

    def test_plain_done_still_logs_today(self):
        self._at(TUESDAY, "meds done")
        state = meds_mod._load()
        self.assertEqual(state["log"][0]["date"], "2026-08-04")


if __name__ == "__main__":
    unittest.main()
