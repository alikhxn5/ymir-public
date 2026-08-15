"""Tests for what counts as an approval answer, and what happens when nothing does.

The gate used to accept seven words. Everything else, including "ok", "sure",
"go ahead" and a thumbs up, fell through to the router as if it were a brand
new message: a 60 to 90 second model call, and then the pending action died on
its timeout wearing the same "Cancelled" the person would have seen if they had
actually refused. Three things are pinned here:

  * the VOCABULARY, as a table. Every accepted phrasing is listed with the
    answer it must produce, and so is every phrasing that must keep being
    rejected, because the rejection list is the real safety property: a false
    YES runs something nobody approved;
  * the CONSUMPTION rule. While an approval is open, a reply that parses as
    neither is answered on the spot and the approval keeps waiting. The routing
    call must not happen, and the message must not be stored as a turn;
  * the difference between EXPIRY and REFUSAL. A timeout says so in its own
    words; a real NO does not get that notice.

Fully offline: no model, no transports, no audit database (emit is stubbed).

Run:  cd ~/ymir && bash scripts/test.sh -q -k test_approval
"""

from __future__ import annotations

import asyncio
import unittest
from dataclasses import dataclass, field
from unittest import mock

from ymir import approval as approval_mod
from ymir.approval import Approvals, _classify, reprompt
from ymir.events import Message, Reply
from ymir.plugins.base import Context, Plugin
from ymir.router import Dispatcher

PROMPT = "Delete 12 files from the desktop?"


# --------------------------------------------------------------------------- #
# the vocabulary, as a table
# --------------------------------------------------------------------------- #

YES = [
    "yes", "Yes", "YES", "yes.", "yes!", "yes!!", "  yes  ",
    "y", "yeah", "yea", "yep", "yup", "ya",
    "ok", "Ok", "OK", "ok!", "okay", "Okay.",
    "sure", "sure thing",
    "approve", "approved", "confirm", "confirmed", "proceed", "affirmative",
    "do it", "do it!", "do that", "go ahead", "go for it", "send it",
    "ship it", "please do", "sounds good", "looks good", "lgtm",
    "let's do it", "lets do it",
    "yes please", "yes, please", "yes thanks", "yep do it", "yeah go ahead",
    "ok do it", "okay, do it", "ok go ahead",
    "👍", "👍🏿", "👍!", "yes 👍", "👍 do it", "👌", "✅",
]

NO = [
    "no", "No", "NO", "no.", "no!", "  no  ",
    "n", "nope", "nah", "naw", "negative",
    "cancel", "cancel it", "cancel that", "stop", "stop it", "abort",
    "deny", "denied",
    "don't", "dont", "do not",
    "never mind", "nevermind", "forget it", "hold off", "not now", "not yet",
    "skip it", "leave it",
    "no thanks", "no thank you",
    "ok cancel", "okay, no",
    "👎", "❌", "🚫", "👎 no", "no 👎",
]

# The list that matters most. Every one of these has to stay OUT of both
# patterns: some are questions, some are other work, some are near-misses that
# only look like an answer. Anything here that started matching YES would mean
# a message running an action the person never approved.
NEITHER = [
    "", "   ", "\n",
    "ok?", "yes?", "sure?", "why?", "why",
    "k", "kk", "maybe", "i guess", "later", "hold on",
    "yesterday", "y'all", "nothing", "november",
    "no idea", "no idea what that is", "not really",
    "yes but only the first one", "yeah I was asking about something else",
    "ok what about the other thing", "do it tomorrow",
    "stop the music", "cancel my subscription", "deny the request",
    "what does that do", "what happens if I say yes",
    "👀", "👍👎", "👍 but only the first one", "👍?",
]


class VocabularyTest(unittest.TestCase):
    def test_every_yes_phrasing_reads_as_yes(self):
        for phrase in YES:
            with self.subTest(phrase=phrase):
                self.assertIs(_classify(phrase), True)

    def test_every_no_phrasing_reads_as_no(self):
        for phrase in NO:
            with self.subTest(phrase=phrase):
                self.assertIs(_classify(phrase), False)

    def test_everything_else_is_not_an_answer(self):
        for phrase in NEITHER:
            with self.subTest(phrase=phrase):
                self.assertIsNone(_classify(phrase))

    def test_the_phrasings_the_old_gate_already_took_still_work(self):
        # The widening must be strictly additive: nothing that used to be an
        # answer may have become a non-answer.
        for phrase, expected in (("yes", True), ("y", True), ("yeah", True),
                                 ("yep", True), ("approve", True),
                                 ("confirm", True), ("do it", True),
                                 ("no", False), ("n", False), ("nope", False),
                                 ("cancel", False), ("stop", False),
                                 ("abort", False), ("deny", False)):
            with self.subTest(phrase=phrase):
                self.assertIs(_classify(phrase), expected)

    def test_a_question_mark_disqualifies_the_message(self):
        # "ok?" is him asking, not answering. The reprompt is the right answer
        # to a question; executing on it is not. The emoji path follows the
        # same rule, so the two halves of _classify cannot disagree.
        self.assertIsNone(_classify("ok?"))
        self.assertIsNone(_classify("yes?"))
        self.assertIsNone(_classify("👍?"))
        self.assertIs(_classify("ok"), True)
        self.assertIs(_classify("👍"), True)

    def test_the_single_letters_are_y_and_n_only(self):
        self.assertIs(_classify("y"), True)
        self.assertIs(_classify("n"), False)
        for letter in "abcdefghijklmopqrstuvwxz":
            with self.subTest(letter=letter):
                self.assertIsNone(_classify(letter))

    def test_a_thumb_in_each_direction_is_not_an_answer(self):
        self.assertIsNone(_classify("👍👎"))
        self.assertIsNone(_classify("👎👍"))

    def test_a_no_word_wins_over_a_yes_word_in_the_same_message(self):
        # Fail-safe: if anything ever satisfies both patterns it cancels.
        self.assertIs(_classify("ok, no"), False)
        self.assertIs(_classify("no, do it"), False)


# --------------------------------------------------------------------------- #
# resolve() and waiting_on() against a live ask()
# --------------------------------------------------------------------------- #

class LiveApprovalTest(unittest.TestCase):
    def setUp(self):
        patch = mock.patch.object(approval_mod, "emit", lambda **kw: 0)
        patch.start()
        self.addCleanup(patch.stop)

    @staticmethod
    def _run(coro):
        return asyncio.run(coro)

    def test_a_widened_yes_grants_the_action(self):
        sent = []

        async def scenario():
            ap = Approvals()

            async def notify(chat_id, reply):
                sent.append(reply.text)

            task = asyncio.ensure_future(ap.ask("c", PROMPT, notify, timeout=5))
            await asyncio.sleep(0)
            consumed = ap.resolve("c", "ok go ahead")
            return consumed, await task

        consumed, granted = self._run(scenario())
        self.assertTrue(consumed)
        self.assertTrue(granted)

    def test_a_widened_no_denies_the_action(self):
        async def scenario():
            ap = Approvals()

            async def notify(chat_id, reply):
                pass

            task = asyncio.ensure_future(ap.ask("c", PROMPT, notify, timeout=5))
            await asyncio.sleep(0)
            consumed = ap.resolve("c", "never mind")
            return consumed, await task

        consumed, granted = self._run(scenario())
        self.assertTrue(consumed)
        self.assertFalse(granted)

    def test_a_non_answer_is_not_consumed_and_leaves_the_approval_open(self):
        async def scenario():
            ap = Approvals()

            async def notify(chat_id, reply):
                pass

            task = asyncio.ensure_future(ap.ask("c", PROMPT, notify, timeout=5))
            await asyncio.sleep(0)
            consumed = ap.resolve("c", "what does that do")
            still_open = ap.waiting_on("c")
            ap.resolve("c", "yes")            # the real answer still lands
            return consumed, still_open, await task

        consumed, still_open, granted = self._run(scenario())
        self.assertFalse(consumed)
        self.assertEqual(still_open, PROMPT)
        self.assertTrue(granted)

    def test_waiting_on_is_empty_with_nothing_pending(self):
        ap = Approvals()
        self.assertEqual(ap.waiting_on("c"), "")

    def test_waiting_on_is_empty_once_the_answer_lands(self):
        async def scenario():
            ap = Approvals()

            async def notify(chat_id, reply):
                pass

            task = asyncio.ensure_future(ap.ask("c", PROMPT, notify, timeout=5))
            await asyncio.sleep(0)
            ap.resolve("c", "yes")
            after = ap.waiting_on("c")
            await task
            return after

        self.assertEqual(self._run(scenario()), "")

    def test_waiting_on_names_the_action_that_is_actually_waiting(self):
        # A second ask supersedes the first, so the reprompt has to quote the
        # SECOND prompt or it would ask about an action that no longer exists.
        async def scenario():
            ap = Approvals()

            async def notify(chat_id, reply):
                pass

            first = asyncio.ensure_future(ap.ask("c", "one?", notify, timeout=5))
            await asyncio.sleep(0)
            second = asyncio.ensure_future(ap.ask("c", "two?", notify, timeout=5))
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            waiting = ap.waiting_on("c")
            ap.resolve("c", "yes")
            await first
            await second
            return waiting

        self.assertEqual(self._run(scenario()), "two?")


# --------------------------------------------------------------------------- #
# expiry versus refusal
# --------------------------------------------------------------------------- #

class ExpiryTest(unittest.TestCase):
    def setUp(self):
        patch = mock.patch.object(approval_mod, "emit", lambda **kw: 0)
        patch.start()
        self.addCleanup(patch.stop)

    def _run_until_timeout(self):
        sent: list[str] = []

        async def scenario():
            ap = Approvals()

            async def notify(chat_id, reply):
                sent.append(reply.text)

            return await ap.ask("c", PROMPT, notify, timeout=0.01)

        granted = asyncio.run(scenario())
        return granted, sent

    def test_a_timeout_says_it_expired_and_names_the_action(self):
        granted, sent = self._run_until_timeout()
        self.assertFalse(granted)          # still a fail-safe NO
        self.assertEqual(len(sent), 2)     # the question, then the expiry
        self.assertIn(PROMPT, sent[1])
        self.assertIn("expire", sent[1].lower())
        self.assertIn("not a no", sent[1].lower())

    def test_an_explicit_no_gets_no_expiry_notice(self):
        # The whole point: the two outcomes must not read alike.
        sent: list[str] = []

        async def scenario():
            ap = Approvals()

            async def notify(chat_id, reply):
                sent.append(reply.text)

            task = asyncio.ensure_future(ap.ask("c", PROMPT, notify, timeout=5))
            await asyncio.sleep(0)
            ap.resolve("c", "no")
            return await task

        granted = asyncio.run(scenario())
        self.assertFalse(granted)
        self.assertEqual(len(sent), 1)     # the question only
        for text in sent:
            self.assertNotIn("expire", text.lower())

    def test_an_undeliverable_expiry_notice_still_denies(self):
        # A transport that raises must not turn the fail-safe NO into a crash.
        async def scenario():
            ap = Approvals()
            calls = []

            async def notify(chat_id, reply):
                calls.append(reply.text)
                if len(calls) > 1:
                    raise RuntimeError("transport down")

            return await ap.ask("c", PROMPT, notify, timeout=0.01)

        self.assertFalse(asyncio.run(scenario()))


# --------------------------------------------------------------------------- #
# the dispatcher: an unparsed reply is consumed, not routed
# --------------------------------------------------------------------------- #

class FakeBrain:
    cc = True
    usage = None

    def __init__(self):
        self.routed: list[str] = []

    async def route(self, text, attachments, catalog, history=None):
        self.routed.append(text)
        return {"intent": "probe", "params": {}}


class FakeTasks:
    def __init__(self):
        self.spawned = []

    def spawn(self, name, chat_id, coro, timeout=None):
        self.spawned.append(coro)
        return "t1"

    async def run_sync(self, fn, *args, **kwargs):
        return fn(*args, **kwargs)


class FakeMemory:
    def __init__(self):
        self.rows: list[tuple[str, str, str]] = []

    def add(self, chat_id, role, content, source=""):
        self.rows.append((chat_id, role, content))

    def history(self, chat_id, limit=20):
        return []


@dataclass
class FakeConfig:
    voice: object = None
    extras: dict = field(default_factory=dict)


class ProbePlugin(Plugin):
    name = "probe"
    intents = ("probe",)
    description = "answers anything that reaches it"

    def __init__(self):
        self.handled = 0

    async def handle(self, msg, params, ctx):
        self.handled += 1
        return Reply(text="routed")


class DispatcherConsumptionTest(unittest.TestCase):
    """A real Dispatcher with a real Approvals, one open approval, and a reply
    that answers neither way."""

    def setUp(self):
        patch = mock.patch.object(approval_mod, "emit", lambda **kw: 0)
        patch.start()
        self.addCleanup(patch.stop)
        self.approvals = Approvals()
        self.brain = FakeBrain()
        self.memory = FakeMemory()
        self.plugin = ProbePlugin()
        self.notified: list[str] = []

    def _ctx(self):
        async def notify(chat_id, reply):
            self.notified.append(reply.text)

        return Context(config=FakeConfig(), brain=self.brain,
                       memory=self.memory, tasks=FakeTasks(), notify=notify,
                       approvals=self.approvals,
                       extras={"skills": {"enabled": False}})

    def _dispatch_while_pending(self, text, attachments=(), timeout=5):
        """Open an approval, deliver one message through the real Dispatcher,
        and return (replies sent, whether the approval is still open)."""
        ctx = self._ctx()
        d = Dispatcher(ctx, [self.plugin])
        sent: list[Reply] = []

        async def send(reply):
            sent.append(reply)

        async def go():
            async def notify(chat_id, reply):
                self.notified.append(reply.text)

            task = asyncio.ensure_future(
                self.approvals.ask("c", PROMPT, notify, timeout=timeout))
            await asyncio.sleep(0)
            await d.handle(Message(chat_id="c", text=text, source="imessage",
                                   attachments=list(attachments)), send)
            for coro in ctx.tasks.spawned:
                await coro
            still_open = bool(self.approvals.waiting_on("c"))
            if still_open:
                self.approvals.resolve("c", "no")   # let the task finish
            return await task, still_open

        granted, still_open = asyncio.run(go())
        return sent, granted, still_open

    def test_an_unparsed_reply_is_answered_instead_of_routed(self):
        sent, _granted, still_open = self._dispatch_while_pending(
            "wait what does that delete")
        self.assertEqual(len(sent), 1)
        self.assertIn(PROMPT, sent[0].text)
        self.assertIn("yes or a no", sent[0].text)
        self.assertEqual(self.brain.routed, [])      # no 60-90s model call
        self.assertEqual(self.plugin.handled, 0)
        self.assertTrue(still_open)                  # the action still waits

    def test_the_consumed_message_is_not_stored_as_a_turn(self):
        # Same as a parsed answer: an answer to a question is not a new
        # conversation turn, and half a turn in memory reads as an ignored one.
        self._dispatch_while_pending("wait what does that delete")
        self.assertEqual(self.memory.rows, [])

    def test_a_parsed_answer_still_short_circuits_everything(self):
        sent, granted, still_open = self._dispatch_while_pending("ok do it")
        self.assertEqual(sent, [])
        self.assertTrue(granted)
        self.assertFalse(still_open)
        self.assertEqual(self.brain.routed, [])
        self.assertEqual(self.memory.rows, [])

    def test_a_widened_no_reaches_the_gate_through_the_dispatcher(self):
        sent, granted, still_open = self._dispatch_while_pending("nah")
        self.assertEqual(sent, [])
        self.assertFalse(granted)
        self.assertFalse(still_open)
        self.assertEqual(self.brain.routed, [])

    def test_an_attachment_still_takes_the_normal_path(self):
        # A voice note is untranscribed at this point, so its words are not
        # visible yet and swallowing it would lose the message entirely.
        sent, _granted, still_open = self._dispatch_while_pending(
            "", attachments=["/tmp/note.m4a"])
        self.assertEqual(self.brain.routed, [""])
        self.assertEqual(self.plugin.handled, 1)
        self.assertTrue(still_open)
        self.assertEqual([r.text for r in sent], ["routed"])

    def test_with_nothing_pending_an_ok_is_an_ordinary_message(self):
        # The widened vocabulary must only apply while a question is open.
        ctx = self._ctx()
        d = Dispatcher(ctx, [self.plugin])
        sent: list[Reply] = []

        async def send(reply):
            sent.append(reply)

        async def go():
            await d.handle(Message(chat_id="c", text="ok", source="imessage"),
                           send)
            for coro in ctx.tasks.spawned:
                await coro

        asyncio.run(go())
        self.assertEqual(self.brain.routed, ["ok"])
        self.assertEqual(self.plugin.handled, 1)
        self.assertEqual([r.text for r in sent], ["routed"])


class ReprompTextTest(unittest.TestCase):
    def test_it_states_the_action_and_asks_for_a_plain_answer(self):
        text = reprompt(PROMPT)
        self.assertIn(PROMPT, text)
        self.assertIn("YES", text)
        self.assertIn("NO", text)
        self.assertIn("Nothing has happened yet", text)

    def test_it_carries_no_python_detail(self):
        for token in ("Traceback", "Error", "__", "{"):
            self.assertNotIn(token, reprompt(PROMPT))


if __name__ == "__main__":
    unittest.main()


class UIPrefixTests(unittest.TestCase):
    """A UI that tags messages for routing must not make them unanswerable.

    webui/app.js sendControl() sends "mac: <text>" so the router hands the
    message to the device plugin. On 2026-08-13 that tag made every answer to
    a device approval parse as neither yes nor no, so the approval could only
    time out. Both directions are pinned here: a tagged NO was equally dead,
    which meant there was no way to cancel either.
    """

    def test_tagged_yes_and_no_both_resolve(self):
        for text in ("mac: YES", "mac: yes", "MAC: Yes", "mac:yes", "mac: ok"):
            self.assertIs(_classify(text), True, text)
        for text in ("mac: no", "mac: NO", "mac:no", "mac: cancel", "mac: stop"):
            self.assertIs(_classify(text), False, text)

    def test_untagged_behaviour_is_unchanged(self):
        self.assertIs(_classify("YES"), True)
        self.assertIs(_classify("no"), False)
        self.assertIsNone(_classify("open Notes, start a grocery list"))

    def test_prefix_strip_does_not_widen_yes(self):
        # Only the closed tag list is stripped. A general "drop everything
        # before a colon" rule would turn each of these into a bare YES.
        self.assertIsNone(_classify("delete everything: yes"))
        self.assertIsNone(_classify("ship it to prod: yes"))
        self.assertIsNone(_classify("mac: run"))

    def test_tagged_task_is_still_not_an_answer(self):
        self.assertIsNone(
            _classify("mac: open Notes, start a grocery list"))
