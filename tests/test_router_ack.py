"""The progress ack covers the ROUTING call, not just the handler.

Run:  cd ~/ymir && bash scripts/test.sh -q   (NOT a bare unittest discover)

WHY THIS EXISTS (2026-08-10)
----------------------------
`Dispatcher.handle` awaits `brain.route` before it does anything else, and on
the claude-code backend that call takes 60-90 seconds. The ack used to be
started inside `_invoke`, which only runs AFTER routing returns, so the slowest
part of every turn happened in total silence and the "⏳ on it…" arrived six
seconds into the FAST part. Measured against the live logs: 68% of routed
messages went to `chat`, meaning most turns were pure routing latency.

What is pinned here:
  * the ack fires while routing is still running, not after it;
  * every early return in handle() cancels it, so a user who gets an error
    never also gets a cheerful "on it…" about the thing that just failed;
  * a fast turn stays silent - the ack is a rescue, not a receipt;
  * the heartbeat repeats, because one ack followed by ten minutes of nothing
    reads exactly like a hang;
  * the repeat is capped, so a wedged handler cannot text forever.

Fully offline. No network, no `claude -p`. Time is compressed by monkeypatching
the module constants, so the suite stays fast.
"""

from __future__ import annotations

import asyncio
import pathlib
import tempfile
import unittest

from ymir import router as router_mod
from ymir.brain import BrainError
from ymir.events import Message, Reply
from ymir.memory import Memory
from ymir.plugins.base import Context, Plugin
from ymir.router import Dispatcher


class _SlowRouteBrain:
    """Routing takes a while. That is the whole point of the ack."""

    cc = True
    usage = None

    def __init__(self, delay: float, intent: str = "probe", boom: Exception = None):
        self.delay, self.intent, self.boom = delay, intent, boom

    async def route(self, text, attachments, catalog, history=None):
        await asyncio.sleep(self.delay)
        if self.boom:
            raise self.boom
        return {"intent": self.intent, "params": {}}


class _Tasks:
    def __init__(self):
        self.spawned = []

    def spawn(self, name, chat_id, coro, timeout=None):
        self.spawned.append(coro)


class _Cfg:
    class voice:
        enabled = False
        reply_in_kind = False

    class imessage:
        chat_identifier = "owner"


class _FastPlugin(Plugin):
    name = "probe"
    intents = ("probe",)
    description = "test probe"

    async def handle(self, msg, params, ctx):
        return Reply(text="done")


class AckCoversRouting(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.memory = Memory(path=pathlib.Path(self.tmpdir.name) / "memory.db")
        # Compress the clock so the suite stays fast.
        self._orig = (router_mod.ACK_AFTER_S, router_mod.ACK_REPEAT_S,
                      router_mod.ACK_REPEAT_MAX)
        router_mod.ACK_AFTER_S = 0.02
        router_mod.ACK_REPEAT_S = 0.02
        router_mod.ACK_REPEAT_MAX = 3
        self.addCleanup(self._restore)

    def _restore(self):
        (router_mod.ACK_AFTER_S, router_mod.ACK_REPEAT_S,
         router_mod.ACK_REPEAT_MAX) = self._orig

    def _run(self, brain, plugin=None, drain=True):
        async def notify(chat_id, reply):
            return None

        tasks = _Tasks()
        ctx = Context(config=_Cfg(), brain=brain, memory=self.memory,
                      tasks=tasks, notify=notify,
                      extras={"skills": {"enabled": False}})
        d = Dispatcher(ctx, [plugin or _FastPlugin()])
        sent: list[Reply] = []

        async def send(reply):
            sent.append(reply)

        async def go():
            await d.handle(Message(chat_id="owner", text="probe me",
                                   source="imessage"), send)
            if drain:
                for coro in tasks.spawned:
                    await coro
            else:
                for coro in tasks.spawned:
                    coro.close()

        asyncio.run(go())
        return [r.text for r in sent]

    def test_ack_fires_during_a_slow_route(self):
        """The bug: routing is slow and the ack used to start after it."""
        texts = self._run(_SlowRouteBrain(delay=0.15))
        self.assertIn("⏳ on it…", texts,
                      "no ack during a slow routing call - the ack is still "
                      "being started after route() returns")
        self.assertLess(texts.index("⏳ on it…"), texts.index("done"),
                        "the ack must arrive before the answer")

    def test_a_fast_turn_stays_silent(self):
        """The ack is a rescue, not a receipt."""
        texts = self._run(_SlowRouteBrain(delay=0.0))
        self.assertEqual(texts, ["done"])

    def test_routing_failure_cancels_the_ack(self):
        """A user who gets an error must not then get 'on it…' about it."""
        texts = self._run(_SlowRouteBrain(delay=0.15,
                                          boom=BrainError("provider down")),
                          drain=False)
        self.assertTrue(any(t.startswith("⚠️") for t in texts), texts)
        self.assertNotIn("⏳ on it…", [t for t in texts
                                       if t.startswith("⏳")][1:2] or [],
                         "an ack arrived after the error reply")
        # The ack may legitimately have fired BEFORE the failure; what must not
        # happen is one arriving after the error. Assert ordering instead.
        if "⏳ on it…" in texts:
            self.assertLess(texts.index("⏳ on it…"),
                            next(i for i, t in enumerate(texts)
                                 if t.startswith("⚠️")))

    def test_unknown_intent_with_no_chat_fallback_cancels_the_ack(self):
        texts = self._run(_SlowRouteBrain(delay=0.0, intent="nonexistent"),
                          drain=False)
        self.assertTrue(any("No handler" in t for t in texts), texts)
        self.assertNotIn("⏳ still working…", texts)

    def test_heartbeat_repeats_then_stops(self):
        """One ack then ten minutes of nothing reads as a hang; forever is spam."""

        class _Stall(Plugin):
            name = "stall"
            intents = ("probe",)
            description = "stalls"

            async def handle(self, msg, params, ctx):
                await asyncio.sleep(0.25)
                return Reply(text="done")

        texts = self._run(_SlowRouteBrain(delay=0.0), plugin=_Stall())
        beats = [t for t in texts if t == "⏳ still working…"]
        self.assertGreaterEqual(len(beats), 1, "no heartbeat during a long job")
        self.assertLessEqual(len(beats), router_mod.ACK_REPEAT_MAX,
                             "heartbeat exceeded its cap")


class AckConstants(unittest.TestCase):
    def test_repeat_is_much_longer_than_the_first_ack(self):
        """A heartbeat, not a countdown."""
        self.assertGreater(router_mod.ACK_REPEAT_S, router_mod.ACK_AFTER_S * 5)

    def test_repeat_is_capped(self):
        self.assertGreater(router_mod.ACK_REPEAT_MAX, 0)
        self.assertLess(router_mod.ACK_REPEAT_MAX, 100)


if __name__ == "__main__":
    unittest.main()
