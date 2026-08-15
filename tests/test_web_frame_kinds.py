"""Outbound web frames must say whether they END a request or merely update it.

Why this exists: every frame the web transport sent was stamped `type:"reply"`
— the "on it…" ack, an approval prompt pushed by `ctx.approvals.ask`, a
scheduler job's morning brief, and the plugin's actual answer, all identical on
the wire. The owner UI's CONTROL panel resolves a pending command by ARRIVAL
ORDER (one queued entry, shifted per `reply` frame), so a single "mac: …"
command burned its one slot on the approval prompt, burned a second on the ack,
and the real answer arrived with an empty queue and fell through to the main
chat log — which sits BEHIND the CONTROL overlay. Live on 2026-08-14: two
device commands ran to completion, both answers reached `memory.db` (rows 214
and 216) and the socket, and the owner saw nothing but "⏳ on it…".

The rule: only a frame that COMPLETES a request is `type:"reply"`. An ack is
`interim`, and anything delivered proactively (`push`) is a `notice`. The
client can then resolve on the terminal frame instead of guessing from order.

Run:  cd ~/ymir && bash scripts/test.sh tests.test_web_frame_kinds -v
"""

from __future__ import annotations

import asyncio
import unittest

from ymir.events import Reply
from ymir.router import Dispatcher
from ymir.transports.web import WebTransport


class _FrameOnly(WebTransport):
    """Only `_frame`/`_broadcast`/`push` are under test, so skip __init__ (it
    builds a FastAPI app, a limiter and a config). Nothing below touches any
    attribute those would have set except `_sockets`."""

    def __init__(self):  # noqa: D107 — see class docstring
        self._sockets = {}


class _Sock:
    def __init__(self):
        self.frames = []

    async def send_json(self, frame):
        self.frames.append(frame)


class FrameKindTest(unittest.TestCase):
    def setUp(self):
        self.t = _FrameOnly()
        self.sock = _Sock()
        self.t._sockets = {"web:s": {self.sock}}

    def test_a_plugin_answer_is_a_terminal_reply(self):
        frame = self.t._frame(Reply(text="done, 3 files moved"))
        self.assertEqual(frame["type"], "reply")

    def test_the_ack_is_interim_not_a_reply(self):
        # "⏳ on it…" does not complete anything. Sent as `reply` it consumed
        # the CONTROL panel's pending slot and orphaned the real answer.
        frame = self.t._frame(Reply(text="⏳ on it…", interim=True))
        self.assertEqual(
            frame["type"], "interim",
            "the ack still claims to be a terminal reply")

    def test_a_proactive_push_is_a_notice_not_a_reply(self):
        # ctx.approvals.ask and every scheduler job land here. None of them is
        # the answer to a command the user is waiting on.
        asyncio.run(self.t.push("web:s", Reply(text="⚠ Run this on your Mac?")))
        self.assertEqual(len(self.sock.frames), 1)
        self.assertEqual(
            self.sock.frames[0]["type"], "notice",
            "a pushed approval prompt is indistinguishable from an answer")
        # the text still has to arrive — a notice renders, it just never resolves
        self.assertIn("Run this on your Mac?", self.sock.frames[0]["text"])

    def test_the_live_sequence_yields_exactly_one_terminal_frame(self):
        # The 2026-08-14 failure, end to end: approval prompt, ack, answer.
        # Exactly one of the three may be terminal, or the client cannot tell
        # which one resolves the command.
        async def go():
            await self.t.push("web:s", Reply(text="⚠ Run this on your Mac?"))
            await self.t._broadcast("web:s", Reply(text="⏳ on it…", interim=True))
            await self.t._broadcast("web:s", Reply(text="the screen shows…"))

        asyncio.run(go())
        kinds = [f["type"] for f in self.sock.frames]
        self.assertEqual(kinds, ["notice", "interim", "reply"], kinds)
        self.assertEqual(kinds.count("reply"), 1)


class AckIsMarkedInterimTest(unittest.IsolatedAsyncioTestCase):
    """The router is what builds the ack, so the flag has to be set there —
    a correct `_frame` cannot help if the ack arrives unmarked."""

    async def test_late_ack_marks_every_frame_it_sends(self):
        sent = []

        async def send(reply):
            sent.append(reply)

        # ACK_AFTER_S is minutes-scale in production; drive the coroutine with
        # a patched sleep so the test does not wait for it.
        real_sleep = asyncio.sleep

        async def fast_sleep(_s):
            await real_sleep(0)

        import ymir.router as router_mod
        orig = router_mod.asyncio.sleep
        router_mod.asyncio.sleep = fast_sleep
        try:
            task = asyncio.get_running_loop().create_task(
                Dispatcher._late_ack(send))
            await real_sleep(0.05)
            task.cancel()
        finally:
            router_mod.asyncio.sleep = orig

        self.assertTrue(sent, "the ack never fired")
        for reply in sent:
            self.assertTrue(
                reply.interim,
                "ack %r is not marked interim, so the transport will send it "
                "as a terminal reply" % (reply.text,))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
