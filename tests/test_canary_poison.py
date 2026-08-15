"""scripts/canary_verify.py: the check must never feed itself, and its window
must never sit under the send cadence.

tests/test_canary_verify.py owns the read path and the verdict table. This file
holds the three properties that live in main() and in the state file, plus one
independent regression on the poisoning case, because that one is the whole
reason this check exists and it is worth proving twice from two directions.

  * The alarm cannot re-arm the check. The alert goes to the same chat the
    check reads, so an alert body that carried the marker would land in chat.db
    and read back as a delivered canary on the next run. One true alarm would
    turn the light green forever, and the greener it looked the more broken it
    would be. Two independent rules stop it: a canary needs a parseable epoch,
    which prose never has, and nothing this script sends carries the marker at
    all. The test below drives the full loop: real outage, real page, the page
    lands, and the next run must still call it broken.
  * The cadence is remembered. A canary that states no interval is sized
    against the last interval one did state, and failing that against a window
    ABOVE the sender's own default. A window under the send interval fails a
    healthy system for the difference on every single cycle.
  * A loop that has not started is quiet. "No canary has ever landed here" is
    unknown, held without a page for NEVER_GRACE_S, because loading this job
    before the Studio's sender is a normal minute of a deploy. The run still
    exits 4 the whole time.
  * A page that did not deliver says so. Whether this Mac's venv python holds a
    Messages Automation grant is unverified, so a send that comes back anything
    other than delivered is named in the loud local file rather than assumed
    away.

Offline: synthetic chat.db files in temp directories, a fake sender, nothing is
sent and no real Messages database is opened.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_canary_poison -v
"""

from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "canary_verify.py"
SENDER = REPO / "scripts" / "canary_send.py"


def load(name, path):
    """Import a script by path. These are CLIs, not packages."""
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


cv = load("canary_verify", SCRIPT)
cs = load("canary_send", SENDER)


def blob_for(text: str) -> bytes:
    """Stand-in for an NSAttributedString typedstream carrying UTF-8 text."""
    return b"\x04\x0bstreamtyped\x81\xe8\x03\x84\x01@\x84\x84\x84" + \
        text.encode("utf-8") + b"\x86\x84\x02iI\x00"


def blob_utf16(text: str) -> bytes:
    """The same, spelled UTF-16LE, on an even byte offset like the real thing."""
    return b"\x04\x0b" + text.encode("utf-16-le") + b"\x86\x84"


class CanaryBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="canary-poison-test-"))
        self.db = self.tmp / "chat.db"
        conn = sqlite3.connect(self.db)
        conn.execute("CREATE TABLE message ("
                     "ROWID INTEGER PRIMARY KEY, date INTEGER, "
                     "text TEXT, attributedBody BLOB)")
        conn.commit()
        conn.close()

        self._saved = {name: getattr(cv, name) for name in
                       ("CHAT_DB", "STATE", "DATA", "LOUD_FILE")}
        cv.CHAT_DB = str(self.db)
        cv.DATA = str(self.tmp / "data")
        cv.STATE = str(self.tmp / "data" / "canary_verify_state.json")
        cv.LOUD_FILE = str(self.tmp / "YMIR-CANARY-ALERT.txt")

    def tearDown(self):
        for name, val in self._saved.items():
            setattr(cv, name, val)

    def insert(self, *, age_s=0.0, text=None, blob=None):
        landed = time.time() - age_s
        conn = sqlite3.connect(self.db)
        conn.execute("INSERT INTO message (date, text, attributedBody) "
                     "VALUES (?, ?, ?)",
                     (int((landed - cv.APPLE_EPOCH) * cv.NS), text,
                      sqlite3.Binary(blob) if blob is not None else None))
        conn.commit()
        conn.close()
        return landed

    def canary(self, *, epoch=None, interval=None):
        body = "YMIR-CANARY %d" % int(epoch if epoch is not None else time.time())
        if interval:
            body += " i=%d" % interval
        return body

    def seed_state(self, **fields):
        Path(cv.DATA).mkdir(parents=True, exist_ok=True)
        Path(cv.STATE).write_text(json.dumps(
            {"format": cv.STATE_FORMAT, "verdict": "pass", **fields}))

    def state(self):
        return json.loads(Path(cv.STATE).read_text())

    def drive(self, send_result="delivered"):
        """Run main() with the sender replaced. Returns (exit code, sent)."""
        sent = []

        def fake_send(target, body):
            sent.append((target, body))
            return send_result

        saved = cv._send_alert
        cv._send_alert = fake_send
        prev = os.environ.get("YMIR_CANARY_TARGET")
        os.environ["YMIR_CANARY_TARGET"] = "test-chat"
        try:
            code = cv.main()
        finally:
            cv._send_alert = saved
            if prev is None:
                os.environ.pop("YMIR_CANARY_TARGET", None)
            else:
                os.environ["YMIR_CANARY_TARGET"] = prev
        return code, sent


# --------------------------------------------------------------------------- #
# the alarm cannot re-arm the check
# --------------------------------------------------------------------------- #

class SelfPoisonLoopTest(CanaryBase):
    def test_the_alarm_it_sends_cannot_re_arm_it_on_the_next_run(self):
        # The full loop, end to end. A real outage, a real page, the page lands
        # in the same chat any delivered message lands in, and the next run
        # must still call the send path broken.
        self.seed_state(last_pass_at=time.time() - 20000)
        code, sent = self.drive("delivered")
        self.assertEqual(code, cv.EXIT_FAIL)
        self.assertEqual(len(sent), 1)
        body = sent[0][1]

        self.insert(age_s=1, text=body)
        self.insert(age_s=1, text=None, blob=blob_for(body))

        verdict, detail, _facts = cv.decide()
        self.assertEqual(
            verdict, "fail",
            "the check re-armed itself off its own alarm: %s" % detail)

    def test_nothing_this_script_sends_carries_the_marker(self):
        self.seed_state(last_pass_at=time.time() - 20000)
        _code, sent = self.drive("delivered")
        self.assertTrue(sent)
        for _target, body in sent:
            self.assertNotIn(
                cv.NEEDLE, body,
                "an outgoing alert carries the marker, which is the exact "
                "string this check searches for in the same chat")

    def test_the_sender_strips_a_marker_a_future_edit_puts_back(self):
        # Belt and braces, through the real sender path. Two independent rules
        # have to break before an alert can be read back as evidence.
        poisoned = ("canary trouble: YMIR-CANARY %d i=7200 went missing"
                    % int(time.time()))
        self.assertIsNotNone(cv._marker_from(poisoned),
                             "this fixture is meant to be a matching marker")

        seen = self.tmp / "sent-body.txt"
        stub = self.tmp / "stub-sender"
        stub.write_text('#!/bin/bash\nprintf "%%s" "$2" > "%s"\nexit 0\n' % seen)
        stub.chmod(0o755)

        prev = os.environ.get("YMIR_NOTIFY_SENDER")
        os.environ["YMIR_NOTIFY_SENDER"] = str(stub)
        try:
            result = cv._send_alert("test-chat", poisoned)
        finally:
            if prev is None:
                os.environ.pop("YMIR_NOTIFY_SENDER", None)
            else:
                os.environ["YMIR_NOTIFY_SENDER"] = prev

        self.assertEqual(result, "delivered")
        body = seen.read_text()
        self.assertNotIn(cv.NEEDLE, body)
        self.assertIsNone(cv._marker_from(body))


# --------------------------------------------------------------------------- #
# the two halves agree on what a canary looks like
# --------------------------------------------------------------------------- #

class MarkerContractTest(CanaryBase):
    """The sender and the verifier live on different machines and in different
    files. If they ever disagree about the marker, the Studio logs clean sends
    forever while the MacBook reports that nothing has ever arrived, which is
    the founding failure with the machines swapped. So the exact bytes one
    composes are handed to the other's matcher here.
    """

    def test_the_body_the_sender_composes_is_a_canary_to_the_verifier(self):
        epoch = int(time.time())
        body = cs.marker_body(epoch, 7200)
        got = cv._marker_from(body)
        self.assertIsNotNone(got, "the verifier does not recognise %r" % body)
        self.assertEqual(got, (epoch, 7200))

    def test_that_body_survives_the_trip_through_chat_db(self):
        # Text column, UTF-8 blob and UTF-16LE blob, which is every shape the
        # message can take by the time it is read back.
        body = cs.marker_body(int(time.time()), 7200)
        for kind, row in (("text", {"text": body}),
                          ("utf-8 blob", {"blob": blob_for(body)}),
                          ("utf-16 blob", {"blob": blob_utf16(body)})):
            with self.subTest(kind=kind):
                self.setUp()
                self.insert(age_s=120, **row)
                landed, interval = cv._newest_canary(time.time() - cv.LOOKBACK_S)
                self.assertIsNotNone(landed, "lost as %s" % kind)
                self.assertEqual(interval, 7200)

    def test_the_sender_refuses_to_send_a_marker_with_no_epoch(self):
        # A canary the verifier would ignore is worse than no canary: this side
        # would log a clean send while the other side reported that nothing has
        # ever arrived.
        self.assertIsNotNone(cs.MARKER_CONTRACT_RE.search(cs.marker_body(1785900000, 7200)))
        self.assertIsNone(cs.MARKER_CONTRACT_RE.search("YMIR-CANARY i=7200"))


# --------------------------------------------------------------------------- #
# the window is sized from evidence, never from a floor under the cadence
# --------------------------------------------------------------------------- #

class CadenceMemoryTest(CanaryBase):
    def test_a_utf16_blob_still_yields_its_cadence(self):
        # Matching the UTF-16 spelling and then decoding those same bytes as
        # UTF-8 can never produce the epoch, and a miss meant the fallback.
        self.insert(age_s=60, text=None, blob=blob_utf16(self.canary(interval=7200)))
        _landed, interval = cv._newest_canary(time.time() - cv.LOOKBACK_S)
        self.assertEqual(interval, 7200)
        _verdict, _detail, facts = cv.decide({})
        self.assertEqual(facts["threshold_s"], 7200 + cv.GRACE_S)

    def test_a_cadence_seen_once_is_remembered_for_a_canary_that_omits_it(self):
        # A 4h sender, and a canary that states nothing. Without the memory
        # this run would apply a window shorter than the interval and page
        # about a loop that is running exactly as configured.
        self.insert(age_s=3 * 3600, text=self.canary())
        verdict, detail, facts = cv.decide({"sender_interval_s": 14400})
        self.assertEqual(facts["threshold_s"], 14400 + cv.GRACE_S)
        self.assertEqual(facts["cadence_source"], "last cadence seen")
        self.assertEqual(verdict, "pass", detail)

    def test_a_stated_cadence_wins_over_the_remembered_one(self):
        self.insert(age_s=60, text=self.canary(interval=7200))
        _v, _d, facts = cv.decide({"sender_interval_s": 14400})
        self.assertEqual(facts["threshold_s"], 7200 + cv.GRACE_S)
        self.assertEqual(facts["cadence_source"], "stated by this canary")

    def test_the_cadence_is_carried_into_the_state_file(self):
        self.insert(age_s=60, text=self.canary(interval=7200))
        self.drive("delivered")
        self.assertEqual(self.state()["sender_interval_s"], 7200)


# --------------------------------------------------------------------------- #
# a loop that has not started is unknown, and quiet at first
# --------------------------------------------------------------------------- #

class InstallGraceTest(CanaryBase):
    def test_a_fresh_install_exits_unknown_without_paging(self):
        code, sent = self.drive("delivered")
        self.assertEqual(code, cv.EXIT_UNKNOWN, "unknown is never an exit 0")
        self.assertEqual(sent, [],
                         "a verifier loaded before its sender must not page")
        self.assertFalse(Path(cv.LOUD_FILE).exists())
        self.assertIsNotNone(self.state()["first_missing_at"])

    def test_it_pages_once_the_grace_has_run_out(self):
        self.seed_state(verdict="unknown",
                        first_missing_at=time.time() - (cv.NEVER_GRACE_S + 60))
        code, sent = self.drive("delivered")
        self.assertEqual(code, cv.EXIT_UNKNOWN)
        self.assertEqual(len(sent), 1)
        self.assertIn("cannot verify", sent[0][1])
        self.assertTrue(Path(cv.LOUD_FILE).exists())

    def test_the_grace_clock_clears_when_a_canary_finally_lands(self):
        self.drive("delivered")
        self.assertIsNotNone(self.state()["first_missing_at"])
        self.insert(age_s=60, text=self.canary(interval=7200))
        code, _sent = self.drive("delivered")
        self.assertEqual(code, cv.EXIT_PASS)
        self.assertIsNone(self.state()["first_missing_at"])


# --------------------------------------------------------------------------- #
# an undelivered page says so
# --------------------------------------------------------------------------- #

class UndeliveredPageTest(CanaryBase):
    def test_a_page_that_did_not_deliver_is_named_in_the_loud_file(self):
        # Whether this Mac's venv python holds a Messages Automation grant is
        # unverified. If it does not, every page from here fails and the loud
        # file is the only output of the run, so it has to say that.
        self.seed_state(last_pass_at=time.time() - 20000)
        code, sent = self.drive("failed")
        self.assertEqual(code, cv.EXIT_FAIL)
        self.assertEqual(len(sent), 1)
        text = Path(cv.LOUD_FILE).read_text()
        self.assertIn("send status: failed", text)
        self.assertIn("unverified", text)
        self.assertFalse(self.state()["last_alert_proved"],
                         "an unproven page must not take the long window")


if __name__ == "__main__":
    unittest.main()
