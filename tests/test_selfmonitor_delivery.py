"""selfmonitor must not record that it told him when the page never went out.

The bug: `_run_check` called `_save_state(state)` and only then
`await ctx.notify(...)`. `_reconcile` stamps `alerted_at` on every problem it
raises, and that stamp buys alert_cooldown_hours of silence. So a page whose
osascript raised TimeoutExpired thirty seconds later left the state file
claiming he had been told, and the problem went quiet for six hours.

Live proof it was not theoretical: selfmonitor_state.json carried
`"scheduler": {"fail_count": 2, "alerted_at": 1785897584.69}` and
`"err:scheduler": {"alerted_at": 1785897584.69}` for the 21:39:44 alert whose
send timed out at 21:40:14.

What the fix has to get right, and what these tests pin down:

  * nothing at all is persisted when the page does not go out. Withholding
    only `alerted_at` while saving the rest would be worse than the original
    bug, because `bad_count`, `fail_count` and `sentry_seen` baselines advance
    in that same write. Save them and the next run reads a delta of zero, the
    finding flips green, and the problem disappears with nobody told.
  * the next run therefore rebuilds the identical finding and pages again.
  * a page that cannot be delivered leaves external evidence on disk, because
    once `alerted_at` is no longer written there is nothing else to see from
    outside the process.
  * a `ctx.notify` that returns normally without sending anything is NOT a
    delivery. That is not hypothetical: notify resolves a chat_id to a
    transport and returns None when there is none to resolve to, so
    `cfg.imessage.enabled` being false silently drops the page. Proof of
    delivery is the audit row the sender writes after osascript returns 0.

Offline and deterministic: `_gather` is replaced with a fixed finding list, no
system probe runs, and notify is a fake that records, raises, or silently drops.
Every path constant is redirected into a temp directory, the audit store
included, so live data/ is never touched.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_selfmonitor_delivery -v
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from ymir import audit as ymir_audit
from ymir.events import Reply
from ymir.plugins import selfmonitor
from ymir.plugins.base import Context
from ymir.plugins.selfmonitor import Finding, SelfMonitorPlugin


def run(coro):
    return asyncio.run(coro)


class FakeTasks:
    async def run_sync(self, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    def list(self, limit=30):
        return []


class FakeIMessage:
    def __init__(self, chat_identifier):
        self.chat_identifier = chat_identifier
        self.enabled = False


class FakeConfig:
    def __init__(self, chat_identifier):
        self.imessage = FakeIMessage(chat_identifier)


class WedgedSend(RuntimeError):
    """Stands in for what ctx.notify raises when the send does not go out."""


class DeliveryBase(unittest.TestCase):
    """One red finding, one page, and full control over whether it lands."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="selfmon-delivery-"))
        self._saved_state = selfmonitor.STATE
        selfmonitor.STATE = self.tmp / "selfmonitor_state.json"

        # The audit log is where the proof of delivery lives, so it has to be a
        # throwaway file. Pointing the process-wide default at the temp dir also
        # keeps live data/audit.sqlite3 untouched.
        self._saved_audit = ymir_audit._default
        ymir_audit._default = ymir_audit.Audit(self.tmp / "audit.sqlite3")

        self._saved_gather = selfmonitor._gather
        self.findings = [Finding(
            key="scheduler",
            label="scheduler",
            ok=False,
            detail="2 job failure(s)",
            alert="⚠️ Ymir self-check: the scheduler has failed 2 job(s).",
            meta={"fail_count": 2},
        )]

        async def fake_gather(ctx, state):
            return list(self.findings)

        selfmonitor._gather = fake_gather
        self.plugin = SelfMonitorPlugin()

    def tearDown(self):
        selfmonitor.STATE = self._saved_state
        selfmonitor._gather = self._saved_gather
        ymir_audit._default = self._saved_audit

    # ------------------------------------------------------------------ ctx

    def make_ctx(self, *, chat_identifier="owner-chat", raises=None,
                 silent=False):
        """A ctx whose notify raises, sends for real, or silently does nothing.

        `silent=True` is not a contrived fixture. It is what the real
        `ctx.notify` does when `cfg.imessage.enabled` is false or the transport
        is missing from the registry: it resolves the chat_id to nothing,
        returns None, and raises nothing. The non-silent branch appends the
        audit row that `imessage.send_text_result` writes after osascript
        returns 0, because that row is the only evidence of a send this plugin
        can see from inside the process.
        """
        sent = []

        async def notify(chat_id, reply: Reply):
            if raises is not None:
                raise raises
            if silent:
                return
            ymir_audit.get_audit().append(
                actor="daemon", action="imessage.send_text", target=chat_id,
                args={"len": len(reply.text)}, result="ok")
            sent.append((chat_id, reply.text))

        ctx = Context(
            config=FakeConfig(chat_identifier),
            brain=None,
            memory=None,
            tasks=FakeTasks(),
            notify=notify,
            scheduler=None,
            extras={"selfmonitor": {"enabled": True}},
        )
        return ctx, sent

    # ---------------------------------------------------------------- paths

    @property
    def marker(self) -> Path:
        return selfmonitor._undelivered_path()

    def state_json(self):
        return json.loads(selfmonitor.STATE.read_text())

    def alerted_at(self, key="scheduler"):
        if not selfmonitor.STATE.exists():
            return None
        return self.state_json().get("checks", {}).get(key, {}).get("alerted_at")


# --------------------------------------------------------------------------- #
# the page did not go out
# --------------------------------------------------------------------------- #

class UndeliveredPageTest(DeliveryBase):
    def test_alerted_at_is_not_recorded_when_the_send_raises(self):
        ctx, sent = self.make_ctx(raises=WedgedSend("osascript timed out"))
        run(self.plugin._run_check(ctx))
        self.assertEqual(sent, [])
        self.assertIsNone(
            self.alerted_at(),
            "alerted_at was recorded for a page that never left the machine, "
            "which buys the cooldown's worth of silence over nothing")

    def test_nothing_at_all_is_persisted_when_the_send_raises(self):
        # Not just alerted_at. The counter baselines ride in the same write,
        # so a partial save makes the finding go green on the next run.
        ctx, _sent = self.make_ctx(raises=WedgedSend("osascript timed out"))
        run(self.plugin._run_check(ctx))
        self.assertFalse(
            selfmonitor.STATE.exists(),
            "state was persisted for an undelivered page: "
            + (selfmonitor.STATE.read_text() if selfmonitor.STATE.exists() else ""))

    def test_the_next_run_raises_the_same_alert_again(self):
        ctx, _ = self.make_ctx(raises=WedgedSend("osascript timed out"))
        run(self.plugin._run_check(ctx))

        ctx2, sent2 = self.make_ctx(raises=WedgedSend("osascript timed out"))
        run(self.plugin._run_check(ctx2))
        self.assertEqual(sent2, [], "the fixture still refuses delivery")

        ctx3, sent3 = self.make_ctx()          # the send works this time
        run(self.plugin._run_check(ctx3))
        self.assertEqual(len(sent3), 1,
                         "the alert must survive two failed attempts")
        self.assertIn("scheduler has failed", sent3[0][1])

        # And only now does the cooldown start. Asserting the quiet run on its
        # own would pass against the old code too, which went quiet after every
        # attempt. The discriminating property is the pairing.
        ctx4, sent4 = self.make_ctx()
        run(self.plugin._run_check(ctx4))
        self.assertEqual(sent4, [], "a delivered page opens the cooldown")

    def test_an_undelivered_page_leaves_evidence_on_disk(self):
        # Once alerted_at is no longer written, this marker is the only thing
        # outside the process that shows a page was raised and lost.
        ctx, _ = self.make_ctx(raises=WedgedSend("osascript timed out"))
        run(self.plugin._run_check(ctx))
        self.assertTrue(self.marker.exists(),
                        "no external evidence that the page failed")
        got = json.loads(self.marker.read_text())
        self.assertEqual(got["count"], 1)
        self.assertIn("WedgedSend", got["reason"])
        self.assertIn("scheduler", got["first_line"])

    def test_a_notify_that_silently_sends_nothing_is_not_a_delivery(self):
        # ctx.notify does NOT raise when there is no transport to route to.
        # cfg.imessage.enabled false, or the transport absent from the
        # registry, and it returns None having sent nothing. The plugin used to
        # read that quiet return as "osascript accepted the message", stamp
        # alerted_at, clear the undelivered marker and buy six hours of
        # cooldown for a page that was never attempted. That is the
        # 205-logged-zero-delivered bug through a different door.
        ctx, sent = self.make_ctx(silent=True)
        run(self.plugin._run_check(ctx))
        self.assertEqual(sent, [])
        self.assertIsNone(
            self.alerted_at(),
            "a page with no send behind it must not start the cooldown")
        self.assertFalse(selfmonitor.STATE.exists(),
                         "nothing may be persisted for an unconfirmed page")
        self.assertTrue(self.marker.exists(),
                        "an unconfirmed page must leave evidence on disk")
        self.assertIn("unconfirmed",
                      json.loads(self.marker.read_text())["reason"])

    def test_the_next_run_pages_again_after_a_silent_notify(self):
        ctx, _ = self.make_ctx(silent=True)
        run(self.plugin._run_check(ctx))

        ctx2, sent2 = self.make_ctx()        # the transport is back
        run(self.plugin._run_check(ctx2))
        self.assertEqual(len(sent2), 1,
                         "the finding must survive a silently dropped page")
        self.assertIsNotNone(self.alerted_at())

    def test_an_unrelated_send_does_not_count_as_this_page(self):
        # A send to somebody else, landing in the same window, is not proof
        # that HIS page went out.
        ymir_audit.get_audit().append(
            actor="daemon", action="imessage.send_text",
            target="someone-else", args={"len": 3}, result="ok")
        ctx, _sent = self.make_ctx(silent=True)
        run(self.plugin._run_check(ctx))
        self.assertIsNone(self.alerted_at())
        self.assertTrue(self.marker.exists())

    def test_a_failed_send_row_is_not_a_delivery(self):
        # The audit row exists but records result="failed". Only "ok" counts,
        # so a send osascript refused can never buy a cooldown.
        ctx, _sent = self.make_ctx(silent=True)

        async def notify(chat_id, reply: Reply):
            ymir_audit.get_audit().append(
                actor="daemon", action="imessage.send_text", target=chat_id,
                args={"len": len(reply.text)}, result="failed")

        ctx.notify = notify
        run(self.plugin._run_check(ctx))
        self.assertIsNone(self.alerted_at())
        self.assertFalse(selfmonitor.STATE.exists())

    def test_no_chat_identifier_records_nothing_and_leaves_the_marker(self):
        # Delivery was impossible, so it must not be recorded as done.
        ctx, sent = self.make_ctx(chat_identifier="")
        run(self.plugin._run_check(ctx))
        self.assertEqual(sent, [])
        self.assertIsNone(self.alerted_at())
        self.assertFalse(selfmonitor.STATE.exists())
        self.assertTrue(self.marker.exists())
        self.assertIn("chat_identifier", json.loads(self.marker.read_text())["reason"])


# --------------------------------------------------------------------------- #
# the page did go out
# --------------------------------------------------------------------------- #

class DeliveredPageTest(DeliveryBase):
    def test_a_delivered_page_records_alerted_at(self):
        ctx, sent = self.make_ctx()
        run(self.plugin._run_check(ctx))
        self.assertEqual(len(sent), 1)
        self.assertIsNotNone(self.alerted_at(),
                             "a delivered page must start the cooldown")
        self.assertFalse(self.marker.exists())

    def test_the_marker_is_cleared_once_a_run_has_nothing_outstanding(self):
        ctx, _ = self.make_ctx(raises=WedgedSend("osascript timed out"))
        run(self.plugin._run_check(ctx))
        self.assertTrue(self.marker.exists())

        self.findings = [Finding(key="scheduler", label="scheduler", ok=True,
                                 detail="no job failures")]
        ctx2, _sent2 = self.make_ctx()
        run(self.plugin._run_check(ctx2))
        self.assertFalse(self.marker.exists(),
                         "the marker must not outlive the problem it recorded")


# --------------------------------------------------------------------------- #
# source-order guard on the one line that carried the bug
# --------------------------------------------------------------------------- #

class SaveAfterNotifyTest(unittest.TestCase):
    @staticmethod
    def _controlling_statement(lines, i):
        """The statement whose block line `i` sits in.

        Nearest preceding line indented less than `i`, skipping blanks and
        comments. An earlier version of this test scanned a fixed six-line
        window for the string "if not messages", which meant a comment that
        merely mentioned the guard satisfied it, and which broke the moment
        the comment above the guarded save grew past six lines. Reading the
        real control flow is both stricter and stable.
        """
        indent = len(lines[i]) - len(lines[i].lstrip())
        for j in range(i - 1, -1, -1):
            ln = lines[j]
            stripped = ln.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if len(ln) - len(ln.lstrip()) < indent:
                return stripped
        return "<the function body itself, unguarded>"

    def test_run_check_saves_state_only_after_the_notify_call(self):
        import inspect
        src = inspect.getsource(SelfMonitorPlugin._run_check)
        lines = src.splitlines()
        notify_line = next(i for i, ln in enumerate(lines) if "ctx.notify(" in ln)
        saves = [i for i, ln in enumerate(lines)
                 if "_save_state(state)" in ln and not ln.strip().startswith("#")]
        self.assertTrue(saves, "_run_check no longer persists anything")
        self.assertTrue(any(i > notify_line for i in saves),
                        "nothing is persisted after the send is confirmed")
        for i in saves:
            if i < notify_line:
                # The only save allowed above the send is the one on the path
                # where there is nothing to send at all.
                guard = self._controlling_statement(lines, i)
                self.assertEqual(
                    guard, "if not messages:",
                    "state is saved before the send on relative line %d, under "
                    "%r. A save on any other pre-send path records a cooldown "
                    "for a page that never left the machine." % (i, guard))


if __name__ == "__main__":
    unittest.main()
