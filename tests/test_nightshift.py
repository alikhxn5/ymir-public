"""Tests for the nightshift plugin — convert idle overnight Max quota into
shipped work via a bounded, verified, self-iterating loop wired into Ymir's
scheduler (the "Ralph loop" pattern).

Deterministic and offline: NO network, NO `claude -p`. The single "run one
increment" step is a well-named async method (`_run_increment`) that every test
monkeypatches with a fake, and the nightly-window gate is driven by an
INJECTABLE clock (a `now` callable) rather than real time.

Covered:
  * queue add / append / update with atomic (temp+replace) persistence
  * a redirected queue path keeps tests off the real data/ file
  * window gating: in-window runs work, out-of-window returns immediately
  * the disabled flag skips everything (no increment ever runs)
  * increment cap enforcement (never exceeds task.max_iterations)
  * a completed task marks done and fires exactly one owner notification
  * add requires a non-empty goal; cancel/status behave

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_nightshift -v
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time
import unittest
from pathlib import Path

from ymir.events import Message, Reply
from ymir.plugins import nightshift
from ymir.plugins.nightshift import NightShiftPlugin


# --------------------------------------------------------------------------- #
# fakes — mirror the kernel-test fake patterns (scriptable, no network)
# --------------------------------------------------------------------------- #

class FakeTasks:
    """ctx.tasks.run_sync — just runs the blocking fn inline in a thread-free
    way (the queue helpers are pure disk I/O and fine to run synchronously)."""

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


class FakeBrain:
    async def agent(self, prompt, system="", tools=None, chat_id=None):
        return "did some work"

    async def chat(self, prompt, system="", max_tokens=1000, chat_id=None):
        return "did some work"


def make_ctx(tmpdir, *, extras=None, chat_identifier="owner-chat"):
    """Build a Context with fakes and a notify sink. Returns (ctx, sent)."""
    sent = []

    async def notify(chat_id, reply: Reply):
        sent.append((chat_id, reply.text))

    from ymir.plugins.base import Context

    ctx = Context(
        config=FakeConfig(chat_identifier),
        brain=FakeBrain(),
        memory=None,
        tasks=FakeTasks(),
        notify=notify,
        scheduler=FakeScheduler(),
        extras=extras or {},
    )
    return ctx, sent


def _msg(text=""):
    return Message(chat_id="owner-chat", text=text, source="imessage")


class _QueueRedirect(unittest.TestCase):
    """Base: redirect the plugin's queue file into a temp dir so tests never
    touch the real data/nightshift_queue.json."""

    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix="nightshift-test-")
        self._orig_queue = nightshift.QUEUE_PATH
        nightshift.QUEUE_PATH = Path(self._tmp) / "nightshift_queue.json"

    def tearDown(self):
        nightshift.QUEUE_PATH = self._orig_queue


# --------------------------------------------------------------------------- #
# queue: add / append / update / atomicity
# --------------------------------------------------------------------------- #

class QueueTest(_QueueRedirect):
    def test_load_empty_when_missing(self):
        self.assertEqual(nightshift._load_queue(), [])

    def test_append_then_load_roundtrips(self):
        task = nightshift._append_task("ship the docs")
        self.assertTrue(task["id"])
        self.assertEqual(task["goal"], "ship the docs")
        self.assertEqual(task["status"], "pending")
        self.assertEqual(task["iterations_done"], 0)
        self.assertGreater(task["max_iterations"], 0)
        self.assertIn("created_ts", task)

        loaded = nightshift._load_queue()
        self.assertEqual(len(loaded), 1)
        self.assertEqual(loaded[0]["goal"], "ship the docs")

    def test_append_respects_custom_max_iterations(self):
        task = nightshift._append_task("do X", max_iterations=3)
        self.assertEqual(task["max_iterations"], 3)

    def test_update_task_persists_changes(self):
        task = nightshift._append_task("do X")
        nightshift._update_task(task["id"], {"status": "done", "iterations_done": 4})
        loaded = nightshift._load_queue()
        self.assertEqual(loaded[0]["status"], "done")
        self.assertEqual(loaded[0]["iterations_done"], 4)

    def test_update_unknown_id_is_noop(self):
        nightshift._append_task("do X")
        nightshift._update_task("nonexistent", {"status": "done"})
        loaded = nightshift._load_queue()
        self.assertEqual(loaded[0]["status"], "pending")

    def test_save_is_atomic_no_leftover_tempfiles(self):
        nightshift._append_task("do X")
        nightshift._append_task("do Y")
        # A crash mid-write must never corrupt the file; the temp+replace
        # pattern leaves no stray temp files behind in the dir.
        leftovers = [
            n for n in os.listdir(self._tmp)
            if n.startswith(".nightshift.") and n.endswith(".tmp")
        ]
        self.assertEqual(leftovers, [])
        # And the file is valid JSON list.
        raw = json.loads(nightshift.QUEUE_PATH.read_text())
        self.assertIsInstance(raw, list)
        self.assertEqual(len(raw), 2)

    def test_corrupt_queue_file_loads_as_empty(self):
        nightshift.QUEUE_PATH.parent.mkdir(parents=True, exist_ok=True)
        nightshift.QUEUE_PATH.write_text("{ not json")
        self.assertEqual(nightshift._load_queue(), [])

    def test_next_pending_returns_first_pending(self):
        t1 = nightshift._append_task("first")
        t2 = nightshift._append_task("second")
        nightshift._update_task(t1["id"], {"status": "done"})
        nxt = nightshift._next_pending(nightshift._load_queue())
        self.assertIsNotNone(nxt)
        self.assertEqual(nxt["id"], t2["id"])

    def test_next_pending_none_when_all_done(self):
        t = nightshift._append_task("only")
        nightshift._update_task(t["id"], {"status": "done"})
        self.assertIsNone(nightshift._next_pending(nightshift._load_queue()))


# --------------------------------------------------------------------------- #
# window gating — an INJECTABLE clock, never real time
# --------------------------------------------------------------------------- #

class WindowTest(unittest.TestCase):
    def test_in_window_default(self):
        # default window 02:00-06:00
        self.assertTrue(nightshift._in_window(2, 6, hour=3))
        self.assertTrue(nightshift._in_window(2, 6, hour=2))  # inclusive start
        self.assertTrue(nightshift._in_window(2, 6, hour=5))

    def test_out_of_window(self):
        self.assertFalse(nightshift._in_window(2, 6, hour=6))  # exclusive end
        self.assertFalse(nightshift._in_window(2, 6, hour=1))
        self.assertFalse(nightshift._in_window(2, 6, hour=14))

    def test_wrap_around_midnight_window(self):
        # a window that wraps past midnight, e.g. 22:00-04:00
        self.assertTrue(nightshift._in_window(22, 4, hour=23))
        self.assertTrue(nightshift._in_window(22, 4, hour=0))
        self.assertTrue(nightshift._in_window(22, 4, hour=3))
        self.assertFalse(nightshift._in_window(22, 4, hour=4))
        self.assertFalse(nightshift._in_window(22, 4, hour=12))


class JobGateTest(_QueueRedirect):
    """The scheduler job body only works INSIDE the nightly window, driven by
    an injectable `now` callable so no test depends on real wall-clock time."""

    def _clock(self, hour):
        # a now() returning a fixed local hour
        base = time.struct_time((2026, 7, 16, hour, 0, 0, 0, 197, -1))
        secs = time.mktime(base)
        return lambda: secs

    def _plugin_and_ctx(self, *, enabled=True, start=2, end=6):
        extras = {"nightshift": {"enabled": enabled, "start_hour": start,
                                 "end_hour": end, "max_iterations": 6}}
        ctx, sent = make_ctx(self._tmp, extras=extras)
        return NightShiftPlugin(), ctx, sent

    def test_out_of_window_runs_no_increment(self):
        p, ctx, sent = self._plugin_and_ctx()
        nightshift._append_task("do X")

        ran = {"n": 0}

        async def fake_inc(task, ctx):
            ran["n"] += 1
            return {"done": True, "progress": "x"}

        p._run_increment = fake_inc  # type: ignore[assignment]

        async def go():
            job = p._make_job(ctx, "owner-chat", now=self._clock(14))  # 2pm
            await job()

        asyncio.run(go())
        self.assertEqual(ran["n"], 0, "no increment should run outside the window")
        self.assertEqual(sent, [])

    def test_in_window_runs_one_increment(self):
        p, ctx, sent = self._plugin_and_ctx()
        nightshift._append_task("do X")

        ran = {"n": 0}

        async def fake_inc(task, ctx):
            ran["n"] += 1
            return {"done": False, "progress": "made progress"}

        p._run_increment = fake_inc  # type: ignore[assignment]

        async def go():
            job = p._make_job(ctx, "owner-chat", now=self._clock(3))  # 3am
            await job()

        asyncio.run(go())
        self.assertEqual(ran["n"], 1, "exactly one increment runs per in-window tick")
        # progress + iteration count persisted
        loaded = nightshift._load_queue()
        self.assertEqual(loaded[0]["iterations_done"], 1)
        self.assertEqual(loaded[0]["progress"], "made progress")
        self.assertEqual(loaded[0]["status"], "pending")  # not done yet

    def test_disabled_flag_skips_everything(self):
        p, ctx, sent = self._plugin_and_ctx(enabled=False)
        nightshift._append_task("do X")

        ran = {"n": 0}

        async def fake_inc(task, ctx):
            ran["n"] += 1
            return {"done": True, "progress": "x"}

        p._run_increment = fake_inc  # type: ignore[assignment]

        async def go():
            job = p._make_job(ctx, "owner-chat", now=self._clock(3))  # in window
            await job()

        asyncio.run(go())
        self.assertEqual(ran["n"], 0, "disabled: no increment even inside the window")
        self.assertEqual(sent, [])

    def test_empty_queue_in_window_does_nothing(self):
        p, ctx, sent = self._plugin_and_ctx()

        ran = {"n": 0}

        async def fake_inc(task, ctx):
            ran["n"] += 1
            return {"done": True, "progress": "x"}

        p._run_increment = fake_inc  # type: ignore[assignment]

        async def go():
            job = p._make_job(ctx, "owner-chat", now=self._clock(3))
            await job()

        asyncio.run(go())
        self.assertEqual(ran["n"], 0)
        self.assertEqual(sent, [])


# --------------------------------------------------------------------------- #
# increment cap enforcement + done notification
# --------------------------------------------------------------------------- #

class IncrementCapTest(_QueueRedirect):
    def _clock(self, hour):
        base = time.struct_time((2026, 7, 16, hour, 0, 0, 0, 197, -1))
        secs = time.mktime(base)
        return lambda: secs

    def _run_job_n_times(self, p, ctx, n, now):
        async def go():
            for _ in range(n):
                job = p._make_job(ctx, "owner-chat", now=now)
                await job()

        asyncio.run(go())

    def test_never_exceeds_max_iterations(self):
        extras = {"nightshift": {"enabled": True, "start_hour": 2, "end_hour": 6,
                                 "max_iterations": 6}}
        ctx, sent = make_ctx(self._tmp, extras=extras)
        p = NightShiftPlugin()
        nightshift._append_task("do X", max_iterations=3)

        # a never-completing increment — the CAP must stop it, not completion
        async def fake_inc(t, c):
            return {"done": False, "progress": f"iter {t['iterations_done']}"}

        p._run_increment = fake_inc  # type: ignore[assignment]

        # run the job many more times than the cap
        self._run_job_n_times(p, ctx, 10, self._clock(3))

        loaded = nightshift._load_queue()
        self.assertEqual(loaded[0]["iterations_done"], 3,
                         "iterations must be capped at max_iterations")
        self.assertEqual(loaded[0]["status"], "done",
                         "hitting the cap marks the task done")
        # exactly one completion notification, mentioning the goal
        self.assertEqual(len(sent), 1)
        self.assertIn("do X", sent[0][1])

    def test_completion_marks_done_and_notifies_once(self):
        extras = {"nightshift": {"enabled": True, "start_hour": 2, "end_hour": 6,
                                 "max_iterations": 6}}
        ctx, sent = make_ctx(self._tmp, extras=extras)
        p = NightShiftPlugin()
        nightshift._append_task("do X", max_iterations=6)

        calls = {"n": 0}

        async def fake_inc(t, c):
            calls["n"] += 1
            # completes on the 2nd increment, well before the cap
            return {"done": calls["n"] >= 2, "progress": f"step {calls['n']}"}

        p._run_increment = fake_inc  # type: ignore[assignment]

        # run the job 5 times; it should stop after completion at iter 2
        self._run_job_n_times(p, ctx, 5, self._clock(3))

        self.assertEqual(calls["n"], 2, "increment stops being called once done")
        loaded = nightshift._load_queue()
        self.assertEqual(loaded[0]["status"], "done")
        self.assertEqual(loaded[0]["iterations_done"], 2)
        self.assertEqual(len(sent), 1, "exactly one completion notification")
        self.assertEqual(sent[0][0], "owner-chat")

    def test_increment_failure_never_crashes_job(self):
        extras = {"nightshift": {"enabled": True, "start_hour": 2, "end_hour": 6}}
        ctx, sent = make_ctx(self._tmp, extras=extras)
        p = NightShiftPlugin()
        nightshift._append_task("do X", max_iterations=6)

        async def boom(t, c):
            raise RuntimeError("agent exploded")

        p._run_increment = boom  # type: ignore[assignment]

        async def go():
            job = p._make_job(ctx, "owner-chat", now=self._clock(3))
            # must NOT raise — best-effort job body
            await job()

        asyncio.run(go())  # should complete without raising
        # the task remains pending; a failed increment doesn't advance/complete
        loaded = nightshift._load_queue()
        self.assertEqual(loaded[0]["status"], "pending")


# --------------------------------------------------------------------------- #
# intents / handle — add / cancel / status by message
# --------------------------------------------------------------------------- #

class HandleTest(_QueueRedirect):
    def _plugin_ctx(self, extras=None):
        ctx, sent = make_ctx(self._tmp, extras=extras or {"nightshift": {"enabled": True}})
        return NightShiftPlugin(), ctx, sent

    def test_status_on_empty_queue(self):
        p, ctx, _ = self._plugin_ctx()
        reply = asyncio.run(p.handle(_msg("nightshift"), {}, ctx))
        self.assertTrue(reply.text)
        self.assertIn("empty", reply.text.lower())

    def test_add_requires_nonempty_goal(self):
        p, ctx, _ = self._plugin_ctx()
        reply = asyncio.run(p.handle(_msg(), {"op": "add", "goal": "   "}, ctx))
        self.assertIn("goal", reply.text.lower())
        self.assertEqual(nightshift._load_queue(), [])

    def test_add_appends_task(self):
        p, ctx, _ = self._plugin_ctx()
        reply = asyncio.run(p.handle(_msg(), {"op": "add", "goal": "write the README"}, ctx))
        self.assertIn("write the README", reply.text)
        q = nightshift._load_queue()
        self.assertEqual(len(q), 1)
        self.assertEqual(q[0]["goal"], "write the README")
        self.assertEqual(q[0]["status"], "pending")

    def test_status_lists_queued_tasks(self):
        p, ctx, _ = self._plugin_ctx()
        nightshift._append_task("task one")
        nightshift._append_task("task two")
        reply = asyncio.run(p.handle(_msg("nightshift"), {"op": "status"}, ctx))
        self.assertIn("task one", reply.text)
        self.assertIn("task two", reply.text)

    def test_cancel_marks_task_cancelled(self):
        p, ctx, _ = self._plugin_ctx()
        t = nightshift._append_task("cancel me")
        reply = asyncio.run(p.handle(_msg(), {"op": "cancel", "id": t["id"]}, ctx))
        self.assertIn("cancel", reply.text.lower())
        loaded = nightshift._load_queue()
        self.assertEqual(loaded[0]["status"], "cancelled")
        # a cancelled task is not picked up as pending work
        self.assertIsNone(nightshift._next_pending(loaded))

    def test_cancel_unknown_id_reports_not_found(self):
        p, ctx, _ = self._plugin_ctx()
        reply = asyncio.run(p.handle(_msg(), {"op": "cancel", "id": "nope"}, ctx))
        self.assertTrue(reply.text)


# --------------------------------------------------------------------------- #
# startup — registers the job only when enabled + chat + scheduler present
# --------------------------------------------------------------------------- #

class StartupTest(_QueueRedirect):
    def test_registers_job_when_enabled(self):
        ctx, _ = make_ctx(self._tmp, extras={"nightshift": {"enabled": True}})
        p = NightShiftPlugin()
        asyncio.run(p.startup(ctx))
        self.assertIn("night_shift", ctx.scheduler.jobs)
        # interval mode (runs on a tick, gates internally on the window)
        self.assertIsNotNone(ctx.scheduler.jobs["night_shift"]["every_hours"])

    def test_no_job_when_disabled(self):
        ctx, _ = make_ctx(self._tmp, extras={"nightshift": {"enabled": False}})
        p = NightShiftPlugin()
        asyncio.run(p.startup(ctx))
        self.assertNotIn("night_shift", ctx.scheduler.jobs)

    def test_no_job_when_no_chat_identifier(self):
        ctx, _ = make_ctx(self._tmp, extras={"nightshift": {"enabled": True}},
                          chat_identifier="")
        p = NightShiftPlugin()
        asyncio.run(p.startup(ctx))
        self.assertNotIn("night_shift", ctx.scheduler.jobs)

    def test_default_disabled_when_no_config(self):
        # no nightshift block at all → default enabled=false, no job
        ctx, _ = make_ctx(self._tmp, extras={})
        p = NightShiftPlugin()
        asyncio.run(p.startup(ctx))
        self.assertNotIn("night_shift", ctx.scheduler.jobs)


class QueuePruneTest(unittest.TestCase):
    def test_active_tasks_kept_in_order(self):
        from ymir.plugins import nightshift as ns
        tasks = [
            {"id": "a", "status": "pending", "created_ts": 1.0},
            {"id": "b", "status": "running", "created_ts": 2.0},
        ]
        self.assertEqual([t["id"] for t in ns._prune(tasks)], ["a", "b"])

    def test_terminal_tasks_capped_newest_first(self):
        from ymir.plugins import nightshift as ns
        tasks = [{"id": str(i), "status": "done", "created_ts": float(i)}
                 for i in range(ns._MAX_TERMINAL + 10)]
        pruned = ns._prune(tasks)
        self.assertEqual(len(pruned), ns._MAX_TERMINAL)
        # the newest (highest created_ts) survive; the oldest are dropped
        ids = {t["id"] for t in pruned}
        self.assertIn(str(ns._MAX_TERMINAL + 9), ids)
        self.assertNotIn("0", ids)

    def test_active_kept_even_when_terminal_overflows(self):
        from ymir.plugins import nightshift as ns
        tasks = [{"id": "keepme", "status": "pending", "created_ts": 0.0}]
        tasks += [{"id": f"d{i}", "status": "cancelled", "created_ts": float(i)}
                  for i in range(ns._MAX_TERMINAL + 5)]
        pruned = ns._prune(tasks)
        self.assertIn("keepme", {t["id"] for t in pruned})
        self.assertEqual(len(pruned), ns._MAX_TERMINAL + 1)


if __name__ == "__main__":
    unittest.main()
