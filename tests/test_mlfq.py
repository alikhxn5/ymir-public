"""MLFQ scheduler tests (ymir/kernel/process.py — see docs/mlfq.md).

Deterministic, offline, no real sleeps: agent bodies are FAKE — the kernel's
execution coroutine (`_attempt`, the one brain call) is monkeypatched with a
gated stub that blocks on a per-proc asyncio.Event, so tests decide exactly
when each "agent" finishes. Time is driven by an injected FakeClock (the
kernel's `clock` parameter), so demotion allotments and the periodic priority
boost are tested by advancing a number, never by sleeping.

Covers:
  * enqueue-when-full (spawn no longer rejects at the concurrency cap)
  * dispatch order across levels (highest non-empty queue wins)
  * FIFO within a level
  * hard cap on total queued work (old rejection path as backpressure)
  * concurrency cap still respected end-to-end
  * demotion accounting (with work waiting; never without contention)
  * periodic priority boost + the no-starvation property it guarantees
  * boost does not promote a brand-new background spawn on arrival
  * kill() of a queued (never-dispatched) agent, and of a running one
    (whose freed slot must go to the next queued agent)

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_mlfq -v
"""

from __future__ import annotations

import asyncio
import unittest

from ymir.kernel.process import Kernel, Q_BACKGROUND, Q_BATCH, Q_INTERACTIVE


class FakeBrain:
    """Never actually called — _attempt is monkeypatched — but the Kernel
    stores a brain, so give it a harmless one."""

    async def agent(self, prompt, system="", tools=None, chat_id=None):
        return "unused"

    async def judge(self, prompt, system="", max_tokens=1000, chat_id=None):
        return '{"ok": true, "gap": ""}'


class FakeClock:
    """Injected wall clock: tests advance time explicitly, no sleeps."""

    def __init__(self, t: float = 1000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, dt: float) -> None:
        self.t += dt


async def _noop_notify(chat_id, reply):
    pass


def make_kernel(clk=None, **kw):
    """A Kernel with the verify/ground judge calls disabled (they are covered
    by test_kernel/test_grounding; MLFQ tests isolate scheduling)."""
    kw.setdefault("default_owner", "u")
    kw.setdefault("self_verify", False)
    kw.setdefault("ground_results", False)
    return Kernel(FakeBrain(), _noop_notify, clock=clk or FakeClock(), **kw)


def rig(k: Kernel):
    """Replace the kernel's execution coroutine with a gated fake.

    Returns (started, events): `started` records proc ids in the order their
    bodies actually began executing (i.e. dispatch order), `events` gates
    each body — set events[pid] to let that agent finish.
    """
    started: list[str] = []
    events: dict[str, asyncio.Event] = {}

    async def fake_attempt(proc, goal_text):
        started.append(proc.id)
        ev = events.setdefault(proc.id, asyncio.Event())
        await ev.wait()
        return f"result-{proc.id}"

    k._attempt = fake_attempt  # instance attr shadows the bound method
    return started, events


async def release(events: dict, proc, drain: int = 6):
    """Let `proc`'s fake body return, await its task, then drain the loop a
    few passes so the finally-pumped scheduler dispatch lands."""
    events.setdefault(proc.id, asyncio.Event()).set()
    if proc._task is not None:
        try:
            await proc._task
        except asyncio.CancelledError:
            pass
    for _ in range(drain):
        await asyncio.sleep(0)


async def drain(n: int = 6):
    for _ in range(n):
        await asyncio.sleep(0)


class EnqueueTest(unittest.TestCase):
    def test_spawn_enqueues_when_slots_busy_and_dispatches_on_slot_free(self):
        async def go():
            k = make_kernel(max_concurrent=1)
            started, events = rig(k)
            a = k.spawn("job A")
            await drain()
            b = k.spawn("job B")
            # A got the slot immediately (old behavior preserved)…
            self.assertEqual(a.state, "running")
            # …and B is queued — NOT refused as "at capacity".
            self.assertEqual(b.state, "queued")
            self.assertIsNotNone(b.queued_ts)
            self.assertIsNone(b._task)
            self.assertIsNone(b.dispatched_ts)
            self.assertEqual(len(k.table.running()), 1)
            await release(events, a)
            # slot freed → B dispatched from the ready queue
            self.assertEqual(a.state, "done")
            self.assertEqual(b.state, "running")
            self.assertIsNotNone(b.dispatched_ts)
            await release(events, b)
            return started, a, b

        started, a, b = asyncio.run(go())
        self.assertEqual(started, [a.id, b.id])

    def test_as_dict_exposes_level_and_queue_timestamps(self):
        async def go():
            k = make_kernel(max_concurrent=1)
            _, events = rig(k)
            a = k.spawn("job A")
            b = k.spawn("job B", level=Q_BATCH)
            d = b.as_dict()
            self.assertEqual(d["level"], Q_BATCH)
            self.assertIsNotNone(d["queued"])
            self.assertIsNone(d["dispatched"])
            await release(events, a)
            self.assertIsNotNone(b.as_dict()["dispatched"])
            await release(events, b)

        asyncio.run(go())

    def test_reject_beyond_max_queued(self):
        async def go():
            k = make_kernel(max_concurrent=1, max_queued=2)
            _, events = rig(k)
            a = k.spawn("job A")
            b = k.spawn("job B")
            c = k.spawn("job C")
            d = k.spawn("job D")          # 1 running + 2 queued → refuse
            self.assertEqual(b.state, "queued")
            self.assertEqual(c.state, "queued")
            self.assertEqual(d.state, "failed")
            self.assertIn("at capacity", d.detail)
            self.assertEqual(k._queued_total(), 2)
            await release(events, a)
            await release(events, b)
            await release(events, c)

        asyncio.run(go())


class DispatchOrderTest(unittest.TestCase):
    def test_highest_nonempty_queue_wins(self):
        async def go():
            k = make_kernel(max_concurrent=1)
            started, events = rig(k)
            a = k.spawn("running one")
            await drain()
            # queue in REVERSE priority order — dispatch must ignore arrival
            # order across levels and go Q0 → Q1 → Q2
            z = k.spawn("background", level=Q_BACKGROUND)
            y = k.spawn("batch", level=Q_BATCH)
            x = k.spawn("interactive", level=Q_INTERACTIVE)
            for p in (a, x, y, z):
                await release(events, p)
            return started, [a.id, x.id, y.id, z.id]

        started, expect = asyncio.run(go())
        self.assertEqual(started, expect)

    def test_fifo_within_a_level(self):
        async def go():
            k = make_kernel(max_concurrent=1)
            started, events = rig(k)
            a = k.spawn("running one")
            await drain()
            b1 = k.spawn("batch 1", level=Q_BATCH)
            b2 = k.spawn("batch 2", level=Q_BATCH)
            b3 = k.spawn("batch 3", level=Q_BATCH)
            for p in (a, b1, b2, b3):
                await release(events, p)
            return started, [a.id, b1.id, b2.id, b3.id]

        started, expect = asyncio.run(go())
        self.assertEqual(started, expect)

    def test_concurrency_cap_still_respected(self):
        async def go():
            k = make_kernel(max_concurrent=4)
            started, events = rig(k)
            procs = [k.spawn(f"job {i}") for i in range(6)]
            await drain()
            self.assertEqual(len(k.table.running()), 4)
            self.assertEqual(k._queued_total(), 2)
            self.assertEqual([p.state for p in procs[4:]], ["queued", "queued"])
            # freeing one slot admits exactly one queued proc — never more
            await release(events, procs[0])
            self.assertEqual(len(k.table.running()), 4)
            self.assertEqual(k._queued_total(), 1)
            for p in procs[1:]:
                await release(events, p)
            self.assertEqual(len(k.table.running()), 0)
            return len(started)

        self.assertEqual(asyncio.run(go()), 6)


class DemotionTest(unittest.TestCase):
    def test_runner_past_allotment_is_demoted_while_work_waits(self):
        async def go():
            clk = FakeClock()
            # stock allotments: 120s / 300s / 600s (20% / 50% / 100% of 600)
            k = make_kernel(clk=clk, max_concurrent=1)
            _, events = rig(k)
            a = k.spawn("long runner")
            await drain()
            b = k.spawn("waiting", level=Q_BATCH)
            self.assertEqual(a.level, 0)
            clk.advance(121)              # past the Q0 allotment
            k._schedule()                 # a scheduling event observes it
            self.assertEqual(a.level, 1)
            self.assertEqual(a.state, "running", "demotion is accounting — no preemption")
            clk.advance(180)              # past the Q1 allotment (301s total)
            k._schedule()
            self.assertEqual(a.level, 2)
            clk.advance(10_000)           # bottom queue: never demoted further
            k._schedule()
            self.assertEqual(a.level, 2)
            self.assertTrue(any("demoted" in e["msg"] for e in a.logs()))
            await release(events, a)
            await release(events, b)

        asyncio.run(go())

    def test_no_demotion_without_queued_work(self):
        async def go():
            clk = FakeClock()
            k = make_kernel(clk=clk, max_concurrent=1)
            _, events = rig(k)
            a = k.spawn("long runner, no contention")
            await drain()
            clk.advance(500)              # way past Q0+Q1 allotments
            k._schedule()
            self.assertEqual(a.level, 0, "demotion is meaningless without contention")
            await release(events, a)

        asyncio.run(go())


class BoostTest(unittest.TestCase):
    def test_boost_promotes_queued_work_to_q0(self):
        async def go():
            clk = FakeClock()
            k = make_kernel(clk=clk, max_concurrent=1, boost_interval_s=100)
            started, events = rig(k)
            a = k.spawn("running one")
            await drain()
            z = k.spawn("stuck in Q2", level=Q_BACKGROUND)
            self.assertEqual(z.level, 2)
            clk.advance(101)
            k._schedule()                 # boost due → fires
            self.assertEqual(z.level, 0)
            self.assertEqual(len(k._ready[0]), 1)
            self.assertEqual(len(k._ready[2]), 0)
            self.assertTrue(any("boost" in e["msg"] for e in z.logs()))
            await release(events, a)
            self.assertEqual(z.state, "running")
            await release(events, z)
            return started, [a.id, z.id]

        started, expect = asyncio.run(go())
        self.assertEqual(started, expect)

    def test_brand_new_spawn_does_not_ride_the_boost(self):
        async def go():
            clk = FakeClock()
            k = make_kernel(clk=clk, max_concurrent=1, boost_interval_s=100)
            _, events = rig(k)
            a = k.spawn("running one")
            await drain()
            clk.advance(101)              # boost overdue, nothing queued
            w = k.spawn("new background job", level=Q_BACKGROUND)
            # Rule 5 boosts jobs already in the system: the due boost fires
            # (and resets) BEFORE w is enqueued, so w enters at its class.
            self.assertEqual(w.level, 2)
            await release(events, a)
            await release(events, w)

        asyncio.run(go())

    def test_no_starvation_of_background_work(self):
        async def go():
            clk = FakeClock()
            k = make_kernel(clk=clk, max_concurrent=1, boost_interval_s=100)
            started, events = rig(k)
            runner = k.spawn("interactive 0")
            await drain()
            z = k.spawn("background", level=Q_BACKGROUND)
            # a steady stream of interactive spawns keeps beating z at
            # every slot-free — classic MLFQ starvation…
            for i in (1, 2):
                nxt = k.spawn(f"interactive {i}")
                await release(events, runner)
                self.assertEqual(z.state, "queued", "z starves behind Q0 arrivals")
                runner = nxt
            # …until the periodic boost promotes z, after which it beats a
            # LATER-arriving interactive spawn to the slot.
            clk.advance(101)
            late = k.spawn("interactive late")
            await release(events, runner)
            self.assertEqual(z.state, "running")
            self.assertEqual(late.state, "queued")
            await release(events, z)
            await release(events, late)
            self.assertLess(started.index(z.id), started.index(late.id))

        asyncio.run(go())


class KillTest(unittest.TestCase):
    def test_kill_queued_agent_before_dispatch(self):
        async def go():
            k = make_kernel(max_concurrent=1)
            started, events = rig(k)
            a = k.spawn("running one")
            await drain()
            b = k.spawn("queued victim")
            self.assertEqual(b.state, "queued")
            self.assertTrue(k.kill(b.id))
            self.assertEqual(b.state, "killed")
            self.assertEqual(b.detail, "killed by user")
            self.assertEqual(k._queued_total(), 0)
            self.assertFalse(k.kill(b.id), "a dead proc can't be killed twice")
            await release(events, a)
            self.assertNotIn(b.id, started, "a killed queued proc must never run")

        asyncio.run(go())

    def test_kill_running_agent_frees_slot_for_queued(self):
        async def go():
            k = make_kernel(max_concurrent=1)
            started, events = rig(k)
            a = k.spawn("victim")
            await drain()
            b = k.spawn("waiting")
            self.assertTrue(k.kill(a.id))
            try:
                await a._task
            except asyncio.CancelledError:
                pass
            await drain()
            self.assertEqual(a.state, "killed")
            # the freed slot went to the queued proc (finally-pump path)
            self.assertEqual(b.state, "running")
            await release(events, b)
            return started, a, b

        started, a, b = asyncio.run(go())
        self.assertIn(b.id, started)

    def test_spawn_outside_event_loop_still_fails_cleanly(self):
        k = make_kernel()
        proc = k.spawn("no loop here")
        self.assertEqual(proc.state, "failed")
        self.assertIn("outside the event loop", proc.detail)


if __name__ == "__main__":
    unittest.main()
