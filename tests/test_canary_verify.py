"""scripts/canary_verify.py: ask the receiving device, never the sender.

This is the one probe that would have caught the founding failure. Between
2026-07-15 and 2026-08-04 the shell alerters logged 205 sends and chat.db held
zero of them, and every check in that window asked the SENDER whether it had
sent. This asks the MacBook's own Messages database whether anything arrived,
which is the only version of the question with an honest answer.

Two ways to get it wrong, and both are load-bearing:

  * Searching only `message.text`. On this MacBook 44,639 rows carry a NULL
    text with a non-NULL attributedBody and 0 rows carry text with no blob. A
    text-only search is not a partial check, it is a check that misses the
    majority of messages and reports "no canary" on a working system. The
    headline test below plants a canary that exists ONLY in attributedBody.
  * Comparing formatted clock strings. The two machines read an hour apart on
    the wall clock (EDT against CDT) while their absolute clocks agree to
    within a second, so string comparison is wrong by exactly 3600 every time.

And the standing rule: pass, fail or unknown, and unknown is never a pass. A
chat.db that cannot be read is unknown, it alerts on its own text, and it
exits 4 rather than 0.

Offline: a synthetic chat.db in a temp directory, no Messages database is
opened, the sender is a fake, and nothing is sent.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_canary_verify -v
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


def load():
    """Import scripts/canary_verify.py by path. It is a CLI, not a package."""
    spec = importlib.util.spec_from_file_location("canary_verify", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


cv = load()


def apple_ns(unix_seconds: float) -> int:
    """A unix time as chat.db stores it: nanoseconds since 2001-01-01 UTC."""
    return int((unix_seconds - cv.APPLE_EPOCH) * cv.NS)


def blob_for(text: str) -> bytes:
    """A stand-in for an NSAttributedString typedstream.

    Only the property the reader relies on matters here: the body is present
    inside the blob as plain UTF-8, wrapped in binary noise that is not valid
    text, which is why the reader has to search bytes rather than decode.
    """
    return b"\x04\x0bstreamtyped\x81\xe8\x03\x84\x01@\x84\x84\x84" + \
        text.encode("utf-8") + b"\x86\x84\x02iI\x00"


class ChatDBBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="canary-verify-test-"))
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

    # ---------------------------------------------------------------- rows

    def insert(self, *, age_s=0.0, text=None, blob=None):
        landed = time.time() - age_s
        conn = sqlite3.connect(self.db)
        conn.execute("INSERT INTO message (date, text, attributedBody) "
                     "VALUES (?, ?, ?)",
                     (apple_ns(landed), text,
                      sqlite3.Binary(blob) if blob is not None else None))
        conn.commit()
        conn.close()
        return landed

    def canary_body(self, *, epoch=None, interval=None):
        body = "YMIR-CANARY %d" % int(epoch if epoch is not None else time.time())
        if interval:
            body += " i=%d" % interval
        return body

    def state(self):
        return json.loads(Path(cv.STATE).read_text())


# --------------------------------------------------------------------------- #
# the headline: a canary that lives only in attributedBody
# --------------------------------------------------------------------------- #

class AttributedBodyTest(ChatDBBase):
    def test_a_canary_only_in_attributed_body_is_found(self):
        # text IS NULL, which is how most rows in the real database look. A
        # text-only search reports "no canary" and pages on a healthy system.
        body = self.canary_body()
        self.insert(age_s=120, text=None, blob=blob_for(body))

        landed, interval = cv._newest_canary(time.time() - cv.LOOKBACK_S)
        self.assertIsNotNone(
            landed,
            "the canary is in attributedBody and was not found, so this "
            "check would miss the majority of real messages")
        self.assertIsNone(interval)

        verdict, detail, _facts = cv.decide()
        self.assertEqual(verdict, "pass", detail)

    def test_a_blob_only_canary_still_yields_its_interval(self):
        body = self.canary_body(interval=7200)
        self.insert(age_s=60, text=None, blob=blob_for(body))
        _landed, interval = cv._newest_canary(time.time() - cv.LOOKBACK_S)
        self.assertEqual(interval, 7200)

    def test_a_text_only_canary_is_found_too(self):
        self.insert(age_s=120, text=self.canary_body(), blob=None)
        verdict, detail, _facts = cv.decide()
        self.assertEqual(verdict, "pass", detail)

    def test_a_blob_that_does_not_carry_the_marker_is_not_a_canary(self):
        self.insert(age_s=60, text=None, blob=blob_for("hey are you around"))
        verdict, _detail, facts = cv.decide()
        self.assertNotEqual(verdict, "pass")
        self.assertTrue(facts["never_seen"],
                        "an ordinary message was counted as a canary")

    def test_a_utf16_spelling_in_the_blob_is_also_found(self):
        body = self.canary_body()
        self.insert(age_s=60, text=None, blob=b"\x00\x01" + body.encode("utf-16-le"))
        landed, _interval = cv._newest_canary(time.time() - cv.LOOKBACK_S)
        self.assertIsNotNone(landed)


# --------------------------------------------------------------------------- #
# freshness, in epochs
# --------------------------------------------------------------------------- #

class FreshnessTest(ChatDBBase):
    def test_a_canary_that_has_never_landed_is_unknown_and_not_a_failure(self):
        # studio_watch.py reads the same condition as unknown, for the same
        # reason: on a fresh install this loop has not started, and calling
        # that a delivery failure is crying wolf about a job nobody has loaded
        # yet. Unknown, never pass, and its own exit code.
        self.insert(age_s=60, text="an unrelated message")
        verdict, _detail, facts = cv.decide()
        self.assertEqual(verdict, "unknown")
        self.assertTrue(facts["never_seen"])
        self.assertNotEqual(cv._EXIT_FOR[verdict], cv.EXIT_PASS)

    def test_no_canary_after_one_was_confirmed_here_is_a_failure(self):
        # The other half, and the discriminating one. Once a canary has landed
        # on this device, silence is an outage and not an install in progress.
        self.insert(age_s=60, text="an unrelated message")
        verdict, detail, _facts = cv.decide(
            {"last_pass_at": time.time() - 4 * 3600})
        self.assertEqual(verdict, "fail")
        self.assertIn("not reaching this device", detail)

    def test_a_canary_older_than_the_window_is_a_failure(self):
        self.insert(age_s=cv.NO_CADENCE_MAX_AGE_S + 600,
                    text=None, blob=blob_for(self.canary_body()))
        verdict, detail, _facts = cv.decide()
        self.assertEqual(verdict, "fail")
        self.assertIn("window", detail)

    def test_the_no_cadence_window_sits_above_the_senders_own_interval(self):
        # A window under the send interval fails a healthy system for the gap
        # between the two on every cycle. The sender's default StartInterval is
        # 7200s (scripts/com.adept.ymir.canary.plist.template), so a bare 90
        # minute floor would have paged for 30 minutes out of every 2 hours.
        self.assertGreater(cv.NO_CADENCE_MAX_AGE_S, 7200)

    def test_the_senders_own_interval_widens_the_window(self):
        # A 2h sender against a bare 90m floor would report a failure for 30
        # minutes out of every 2 hours on a perfectly healthy system. The
        # sender states its real cadence and the window is sized from it.
        age = 100 * 60                       # older than 90m, younger than 2h15m
        self.assertGreater(age, cv.MIN_MAX_AGE_S)
        self.insert(age_s=age, text=None,
                    blob=blob_for(self.canary_body(interval=7200)))
        verdict, detail, facts = cv.decide()
        self.assertEqual(verdict, "pass", detail)
        self.assertEqual(facts["threshold_s"], 7200 + cv.GRACE_S)

    def test_the_floor_still_holds_when_the_sender_claims_a_tiny_interval(self):
        self.insert(age_s=60, text=None,
                    blob=blob_for(self.canary_body(interval=60)))
        _verdict, _detail, facts = cv.decide()
        self.assertEqual(facts["threshold_s"], cv.MIN_MAX_AGE_S,
                         "the 90 minute floor is a floor, not a suggestion")

    def test_the_verdict_does_not_move_with_the_local_timezone(self):
        # The two machines are an hour apart on the wall clock and agree to
        # within a second in absolute time. Anything comparing formatted
        # strings is wrong by exactly 3600 every run.
        self.insert(age_s=120, text=None, blob=blob_for(self.canary_body()))
        saved = os.environ.get("TZ")
        verdicts = []
        try:
            for zone in ("America/New_York", "America/Chicago", "UTC"):
                os.environ["TZ"] = zone
                time.tzset()
                verdicts.append(cv.decide()[0])
        finally:
            if saved is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = saved
            time.tzset()
        self.assertEqual(verdicts, ["pass", "pass", "pass"])

    def test_arrival_time_is_used_and_not_the_epoch_written_by_the_sender(self):
        # The body epoch says the Studio composed it seconds ago. The row says
        # it landed two days back. Trusting the body would turn a stuck queue
        # into a green light.
        self.insert(age_s=2 * 86400,
                    text=None, blob=blob_for(self.canary_body(epoch=time.time())))
        verdict, _detail, _facts = cv.decide()
        self.assertEqual(verdict, "fail")


# --------------------------------------------------------------------------- #
# unknown is never a pass
# --------------------------------------------------------------------------- #

class UnknownTest(ChatDBBase):
    def test_an_unreadable_chat_db_is_unknown_and_names_the_interpreter(self):
        # Over ssh this read returns "authorization denied" because an ssh
        # session has no Full Disk Access. That is not evidence of a delivery
        # failure and must never be reported as one, in either direction.
        def denied(_since):
            raise sqlite3.OperationalError("authorization denied")
        saved = cv._newest_canary
        cv._newest_canary = denied
        try:
            verdict, detail, _facts = cv.decide()
        finally:
            cv._newest_canary = saved
        self.assertEqual(verdict, "unknown")
        self.assertIn("Full Disk Access", detail)
        self.assertNotEqual(cv._EXIT_FOR[verdict], cv.EXIT_PASS)

    def test_a_missing_chat_db_is_unknown_not_a_failure(self):
        os.remove(self.db)
        verdict, detail, _facts = cv.decide()
        self.assertEqual(verdict, "unknown")
        self.assertIn("chat.db", detail)

    def test_unknown_has_its_own_exit_code(self):
        self.assertEqual(
            len({cv.EXIT_PASS, cv.EXIT_FAIL, cv.EXIT_UNKNOWN, cv.EXIT_ERROR}), 4)
        self.assertEqual(cv._EXIT_FOR["unknown"], cv.EXIT_UNKNOWN)
        self.assertNotEqual(cv.EXIT_UNKNOWN, cv.EXIT_PASS)


# --------------------------------------------------------------------------- #
# what a bad verdict actually does
# --------------------------------------------------------------------------- #

class AlertingTest(ChatDBBase):
    def setUp(self):
        super().setUp()
        # The state this script pages about: canaries used to land here and the
        # newest one is now well past the window. "None has ever landed" is a
        # different verdict on purpose (unknown, held quiet for NEVER_GRACE_S)
        # and FreshnessTest owns that case.
        self.insert(age_s=cv.NO_CADENCE_MAX_AGE_S + 3600, text=None,
                    blob=blob_for(self.canary_body()))

    def drive(self, send_result="delivered"):
        sent = []

        def fake_send(target, body):
            sent.append((target, body))
            return send_result

        saved = cv._send_alert
        cv._send_alert = fake_send
        prev_target = os.environ.get("YMIR_CANARY_TARGET")
        os.environ["YMIR_CANARY_TARGET"] = "test-chat"
        try:
            code = cv.main()
        finally:
            cv._send_alert = saved
            if prev_target is None:
                os.environ.pop("YMIR_CANARY_TARGET", None)
            else:
                os.environ["YMIR_CANARY_TARGET"] = prev_target
        return code, sent

    def test_a_failure_exits_three_alerts_and_leaves_a_loud_local_file(self):
        # The local file is the part that still works when the thing under
        # test is the ability to tell him anything at all.
        code, sent = self.drive()
        self.assertEqual(code, cv.EXIT_FAIL)
        self.assertEqual(len(sent), 1)
        self.assertIn("no delivery", sent[0][1])
        self.assertTrue(Path(cv.LOUD_FILE).exists())

    def test_a_delivered_alert_is_recorded_as_proven(self):
        _code, _sent = self.drive("delivered")
        st = self.state()
        self.assertTrue(st["last_alert_proved"])
        self.assertEqual(st["last_alert_status"], "delivered")

    def test_an_undelivered_alert_is_recorded_as_unproven(self):
        for result in ("failed", "hung", "unknown"):
            with self.subTest(result=result):
                self.setUp()
                _code, _sent = self.drive(result)
                st = self.state()
                self.assertFalse(
                    st["last_alert_proved"],
                    "an unproven page must not claim the long debounce window")
                self.assertEqual(st["last_alert_status"], result)

    def seed_state(self, **fields):
        os.makedirs(cv.DATA, exist_ok=True)
        Path(cv.STATE).write_text(json.dumps(
            {"format": cv.STATE_FORMAT, "verdict": "fail", **fields}))

    def test_an_unproven_page_retries_far_sooner_than_a_proven_one(self):
        # The rule that makes an undelivered page harmless: it takes a short
        # retry window instead of the long one, so a dead send path cannot buy
        # six hours of silence the way every existing alerter in this tree did.
        self.assertLess(cv.RETRY_EVERY_S, cv.ALERT_EVERY_S)
        stale = time.time() - (cv.RETRY_EVERY_S + 60)

        self.seed_state(last_alert_at=stale, last_alert_proved=False)
        _code, sent = self.drive("failed")
        self.assertEqual(len(sent), 1,
                         "an unproven page must retry inside the short window")

        self.seed_state(last_alert_at=stale, last_alert_proved=True)
        _code, sent = self.drive("failed")
        self.assertEqual(sent, [], "a proven page holds the long window")

    def test_a_recovery_clears_the_loud_file_and_is_never_debounced(self):
        self.drive("delivered")             # fails, alerts, writes the file
        self.assertTrue(Path(cv.LOUD_FILE).exists())

        self.insert(age_s=60, text=None, blob=blob_for(self.canary_body()))
        code, sent = self.drive("delivered")
        self.assertEqual(code, cv.EXIT_PASS)
        self.assertEqual(len(sent), 1, "the all clear is worth exactly one "
                                       "message and is never suppressed")
        self.assertIn("confirmed again", sent[0][1])
        self.assertFalse(Path(cv.LOUD_FILE).exists())

    def test_a_healthy_run_after_a_healthy_run_says_nothing(self):
        self.insert(age_s=60, text=None, blob=blob_for(self.canary_body()))
        code, sent = self.drive("delivered")
        self.assertEqual(code, cv.EXIT_PASS)
        self.assertEqual(sent, [])

    def test_an_unknown_verdict_alerts_on_its_own_text(self):
        os.remove(self.db)
        code, sent = self.drive("delivered")
        self.assertEqual(code, cv.EXIT_UNKNOWN)
        self.assertEqual(len(sent), 1)
        self.assertIn("cannot verify", sent[0][1])
        self.assertTrue(Path(cv.LOUD_FILE).exists())


# --------------------------------------------------------------------------- #
# the check must never read its own alarm as evidence
# --------------------------------------------------------------------------- #

class SelfPoisoningTest(ChatDBBase):
    """A previous alert is not a canary.

    This is the founding failure again, with chat.db in place of the log file.
    The failure alert carries the literal marker and is sent to +15550100,
    which is the owner's self chat, which is the exact chat this script then
    reads. So a matcher that only looks for the marker string finds its own
    alarm half an hour later and returns pass. From then on the check re-arms
    off its own last alarm and can never fail again. One true alarm blinds the
    only end to end proof in the system, permanently.

    What separates the two, without asking chat.db for metadata that a self
    chat cannot supply: a real canary is "YMIR-CANARY <epoch> i=<interval>"
    (scripts/canary_send.py:229), so the marker is always followed by a
    number. No alert body has one. Note that both machines send into the same
    self chat under the same Apple ID, so is_from_me is 1 on the genuine
    canary too and is useless as a filter here.

    These tests assert the outcome and not the mechanism: an alert body must
    not read as a canary, and a genuine canary must still read as one even
    when a fresher alert sits on top of it.
    """

    def alert_body(self):
        """The real page, captured from a real run against an empty chat.db.

        Taking it from the script rather than quoting it keeps this honest if
        the wording changes. The hardcoded bodies in the next test are the
        teeth: they hold even if the page stops naming the marker.
        """
        # Canaries used to land here and the newest is past the window, which
        # is the one state that raises the "no delivery" page.
        self.insert(age_s=cv.NO_CADENCE_MAX_AGE_S + 3600, text=None,
                    blob=blob_for(self.canary_body()))
        sent = []

        def fake_send(target, body):
            sent.append((target, body))
            return "delivered"

        saved = cv._send_alert
        cv._send_alert = fake_send
        prev = os.environ.get("YMIR_CANARY_TARGET")
        os.environ["YMIR_CANARY_TARGET"] = "test-chat"
        try:
            cv.main()
        finally:
            cv._send_alert = saved
            if prev is None:
                os.environ.pop("YMIR_CANARY_TARGET", None)
            else:
                os.environ["YMIR_CANARY_TARGET"] = prev
        self.assertTrue(sent, "an empty chat.db raised no page at all")
        return sent[0][1]

    def test_this_scripts_own_failure_alert_is_not_read_back_as_a_canary(self):
        body = self.alert_body()

        # That page lands in the very database this check reads, in both the
        # text column and the attributedBody blob, which is how Messages
        # actually stores it.
        self.insert(age_s=30, text=body, blob=blob_for(body))

        verdict, detail, facts = cv.decide()
        self.assertNotEqual(
            verdict, "pass",
            "the send path is still dead and the verdict went green on the "
            "strength of the alert about it: %s" % detail)
        self.assertGreater(
            facts["age_s"], 300,
            "the newest canary is reported as %ss old, which is this script's "
            "own alarm and not a delivery: %r" % (facts["age_s"], body))

    def test_the_marker_mentioned_without_an_epoch_is_never_a_canary(self):
        bodies = (
            # This script's own failure page.
            "⚠️ Ymir canary: no delivery. no YMIR-CANARY in this Mac's chat.db "
            "in the last 7d. The Studio's send path is not reaching this "
            "device. [canary.verify/fail]",
            # studio_watch probe 0.2 splices its evidence into the page body,
            # and that evidence quotes the marker too.
            "YMIR-WATCH studio\nP1 0.2 newest YMIR-CANARY is 3h old, limit 90m",
            # And the owner, or anyone, simply talking about it.
            "did the YMIR-CANARY job ever get installed on the studio",
        )
        for body in bodies:
            with self.subTest(body=body[:48]):
                self.setUp()
                self.insert(age_s=30, text=body, blob=blob_for(body))
                landed, _interval = cv._newest_canary(time.time() - cv.LOOKBACK_S)
                self.assertIsNone(
                    landed,
                    "a message that only mentions the marker was counted as a "
                    "delivered canary: %r" % body)

    def test_a_genuine_canary_under_a_fresher_alert_is_still_found(self):
        # The recovery case, and the reason the fix cannot be "reject any row
        # that mentions the marker". The send path comes back, a canary lands,
        # and the alert raised while it was down is STILL the newest matching
        # row for a while. The reader has to skip the alert and keep scanning.
        alert = ("⚠️ Ymir canary: no delivery. no YMIR-CANARY in this Mac's "
                 "chat.db in the last 7d. [canary.verify/fail]")
        self.insert(age_s=600, text=None,
                    blob=blob_for(self.canary_body(interval=7200)))
        self.insert(age_s=120, text=alert, blob=blob_for(alert))

        landed, _interval = cv._newest_canary(time.time() - cv.LOOKBACK_S)
        self.assertIsNotNone(
            landed, "the genuine canary underneath the alert was not found")
        verdict, detail, _facts = cv.decide()
        self.assertEqual(verdict, "pass", detail)


if __name__ == "__main__":
    unittest.main()
