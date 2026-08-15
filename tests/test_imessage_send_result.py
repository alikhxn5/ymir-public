"""A wedged Messages is a reportable state of the machine, not an exception.

Two things changed in ymir/transports/imessage.py and both are load-bearing for
the whole alerting stack:

1. `send_text` used to let `subprocess.TimeoutExpired` escape. Every caller
   either crashed on it or swallowed it, and either way the wedge left no row
   in the audit ledger, so "did the send work" had no honest answer after the
   fact. On 2026-08-05 at 02:24:39Z and 02:40:14Z that is exactly what happened
   and one of the two lost sends was the self-check alert warning him that the
   scheduler was failing. There is now `send_text_result`, which catches the
   timeout, audits it under its own result value "hung", and returns it.

2. `probe_send_path` asks whether the Apple Events path into Messages is
   healthy WITHOUT sending anything. That night `get name` answered instantly
   while `count services`, `get id of 1st service` and `get id of every
   service` all hung forever, and restarting imagent did not clear it. So the
   probe has to treat a hang as a first-class answer rather than an error to
   retry, and it must never report "unknown" as healthy.

Offline: subprocess is faked everywhere, audit rows are captured in a list,
nothing runs osascript, nothing is sent, and data/audit.sqlite3 is never
touched.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_imessage_send_result -v
"""

from __future__ import annotations

import subprocess
import unittest

from ymir.transports import imessage as im


class FakeProc:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class SendBase(unittest.TestCase):
    """Capture audit rows, and drive subprocess.run from the test."""

    def setUp(self):
        self.audit = []
        self._saved_audit = im.audit_emit
        im.audit_emit = lambda **kw: self.audit.append(kw)
        self._saved_run = im.subprocess.run

    def tearDown(self):
        im.audit_emit = self._saved_audit
        im.subprocess.run = self._saved_run

    def set_run(self, fn):
        im.subprocess.run = fn

    def audit_results(self):
        return [row.get("result") for row in self.audit]


# --------------------------------------------------------------------------- #
# send_text_result: ok, failed, hung
# --------------------------------------------------------------------------- #

class SendTextResultTest(SendBase):
    def test_a_wedged_send_returns_hung_instead_of_raising(self):
        def wedged(*a, **kw):
            raise subprocess.TimeoutExpired(cmd="osascript", timeout=30)
        self.set_run(wedged)

        result = im.send_text_result("+15550000", "body", marker=False)
        self.assertEqual(result.status, im.SEND_HUNG)
        self.assertTrue(result.hung)
        self.assertFalse(result.ok)
        self.assertFalse(bool(result), "a hung send must be falsy")

    def test_a_wedged_send_is_audited_under_its_own_result(self):
        # A query for every bad send must be able to find it, and a query that
        # wants only outright failures must not be able to hide it.
        def wedged(*a, **kw):
            raise subprocess.TimeoutExpired(cmd="osascript", timeout=30)
        self.set_run(wedged)

        im.send_text_result("+15550000", "body", marker=False)
        self.assertEqual(self.audit_results(), [im.SEND_HUNG])
        self.assertEqual(self.audit[0]["args"]["error"], "TimeoutExpired")
        self.assertEqual(self.audit[0]["args"]["timeout_s"], im.SEND_TIMEOUT_S)

    def test_the_audit_row_never_carries_the_message_body(self):
        self.set_run(lambda *a, **kw: FakeProc(returncode=0))
        im.send_text_result("+15550000", "a secret looking string", marker=False)
        blob = repr(self.audit)
        self.assertNotIn("a secret looking string", blob)
        self.assertIn("sha256", blob)

    def test_a_nonzero_osascript_is_failed_and_not_hung(self):
        self.set_run(lambda *a, **kw: FakeProc(returncode=1, stderr="denied"))
        result = im.send_text_result("+15550000", "body", marker=False)
        self.assertEqual(result.status, im.SEND_FAILED)
        self.assertFalse(result.hung)
        self.assertFalse(bool(result))
        self.assertEqual(self.audit_results(), [im.SEND_FAILED])

    def test_a_clean_send_is_ok_and_truthy(self):
        self.set_run(lambda *a, **kw: FakeProc(returncode=0))
        result = im.send_text_result("+15550000", "body", marker=False)
        self.assertEqual(result.status, im.SEND_OK)
        self.assertTrue(bool(result))
        self.assertEqual(self.audit_results(), [im.SEND_OK])

    def test_a_broken_environment_still_raises(self):
        # OSError is a broken machine, not a send outcome. Swallowing it would
        # turn "osascript is missing" into "Messages is busy".
        def boom(*a, **kw):
            raise OSError("no such file: osascript")
        self.set_run(boom)
        with self.assertRaises(OSError):
            im.send_text_result("+15550000", "body", marker=False)
        self.assertEqual(self.audit_results(), [im.SEND_FAILED])

    def test_the_three_outcome_values_are_distinct(self):
        self.assertEqual(
            len({im.SEND_OK, im.SEND_FAILED, im.SEND_HUNG}), 3)


class SendTextBoolTest(SendBase):
    """The bool front door keeps its contract, and a wedge is now False."""

    def test_send_text_is_a_real_bool_on_all_three_outcomes(self):
        # The clean and failed rows are here rather than in tests of their own
        # on purpose: on their own they hold against the old code too. What is
        # new is that the third row returns at all instead of raising
        # TimeoutExpired into whatever was paging him.
        def wedged(*a, **kw):
            raise subprocess.TimeoutExpired(cmd="osascript", timeout=30)

        cases = [
            ("clean", lambda *a, **kw: FakeProc(returncode=0), True),
            ("failed", lambda *a, **kw: FakeProc(returncode=1, stderr="nope"), False),
            ("hung", wedged, False),
        ]
        for name, runner, want in cases:
            with self.subTest(outcome=name):
                self.set_run(runner)
                self.assertIs(
                    im.send_text("+15550000", "body", marker=False), want)


# --------------------------------------------------------------------------- #
# probe_send_path: sends nothing, and unknown is never a pass
# --------------------------------------------------------------------------- #

class ProbeSendPathTest(SendBase):
    def _runner(self, *, messages_running=True, osascript=None):
        """Fake subprocess.run for the pgrep + osascript pair."""
        def run(cmd, **kw):
            if cmd[0].endswith("pgrep"):
                return FakeProc(returncode=0 if messages_running else 1)
            if osascript is None:
                return FakeProc(returncode=0, stdout="E:me@example.com\n")
            return osascript(cmd, **kw)
        return run

    def test_a_healthy_service_query_passes(self):
        self.set_run(self._runner())
        r = im.probe_send_path()
        self.assertEqual(r.status, im.PROBE_PASS)
        self.assertTrue(bool(r))
        self.assertFalse(r.hung)

    def test_the_probe_sends_nothing(self):
        seen = []

        def run(cmd, **kw):
            seen.append(cmd)
            if cmd[0].endswith("pgrep"):
                return FakeProc(returncode=0)
            return FakeProc(returncode=0, stdout="E:me@example.com\n")
        self.set_run(run)
        im.probe_send_path()
        for cmd in seen:
            self.assertNotIn("send", " ".join(cmd).lower().split(),
                             "the probe must not send a message: %r" % (cmd,))

    def test_a_hung_service_query_is_a_failure_carrying_the_wedge_flag(self):
        # The exact 2026-08-05 signature: the enumeration never returns.
        def hang(cmd, **kw):
            raise subprocess.TimeoutExpired(cmd="osascript", timeout=10)
        self.set_run(self._runner(osascript=hang))
        r = im.probe_send_path(timeout=1)
        self.assertEqual(r.status, im.PROBE_FAIL)
        self.assertTrue(r.hung)
        self.assertFalse(bool(r))

    def test_messages_not_running_is_unknown_and_unknown_is_not_a_pass(self):
        # `tell application "Messages"` LAUNCHES the app, so a monitor must not
        # look. Not running is unknown, never a guess in either direction.
        self.set_run(self._runner(messages_running=False))
        r = im.probe_send_path()
        self.assertEqual(r.status, im.PROBE_UNKNOWN)
        self.assertFalse(bool(r), "unknown must never be truthy")
        self.assertFalse(r.passed)

    def test_an_unrunnable_osascript_is_unknown_not_a_failure(self):
        def boom(cmd, **kw):
            raise OSError("osascript is gone")
        self.set_run(self._runner(osascript=boom))
        r = im.probe_send_path()
        self.assertEqual(r.status, im.PROBE_UNKNOWN)
        self.assertFalse(bool(r))

    def test_a_nonzero_service_query_is_a_failure(self):
        self.set_run(self._runner(
            osascript=lambda cmd, **kw: FakeProc(returncode=1, stderr="denied")))
        r = im.probe_send_path()
        self.assertEqual(r.status, im.PROBE_FAIL)
        self.assertFalse(r.hung)

    def test_an_empty_service_id_is_a_failure_not_a_pass(self):
        self.set_run(self._runner(
            osascript=lambda cmd, **kw: FakeProc(returncode=0, stdout="  \n")))
        r = im.probe_send_path()
        self.assertEqual(r.status, im.PROBE_FAIL)

    def test_the_three_probe_values_are_distinct(self):
        self.assertEqual(
            len({im.PROBE_PASS, im.PROBE_FAIL, im.PROBE_UNKNOWN}), 3)


if __name__ == "__main__":
    unittest.main()
