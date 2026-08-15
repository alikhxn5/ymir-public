"""Tests for ymir.backoff and its two application sites.

Offline and deterministic (jitter defaults off; the one jitter test only
asserts bounds). The contract pinned here:

  * fib_delay: Fibonacci escalation in units of `base`, hard-capped,
    fib_delay(0) == 0 so first failures keep the normal cadence.
  * Backoff: next() escalates 1,1,2,3,5,... x base, reset() forgives,
    jitter never leaves [base, cap].
  * Scheduler: an INTERVAL job failing repeatedly has its next retry pushed
    out on the curve (extra wait on top of the interval, capped), success
    clears it, at_hour jobs are exempt, and _due honors the extra wait.
  * iMessage transport: poll-iteration failures sleep the escalating curve;
    a healthy iteration resets it and sleeps exactly poll_seconds.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_backoff -v
"""

from __future__ import annotations

import asyncio
import contextlib
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ymir.backoff import Backoff, fib_delay


class FibDelayTest(unittest.TestCase):
    def test_zero_and_negative_failures_wait_nothing(self):
        self.assertEqual(fib_delay(0, base=2.0, cap=60.0), 0.0)
        self.assertEqual(fib_delay(-3, base=2.0, cap=60.0), 0.0)

    def test_fibonacci_progression_in_units_of_base(self):
        got = [fib_delay(n, base=2.0, cap=1000.0) for n in range(1, 7)]
        self.assertEqual(got, [2.0, 2.0, 4.0, 6.0, 10.0, 16.0])

    def test_cap_bounds_the_curve(self):
        self.assertEqual(fib_delay(50, base=2.0, cap=60.0), 60.0)
        # a huge n must not overflow or crawl the whole sequence
        self.assertEqual(fib_delay(10**9, base=1.0, cap=30.0), 30.0)

    def test_nonpositive_base_is_zero(self):
        self.assertEqual(fib_delay(3, base=0.0, cap=60.0), 0.0)
        self.assertEqual(fib_delay(3, base=-1.0, cap=60.0), 0.0)


class BackoffTest(unittest.TestCase):
    def test_next_escalates_and_reset_forgives(self):
        b = Backoff(base=2.0, cap=10.0)
        self.assertEqual([b.next() for _ in range(5)], [2.0, 2.0, 4.0, 6.0, 10.0])
        self.assertEqual(b.next(), 10.0)  # capped, stays capped
        b.reset()
        self.assertEqual(b.failures, 0)
        self.assertEqual(b.next(), 2.0)

    def test_peek_does_not_record_a_failure(self):
        b = Backoff(base=1.0, cap=60.0)
        self.assertEqual(b.peek(), 1.0)
        self.assertEqual(b.failures, 0)
        b.next()
        self.assertEqual(b.peek(), 1.0)   # fib(2) == 1
        b.next()
        self.assertEqual(b.peek(), 2.0)   # fib(3) == 2

    def test_jitter_stays_within_floor_and_cap(self):
        b = Backoff(base=2.0, cap=10.0, jitter=0.5)
        for _ in range(50):
            d = b.next()
            self.assertGreaterEqual(d, 2.0)
            self.assertLessEqual(d, 10.0)

    def test_invalid_args_raise(self):
        with self.assertRaises(ValueError):
            Backoff(base=0.0)
        with self.assertRaises(ValueError):
            Backoff(base=5.0, cap=1.0)
        with self.assertRaises(ValueError):
            Backoff(base=1.0, cap=2.0, jitter=1.5)


# --------------------------------------------------------------------------- #
# scheduler: repeat-failure retry spacing (interval jobs only)
# --------------------------------------------------------------------------- #

class SchedulerBackoffTest(unittest.TestCase):
    def setUp(self):
        import ymir.scheduler as sched_mod
        self.mod = sched_mod
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._orig_state = sched_mod.STATE
        sched_mod.STATE = Path(self._tmp.name) / "schedule.json"
        self.addCleanup(setattr, sched_mod, "STATE", self._orig_state)

    def _sched(self):
        sched = self.mod.Scheduler()

        async def noop():
            pass

        sched.register("hourly", noop, every_hours=1)
        sched.register("daily", noop, at_hour=9)
        return sched

    def test_first_failure_keeps_normal_cadence(self):
        sched = self._sched()
        job = sched.jobs[0]
        sched._note_backoff(job)
        self.assertEqual(sched._retry_extra.get("hourly", 0.0), 0.0)

    def test_repeat_failures_escalate_fibonacci_capped(self):
        sched = self._sched()
        job = sched.jobs[0]  # interval 3600s
        extras = []
        for _ in range(8):
            sched._note_backoff(job)
            extras.append(sched._retry_extra["hourly"])
        # extra after n failures = fib(n-1) * interval, capped at 6h
        self.assertEqual(
            extras,
            [0.0, 3600.0, 3600.0, 7200.0, 10800.0, 18000.0,
             self.mod.BACKOFF_EXTRA_CAP_S, self.mod.BACKOFF_EXTRA_CAP_S],
        )

    def test_due_honors_the_extra_wait(self):
        sched = self._sched()
        job = sched.jobs[0]
        t0 = 1_000_000.0
        sched._state["hourly"] = t0
        # two failures -> extra 3600 on top of the 3600 interval
        sched._note_backoff(job)
        sched._note_backoff(job)
        self.assertFalse(sched._due(job, t0 + 3600 + 1))       # old cadence: blocked
        self.assertTrue(sched._due(job, t0 + 7200 + 1))        # interval + extra

    def test_success_clears_the_backoff(self):
        sched = self._sched()
        job = sched.jobs[0]
        for _ in range(4):
            sched._note_backoff(job)
        self.assertGreater(sched._retry_extra["hourly"], 0.0)
        sched._clear_backoff("hourly")
        self.assertNotIn("hourly", sched._retry_extra)
        self.assertNotIn("hourly", sched._fail_counts)
        t0 = 1_000_000.0
        sched._state["hourly"] = t0
        self.assertTrue(sched._due(job, t0 + 3600 + 1))        # normal cadence again

    def test_at_hour_jobs_are_exempt(self):
        sched = self._sched()
        daily = sched.jobs[1]
        for _ in range(5):
            sched._note_backoff(daily)
        self.assertNotIn("daily", sched._retry_extra)

    def test_run_loop_records_backoff_on_failure_and_clears_on_success(self):
        sched = self.mod.Scheduler()
        boom = {"on": True}

        async def flaky():
            if boom["on"]:
                raise RuntimeError("transient")

        sched.register("flaky", flaky, every_hours=0.0001)  # ~0.36s interval

        async def drive(until):
            task = asyncio.create_task(sched.run())
            try:
                for _ in range(200):
                    await asyncio.sleep(0.01)
                    if until():
                        break
            finally:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

        # Failure pass: the loop must record a consecutive-failure count.
        asyncio.run(drive(lambda: sched._fail_counts.get("flaky", 0) >= 1))
        self.assertGreaterEqual(sched._fail_counts["flaky"], 1)

        # Recovery pass: allow the job to succeed; backoff must clear.
        boom["on"] = False
        sched._retry_extra.pop("flaky", None)  # let it become due promptly
        sched._state["flaky"] = 0.0
        asyncio.run(drive(lambda: "flaky" not in sched._fail_counts))
        self.assertNotIn("flaky", sched._fail_counts)
        self.assertNotIn("flaky", sched._retry_extra)


# --------------------------------------------------------------------------- #
# iMessage transport: poll error backoff, healthy timing untouched
# --------------------------------------------------------------------------- #

from ymir.config import Config, IMessageCfg          # noqa: E402
from ymir.transports import imessage as im           # noqa: E402


class _FakeTasks:
    async def run_sync(self, fn, *args, **kwargs):
        return fn(*args, **kwargs)


class _FakeDispatcher:
    async def handle(self, msg, send):
        pass


class _StopPoll(BaseException):
    """Breaks run()'s infinite loop; BaseException so the poll loop's broad
    `except Exception` cannot swallow it (same trick as test_imessage)."""


class IMessagePollBackoffTest(unittest.TestCase):
    POLL_S = 0.001

    def setUp(self):
        self._old_state = im.STATE
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        im.STATE = Path(self._tmp.name) / "imessage.state.json"
        self.addCleanup(setattr, im, "STATE", self._old_state)

    def _transport(self):
        cfg = Config(imessage=IMessageCfg(
            mode="self", chat_identifier="+1555", poll_seconds=self.POLL_S,
        ))
        t = im.IMessageTransport(cfg, _FakeDispatcher(), _FakeTasks())
        t._conn = object()
        t._state.setdefault("last_seen_rowid", 0)
        return t

    def _drive(self, transport, outcomes):
        """Run the poll loop through `outcomes` (an Exception instance -> the
        fetch raises it; a list -> rows returned), then stop. Returns every
        asyncio.sleep delay the loop requested, in order."""
        feed = iter(list(outcomes))
        delays: list[float] = []

        def fake_fetch(conn, cfg, after_rowid):
            try:
                item = next(feed)
            except StopIteration:
                raise _StopPoll from None
            if isinstance(item, BaseException):
                raise item
            return item

        real_sleep = asyncio.sleep

        async def spy_sleep(delay, *a, **kw):
            delays.append(delay)
            await real_sleep(0)

        orig = im.fetch_new
        im.fetch_new = fake_fetch
        try:
            with mock.patch("asyncio.sleep", new=spy_sleep):
                with contextlib.suppress(_StopPoll):
                    asyncio.run(transport.run())
        finally:
            im.fetch_new = orig
        return delays

    def test_backoff_uses_poll_seconds_as_its_base(self):
        t = self._transport()
        self.assertEqual(t._backoff.base, self.POLL_S)

    def test_poll_errors_escalate_on_the_fib_curve(self):
        t = self._transport()
        delays = self._drive(t, [RuntimeError("boom")] * 4)
        b = self.POLL_S
        self.assertEqual(delays, [b, b, 2 * b, 3 * b])
        self.assertEqual(t._backoff.failures, 4)

    def test_healthy_iteration_resets_and_keeps_configured_cadence(self):
        t = self._transport()
        delays = self._drive(t, [RuntimeError("a"), RuntimeError("b"), [], []])
        b = self.POLL_S
        # two escalating error sleeps, then exactly poll_seconds per good poll
        self.assertEqual(delays, [b, b, b, b])
        self.assertEqual(t._backoff.failures, 0)

    def test_escalation_restarts_after_recovery(self):
        t = self._transport()
        delays = self._drive(
            t,
            [RuntimeError("x")] * 3 + [[]] + [RuntimeError("y")] * 3,
        )
        b = self.POLL_S
        self.assertEqual(delays, [b, b, 2 * b, b, b, b, 2 * b])

    def test_sqlite_error_backs_off_and_reconnects(self):
        import sqlite3
        t = self._transport()
        reconnects = []

        def fake_connect():
            reconnects.append(1)
            return object()

        with mock.patch.object(im, "db_connect", new=fake_connect):
            delays = self._drive(t, [sqlite3.OperationalError("locked")] * 2)
        # each DB error: escalating sleep, dropped handle, fresh connection
        self.assertEqual(delays, [self.POLL_S, self.POLL_S])
        self.assertEqual(len(reconnects), 2)
        self.assertEqual(t._backoff.failures, 2)


if __name__ == "__main__":
    unittest.main()
