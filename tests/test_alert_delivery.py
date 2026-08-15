"""Layer 0: an alert that claims delivery must actually have been delivered.

The bug these tests exist to make impossible: between 2026-07-15 and
2026-08-04 the shell alerters called

    /usr/bin/osascript ... >/dev/null 2>&1

never looked at the exit status, logged "alert sent" unconditionally and wrote
a six hour debounce stamp. 205 sends were logged. chat.db holds zero of them.
A denied send, a wedged Messages.app and a real delivery were indistinguishable
from the outside, and every one of them bought six hours of silence.

Every test below is built so that an implementation which discards the send
status FAILS it. That is the whole point. A test that a status-discarding
alerter can still pass proves nothing and is worse than no test, because it is
exactly the shape of evidence that made 205 undelivered pages look healthy for
three weeks.

Covered:
  * scripts/lib/notify.sh: the result word contract, delivered only on rc 0,
    hung on a TimeoutExpired and on the outer alarm, a failed exec is never
    read as a delivery, missing sender is failed and not a silent success
  * watchdog.sh: the debounce stamp is written ONLY on a confirmed delivery,
    is written in the "<epoch> delivered" form, and a failed or hung page
    leaves no stamp so the next run retries
  * watchdog.sh: the liveness stamp is written BEFORE the send, so a wedged
    Messages cannot make the watchdog look dead while it is stuck warning him
  * healthcheck.sh: same stamp discipline, plus the watchdog-suppression rule
    now requires proof of delivery instead of a bare timestamp
  * guest_health.sh: the stamp is written by --record-delivery only, the send
    result never moves the health verdict, and a missing verdict is unknown
  * no shell alerter reaches osascript directly any more

Nothing here sends a message, touches launchd, or uses the network. Sends go
through the scripts' own test seams (YMIR_NOTIFY_TEST_RESULT) or through a
stub sender named by YMIR_NOTIFY_SENDER.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_alert_delivery -v
"""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "scripts"
NOTIFY_SH = SCRIPTS / "lib" / "notify.sh"
WATCHDOG = SCRIPTS / "watchdog.sh"
HEALTHCHECK = SCRIPTS / "healthcheck.sh"
GUEST_HEALTH = SCRIPTS / "guest_health.sh"

# One line of bash: source the shared sender and call it, so the tests exercise
# the real file rather than a paraphrase of it. $0 is a placeholder, so the
# arguments start at $1. The checkout the helper is READ from and the root it
# is CALLED with are separate arguments, which is what lets a test point the
# call at a tree that has no .venv.
_SOURCE_AND_SEND = (
    '. "$1/scripts/lib/notify.sh" || exit 9; ymir_notify_send "$2" "$3" "$4"')


def write_exec(path: Path, body: str) -> Path:
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


class TempTree(unittest.TestCase):
    """A throwaway YMIR_DIR. Never the live checkout, never live data/."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="ymir-alert-test-"))
        (self.dir / "data").mkdir()
        self.write_config()
        self.touch_heartbeat()

    def write_config(self, *, chat_id="test-chat", guests_port=59991):
        cfg = {
            "web": {"enabled": False, "port": 59987, "token": "tok-test-abc"},
            "imessage": {"enabled": False, "chat_identifier": chat_id},
            "selfmonitor": {"enabled": True},
            # A port nothing listens on, so the guest surface probe is refused
            # instantly and locally. No network, no waiting.
            "guests": {"port": guests_port, "people": []},
        }
        (self.dir / "config.json").write_text(json.dumps(cfg))

    def touch_heartbeat(self, age_s: float = 0.0):
        hb = self.dir / ".heartbeat"
        hb.touch()
        if age_s:
            t = time.time() - age_s
            os.utime(hb, (t, t))

    # ---------------------------------------------------------------- paths
    #
    # The debounce stamps carry a .test suffix because every run below is in a
    # script's own test mode, and test mode deliberately moves the stamp aside.
    # YMIR_WATCHDOG_TEST / YMIR_HEALTHCHECK_TEST / YMIR_GUEST_TEST are all
    # documented as "echo instead of send", and they used to write the LIVE
    # stamp anyway, so one documented test run on the Studio bought hours of
    # real silence for a page that only ever reached a terminal. The stamps are
    # still written, read and cleared exactly as in production, under names
    # production never reads, so the discipline below is unchanged.

    @property
    def wd_stamp(self) -> Path:
        return self.dir / "data" / ".watchdog-alert.test"

    @property
    def liveness(self) -> Path:
        return self.dir / "data" / ".watchdog-liveness"

    @property
    def hc_stamp(self) -> Path:
        return self.dir / "data" / ".healthcheck-alert.test"

    @property
    def guest_stamp(self) -> Path:
        return self.dir / "data" / ".guest_health.alert.test"

    # ---------------------------------------------------------------- stubs

    def stub_sender(self, body: str, name: str = "stub-sender") -> Path:
        """A stand-in for the venv python sender, honouring its exit contract."""
        return write_exec(self.dir / name, body)

    # ------------------------------------------------------------------ run

    def run_watchdog(self, *, notify_result="delivered", extra_env=None):
        env = {
            **os.environ,
            "YMIR_DIR": str(self.dir),
            "YMIR_WATCHDOG_TEST": "1",
            "YMIR_NOTIFY_TEST_RESULT": notify_result,
        }
        env.update(extra_env or {})
        return subprocess.run(["/bin/bash", str(WATCHDOG)],
                              capture_output=True, text=True, timeout=90, env=env)

    def run_healthcheck(self, *args, notify_result="delivered", extra_env=None):
        env = {
            **os.environ,
            "YMIR_DIR": str(self.dir),
            "YMIR_HC_OFFLINE": "1",
            "YMIR_HC_SKIP_LAUNCHD": "1",
            "YMIR_HEALTHCHECK_TEST": "1",
            "YMIR_NOTIFY_TEST_RESULT": notify_result,
        }
        env.update(extra_env or {})
        return subprocess.run(["/bin/bash", str(HEALTHCHECK), *args],
                              capture_output=True, text=True, timeout=90, env=env)

    def run_guest_health(self, *args, notify_result="delivered", extra_env=None):
        env = {
            **os.environ,
            "YMIR_DIR": str(self.dir),
            "YMIR_GUEST_TEST": "1",
            "YMIR_NOTIFY_TEST_RESULT": notify_result,
        }
        env.update(extra_env or {})
        return subprocess.run(["/bin/bash", str(GUEST_HEALTH), *args],
                              capture_output=True, text=True, timeout=90, env=env)


# --------------------------------------------------------------------------- #
# scripts/lib/notify.sh: the result word contract
# --------------------------------------------------------------------------- #

class NotifyContractTest(TempTree):
    def send(self, *, sender=None, target="test-chat", body="hello",
             root=None, timeout_s=None, env=None):
        e = {**os.environ}
        e.pop("YMIR_NOTIFY_SENDER", None)
        if sender is not None:
            e["YMIR_NOTIFY_SENDER"] = str(sender)
        if timeout_s is not None:
            e["YMIR_NOTIFY_TIMEOUT_S"] = str(timeout_s)
        e.update(env or {})
        proc = subprocess.run(
            ["/bin/bash", "-c", _SOURCE_AND_SEND, "notify",
             str(REPO), str(root or REPO), target, body],
            capture_output=True, text=True, timeout=120, env=e)
        lines = (proc.stdout or "").strip().splitlines()
        return proc, (lines[-1].strip() if lines else "")

    def test_delivered_only_when_the_sender_exits_zero(self):
        sender = self.stub_sender("#!/bin/bash\nexit 0\n")
        proc, word = self.send(sender=sender)
        self.assertEqual(word, "delivered")
        self.assertEqual(proc.returncode, 0)

    def test_a_sender_that_fails_is_never_reported_delivered(self):
        # THE test. An alerter that discards this exit status reports success
        # here, and that is the 205-to-0 bug in one line.
        sender = self.stub_sender("#!/bin/bash\nexit 1\n")
        proc, word = self.send(sender=sender)
        self.assertEqual(word, "failed")
        self.assertNotEqual(proc.returncode, 0,
                            "a failed send must return non-zero to its caller")

    def test_timeout_expired_from_the_sender_is_hung_not_failed(self):
        # exit 3 is send_text raising subprocess.TimeoutExpired: Messages
        # accepted the Apple Event and never came back. The message may or may
        # not have gone out and we do not know which, so it is its own state.
        sender = self.stub_sender("#!/bin/bash\nexit 3\n")
        proc, word = self.send(sender=sender)
        self.assertEqual(word, "hung")
        self.assertNotEqual(proc.returncode, 0)

    def test_a_sender_that_never_returns_is_killed_and_reported_hung(self):
        # The condition observed on the Studio on 2026-08-04: Messages' service
        # enumeration blocks forever. The outer bound has to hold, and the
        # result has to be hung rather than an assumed delivery.
        # exec, so the alarm set before the first exec still owns the process
        # that ends up blocking. A forked child would outlive the alarm and
        # hold the pipes open, which is a property of this stub and not of the
        # bound under test.
        sender = self.stub_sender("#!/bin/bash\nexec /bin/sleep 60\n")
        started = time.time()
        proc, word = self.send(sender=sender, timeout_s=2)
        elapsed = time.time() - started
        self.assertEqual(word, "hung")
        self.assertNotEqual(proc.returncode, 0)
        self.assertLess(elapsed, 20, "the outer alarm did not bound the send")

    def test_a_sender_that_cannot_be_executed_is_not_a_delivery(self):
        # `exec @ARGV` in perl returns and leaves $? at 0 when exec fails, so a
        # bare exec would have reported a nonexistent binary as delivered.
        proc, word = self.send(sender=self.dir / "does-not-exist")
        self.assertEqual(word, "failed")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("exec failed", proc.stderr)

    def test_missing_venv_python_is_failed_and_says_so(self):
        # No fallback to /usr/bin/python3: the TCC Automation grant is pinned
        # to the venv interpreter, so another python fails in a way that looks
        # like a Messages fault.
        proc, word = self.send(root=self.dir)
        self.assertEqual(word, "failed")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn(".venv/bin/python", proc.stderr)

    def test_empty_target_is_failed_and_nothing_is_attempted(self):
        marker = self.dir / "sender-ran"
        sender = self.stub_sender(
            "#!/bin/bash\ntouch %s\nexit 0\n" % marker)
        proc, word = self.send(sender=sender, target="")
        self.assertEqual(word, "failed")
        self.assertNotEqual(proc.returncode, 0)
        self.assertFalse(marker.exists(), "nothing may be sent without a target")

    def test_stdout_carries_the_result_word_and_nothing_else(self):
        # Callers read stdout to decide whether to stamp. A sender that chatters
        # must not be able to turn "failed" into something a caller misreads.
        sender = self.stub_sender(
            "#!/bin/bash\necho 'delivered'\necho 'noise' >&2\nexit 1\n")
        proc, _word = self.send(sender=sender)
        self.assertEqual((proc.stdout or "").strip(), "failed")

    def test_the_body_reaches_the_sender_intact(self):
        out = self.dir / "captured"
        sender = self.stub_sender(
            "#!/bin/bash\nprintf '%%s' \"$2\" > %s\nexit 0\n" % out)
        body = "line one\nline two 'quoted' \"double\" ⚠️ $(whoami) `id`"
        proc, word = self.send(sender=sender, body=body)
        self.assertEqual(word, "delivered")
        self.assertEqual(out.read_text(), body)

    def test_simulate_reports_the_requested_result(self):
        for want, expect_rc_zero in (("delivered", True), ("failed", False),
                                     ("hung", False)):
            with self.subTest(result=want):
                proc = subprocess.run(
                    ["/bin/bash", "-c",
                     '. "$1/scripts/lib/notify.sh" || exit 9; ymir_notify_simulate',
                     "notify", str(REPO)],
                    capture_output=True, text=True, timeout=30,
                    env={**os.environ, "YMIR_NOTIFY_TEST_RESULT": want})
                self.assertEqual((proc.stdout or "").strip(), want)
                self.assertEqual(proc.returncode == 0, expect_rc_zero)


# --------------------------------------------------------------------------- #
# watchdog.sh: stamp only on a confirmed delivery
# --------------------------------------------------------------------------- #

class WatchdogStampDisciplineTest(TempTree):
    def setUp(self):
        super().setUp()
        self.touch_heartbeat(age_s=3600)   # guarantees a problem to alert on

    def test_delivered_alert_writes_a_stamp_that_records_the_delivery(self):
        r = self.run_watchdog(notify_result="delivered")
        self.assertIn("alert delivered:", r.stdout)
        self.assertTrue(self.wd_stamp.exists())
        fields = self.wd_stamp.read_text().split()
        self.assertTrue(fields[0].isdigit(), self.wd_stamp.read_text())
        self.assertEqual(fields[1], "delivered",
                         "the stamp must record delivery, not merely a time")

    def test_failed_alert_writes_no_stamp(self):
        # An alerter that discards the send status writes the stamp here and
        # goes quiet for the next six hours over a page he never saw.
        r = self.run_watchdog(notify_result="failed")
        self.assertFalse(self.wd_stamp.exists(),
                         "a failed page must not buy any silence")
        self.assertIn("alert FAILED to send (failed)", r.stdout)
        self.assertIn("will retry next run", r.stdout)

    def test_hung_alert_writes_no_stamp(self):
        r = self.run_watchdog(notify_result="hung")
        self.assertFalse(self.wd_stamp.exists(),
                         "a hung send is an unknown and unknown is never a pass")
        self.assertIn("alert FAILED to send (hung)", r.stdout)

    def test_only_a_delivered_page_starts_the_debounce_window(self):
        # Both halves in one test on purpose. Asserting the debounce alone
        # would pass against the old script too, which debounced after every
        # attempt. The discriminating property is the pairing: a failed page
        # retries at once, a delivered one goes quiet.
        self.run_watchdog(notify_result="failed")
        retry = self.run_watchdog(notify_result="delivered")
        self.assertIn("alert delivered:", retry.stdout)
        self.assertNotIn("debounced", retry.stdout)

        quiet = self.run_watchdog(notify_result="delivered")
        self.assertIn("trouble but debounced", quiet.stdout)

    def test_failed_recovery_keeps_the_stamp_so_the_all_clear_is_retried(self):
        self.touch_heartbeat(age_s=0)      # healthy again
        self.wd_stamp.write_text("%d delivered\n" % (int(time.time()) - 600))
        r = self.run_watchdog(notify_result="failed")
        self.assertIn("recovery notice FAILED to send (failed)", r.stdout)
        self.assertTrue(self.wd_stamp.exists(),
                        "an undelivered all clear must not close the outage")

    def test_delivered_recovery_clears_the_stamp(self):
        self.touch_heartbeat(age_s=0)
        self.wd_stamp.write_text("%d delivered\n" % (int(time.time()) - 600))
        r = self.run_watchdog(notify_result="delivered")
        self.assertIn("recovery notice delivered", r.stdout)
        self.assertFalse(self.wd_stamp.exists())


class WatchdogLivenessBeforeSendTest(unittest.TestCase):
    """The dead-man stamp must be written before the send is attempted.

    watchdog.sh used to call stamp_liveness only after an unbounded osascript
    (lines 305 and 330 of the old file, both below the send). A wedged Messages
    therefore froze the watchdog inside its own alert, the liveness stamp went
    stale, and selfmonitor read it as "the watchdog is dead" while the watchdog
    was in fact stuck trying to warn him.

    This is a source-order check rather than a behavioural one, deliberately.
    Observing the order needs a real sender to run, and watchdog.sh only takes
    its real sending path outside YMIR_WATCHDOG_TEST, where it also calls
    `launchctl kickstart` and `launchctl bootstrap` on com.adept.ymir. A test
    that can restart the production daemon is not a test worth having. The
    equivalent property IS covered behaviourally on the python side, in
    tests.test_studio_watch.DeadManStampTest, where the sender is injectable.
    """

    @staticmethod
    def _call_lines(text, name):
        """Line numbers where `name` is CALLED, skipping its definition."""
        word = re.compile(r"\b%s\b" % re.escape(name))
        hits = []
        for n, line in enumerate(text.splitlines(), 1):
            stripped = line.strip()
            if stripped.startswith("#") or not stripped:
                continue
            if stripped.startswith(name + "()"):
                continue                     # the function definition itself
            if word.search(stripped):
                hits.append(n)
        return hits

    def test_stamp_liveness_runs_before_every_send(self):
        text = WATCHDOG.read_text()
        stamps = self._call_lines(text, "stamp_liveness")
        sends = self._call_lines(text, "send_alert")
        self.assertTrue(stamps, "watchdog.sh no longer stamps liveness at all")
        self.assertTrue(sends, "watchdog.sh no longer sends alerts at all")
        self.assertLess(
            max(stamps), min(sends),
            "liveness is stamped at line(s) %s, after the first send at line "
            "%d. A send that hangs then makes the watchdog look dead while it "
            "is stuck warning him." % (stamps, min(sends)))


# --------------------------------------------------------------------------- #
# healthcheck.sh: same rule, plus honest suppression
# --------------------------------------------------------------------------- #

class HealthcheckStampDisciplineTest(TempTree):
    def setUp(self):
        super().setUp()
        self.liveness.write_text("%d\n" % int(time.time()))

    def test_delivered_alert_stamps_with_proof_of_delivery(self):
        self.touch_heartbeat(age_s=600)
        r = self.run_healthcheck("--notify", notify_result="delivered")
        self.assertIn("notify: alert delivered", r.stdout)
        self.assertTrue(self.hc_stamp.exists())
        self.assertEqual(self.hc_stamp.read_text().split()[1], "delivered")

    def test_failed_alert_writes_no_stamp(self):
        self.touch_heartbeat(age_s=600)
        r = self.run_healthcheck("--notify", notify_result="failed")
        self.assertIn("notify: alert FAILED to send (failed)", r.stdout)
        self.assertFalse(self.hc_stamp.exists())

    def test_hung_alert_writes_no_stamp(self):
        self.touch_heartbeat(age_s=600)
        r = self.run_healthcheck("--notify", notify_result="hung")
        self.assertIn("notify: alert FAILED to send (hung)", r.stdout)
        self.assertFalse(self.hc_stamp.exists())

    def test_a_bare_epoch_watchdog_stamp_does_not_suppress_the_healthcheck(self):
        # The old rule deduped against an alerter that had never delivered
        # anything, so a silent watchdog silenced the healthcheck too. Freshness
        # alone is not proof; the stamp has to say it was delivered.
        self.touch_heartbeat(age_s=600)
        self.wd_stamp.write_text("%d\n" % (int(time.time()) - 120))
        r = self.run_healthcheck("--notify", notify_result="delivered")
        self.assertNotIn("notify: suppressed", r.stdout)
        self.assertIn("notify: alert delivered", r.stdout)

    def test_a_delivered_watchdog_stamp_does_suppress_the_healthcheck(self):
        self.touch_heartbeat(age_s=600)
        self.wd_stamp.write_text("%d delivered\n" % (int(time.time()) - 120))
        r = self.run_healthcheck("--notify", notify_result="delivered")
        self.assertIn("notify: suppressed", r.stdout)
        self.assertFalse(self.hc_stamp.exists())

    def test_failed_recovery_keeps_the_stamp(self):
        self.hc_stamp.write_text("%d delivered\n" % (int(time.time()) - 600))
        r = self.run_healthcheck("--notify", notify_result="failed")
        self.assertIn("notify: recovery FAILED to send (failed)", r.stdout)
        self.assertTrue(self.hc_stamp.exists())

    def test_delivered_recovery_clears_the_stamp(self):
        self.hc_stamp.write_text("%d delivered\n" % (int(time.time()) - 600))
        r = self.run_healthcheck("--notify", notify_result="delivered")
        self.assertIn("notify: recovery delivered", r.stdout)
        self.assertFalse(self.hc_stamp.exists())


# --------------------------------------------------------------------------- #
# guest_health.sh: the stamp follows the delivery, the exit code follows health
# --------------------------------------------------------------------------- #

class GuestHealthDeliveryTest(TempTree):
    def test_failed_alert_writes_no_debounce_stamp(self):
        # guest_health_check.py used to write the stamp at the moment it
        # emitted ALERT::, before the shell had even attempted the send.
        r = self.run_guest_health("--notify", notify_result="failed")
        self.assertIn("[TEST] would iMessage owner:", r.stdout)
        self.assertIn("alert FAILED to send (failed)", r.stderr)
        self.assertFalse(self.guest_stamp.exists(),
                         "an undelivered guest page must not buy six hours")

    def test_hung_alert_writes_no_debounce_stamp(self):
        r = self.run_guest_health("--notify", notify_result="hung")
        self.assertIn("alert FAILED to send (hung)", r.stderr)
        self.assertFalse(self.guest_stamp.exists())

    def test_delivered_alert_writes_the_stamp_with_proof(self):
        r = self.run_guest_health("--notify", notify_result="delivered")
        self.assertIn("alert delivered", r.stdout)
        self.assertTrue(self.guest_stamp.exists())
        self.assertEqual(self.guest_stamp.read_text().split()[1], "delivered")

    def test_the_send_result_never_moves_the_health_verdict(self):
        # The job used to end on a bare osascript, so osascript's status became
        # launchd's view of guest health and the job reported failure on exactly
        # the runs that had something to say.
        failed = self.run_guest_health("--notify", notify_result="failed")
        delivered = self.run_guest_health("--notify", notify_result="delivered")
        self.assertEqual(failed.returncode, delivered.returncode)
        self.assertEqual(failed.returncode, 1,
                         "the guest surface is down in this fixture, so 1")

    def test_a_checker_with_no_verdict_is_unknown_and_not_healthy(self):
        # HEALTH:: missing means the checker never reached a verdict. Unknown
        # is never a pass, so this must not exit 0.
        broken = write_exec(self.dir / "broken_check.py",
                            "#!/usr/bin/env python3\nprint('nothing useful')\n")
        env = {**os.environ, "YMIR_DIR": str(self.dir), "YMIR_GUEST_TEST": "1"}
        # Point the wrapper at a checker that emits no machine lines by copying
        # the wrapper next to it. The wrapper always loads guest_health_check.py
        # from its own directory, so the copy is how the stand-in is installed.
        sandbox = self.dir / "scripts"
        (sandbox / "lib").mkdir(parents=True)
        (sandbox / "guest_health.sh").write_text(GUEST_HEALTH.read_text())
        (sandbox / "lib" / "notify.sh").write_text(NOTIFY_SH.read_text())
        (sandbox / "guest_health_check.py").write_text(broken.read_text())
        r = subprocess.run(["/bin/bash", str(sandbox / "guest_health.sh"), "--notify"],
                           capture_output=True, text=True, timeout=60, env=env)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("UNKNOWN", r.stderr)


# --------------------------------------------------------------------------- #
# hung, through the program notify.sh actually runs in production
# --------------------------------------------------------------------------- #

#: A stand-in for ymir.transports.imessage, holding the two entry points and
#: the two contracts notify.sh's program depends on: send_text collapses every
#: bad outcome into a bool, send_text_result reports ok, failed or hung. It
#: sends nothing and writes no audit row, so this test never opens Messages.app
#: and never appends to data/audit.sqlite3. The real module has its own tests
#: in tests/test_imessage_send_result.py; what is under test HERE is the
#: program notify.sh embeds and the exit code it maps.
_FAKE_IMESSAGE = '''\
import os

SEND_OK = "ok"
SEND_FAILED = "failed"
SEND_HUNG = "hung"


class SendResult:
    def __init__(self, status, detail=""):
        self.status = status
        self.detail = detail

    @property
    def ok(self):
        return self.status == SEND_OK

    @property
    def hung(self):
        return self.status == SEND_HUNG

    def __bool__(self):
        return self.ok

    def __str__(self):
        return self.status


def send_text_result(target, body, marker=True):
    return SendResult(os.environ.get("YMIR_FAKE_SEND_STATUS", SEND_OK))


def send_text(target, body, marker=True):
    return send_text_result(target, body, marker=marker).ok
'''


class NotifyRealProgramTest(TempTree):
    """notify.sh must be able to report `hung` on the path production takes.

    NotifyContractTest drives hung through YMIR_NOTIFY_SENDER pointing at a
    stub that exits 3. That covers the exit-code table and nothing else. The
    program notify.sh really runs is the python embedded in
    `_YMIR_NOTIFY_PY_PROG`, and while that program called `send_text` there was
    no input on this machine that could make it exit 3: this branch stopped
    `send_text` raising TimeoutExpired, so a wedge came back as False, became
    SystemExit(1) and was classified `failed`. The outer 45s perl alarm could
    not fire either, because send_text's own 30s bound returned first. So the
    state the design calls "first-class, expected and reportable" was
    unreachable from every shell alerter, and the test that appeared to prove
    otherwise was exercising the stub.

    This drives the real embedded program instead, under a real interpreter,
    with `ymir.transports.imessage` replaced by a fake that reports a status on
    request. Nothing is sent. The three cases run through one fake, so a fix
    that hardcodes `hung` fails the other two.
    """

    def fake_root(self) -> Path:
        """A checkout notify.sh will accept: a venv python and a ymir package."""
        root = self.dir / "fake-root"
        (root / ".venv" / "bin").mkdir(parents=True)
        os.symlink(sys.executable, root / ".venv" / "bin" / "python")
        pkg = root / "ymir" / "transports"
        pkg.mkdir(parents=True)
        (root / "ymir" / "__init__.py").write_text("")
        (pkg / "__init__.py").write_text("")
        (pkg / "imessage.py").write_text(_FAKE_IMESSAGE)
        return root

    def send(self, status: str):
        """Run the real ymir_notify_send against the fake sender module."""
        root = self.fake_root()
        env = {**os.environ,
               "YMIR_FAKE_SEND_STATUS": status,
               # notify.sh cd's into the root, so cwd puts the fake package on
               # sys.path. PYTHONPATH is pinned as well so an inherited one
               # from the test runner cannot pull in the real module.
               "PYTHONPATH": str(root)}
        env.pop("YMIR_NOTIFY_SENDER", None)
        proc = subprocess.run(
            ["/bin/bash", "-c", _SOURCE_AND_SEND, "notify",
             str(REPO), str(root), "test-chat", "body"],
            capture_output=True, text=True, timeout=120, env=env)
        lines = (proc.stdout or "").strip().splitlines()
        return proc, (lines[-1].strip() if lines else "")

    def test_a_wedged_send_is_reported_hung(self):
        # THE one. A wedge misreported as `failed` reads as "Messages refused
        # it", which sends whoever is on the other end of the page looking for
        # the wrong fault.
        proc, word = self.send("hung")
        self.assertEqual(
            word, "hung",
            "notify.sh cannot report a wedge through its own program, so "
            "`hung` is unreachable from every shell alerter. stderr: %s"
            % proc.stderr.strip())
        self.assertNotEqual(proc.returncode, 0,
                            "a wedge is not a delivery and must return nonzero")

    def test_a_refused_send_is_still_reported_failed(self):
        proc, word = self.send("failed")
        self.assertEqual(word, "failed", proc.stderr)
        self.assertNotEqual(proc.returncode, 0)

    def test_a_real_send_is_still_reported_delivered(self):
        # The guard on the two above: this proves the fake module imports and
        # the program runs, so a `hung` result is the contract and not a
        # crashed interpreter being misread.
        proc, word = self.send("ok")
        self.assertEqual(word, "delivered", proc.stderr)
        self.assertEqual(proc.returncode, 0)


# --------------------------------------------------------------------------- #
# legacy bare-epoch stamps buy no silence anywhere
# --------------------------------------------------------------------------- #

class LegacyStampTest(TempTree):
    """A bare epoch is a timestamp. It is not proof that he was told.

    `.healthcheck-alert` and `.guest_health.alert` exist on the Studio right
    now in the old one-field format, written for pages that were never
    delivered. healthcheck.sh got the cross-script half of this right first
    (it refuses to let a bare-epoch WATCHDOG stamp suppress its own page), and
    then read its OWN stamp with a plain epoch comparison and no delivery
    check, while guest_health_check.py did `float(open(STAMP).read().split()[0])`.
    Both would have consumed the live legacy files on deploy and gone quiet for
    hours over problems he had never heard about, with Wilma locked out.

    Each rule is asserted as a pair. The suppression half alone would pass
    against the old code, which suppressed on any fresh stamp. The
    discriminating property is that the format decides.
    """

    def setUp(self):
        super().setUp()
        self.liveness.write_text("%d\n" % int(time.time()))

    def test_a_bare_epoch_healthcheck_stamp_does_not_debounce_its_own_alert(self):
        self.touch_heartbeat(age_s=600)
        self.hc_stamp.write_text("%d\n" % (int(time.time()) - 120))
        r = self.run_healthcheck("--notify", notify_result="delivered")
        self.assertNotIn(
            "notify: debounced", r.stdout,
            "a legacy stamp that records no delivery bought the full window "
            "of silence: %s" % r.stdout)
        self.assertIn("notify: alert delivered", r.stdout)

    def test_a_delivered_healthcheck_stamp_does_debounce_its_own_alert(self):
        self.touch_heartbeat(age_s=600)
        self.hc_stamp.write_text("%d delivered\n" % (int(time.time()) - 120))
        r = self.run_healthcheck("--notify", notify_result="delivered")
        self.assertIn("notify: debounced", r.stdout)

    def test_a_garbled_healthcheck_stamp_does_not_debounce_either(self):
        # Unknown is never a pass, and an unreadable stamp is unknown.
        self.touch_heartbeat(age_s=600)
        self.hc_stamp.write_text("not-a-timestamp\n")
        r = self.run_healthcheck("--notify", notify_result="delivered")
        self.assertIn("notify: alert delivered", r.stdout)

    def test_a_bare_epoch_guest_stamp_does_not_debounce_the_guest_alert(self):
        self.guest_stamp.write_text("%d\n" % (int(time.time()) - 120))
        r = self.run_guest_health("--notify", notify_result="delivered")
        self.assertNotIn(
            "alert debounced", r.stdout,
            "the legacy guest stamp silenced a page about a locked out "
            "guest: %s" % r.stdout)
        self.assertIn("[TEST] would iMessage owner:", r.stdout)

    def test_a_delivered_guest_stamp_does_debounce_the_guest_alert(self):
        self.guest_stamp.write_text("%d delivered\n" % (int(time.time()) - 120))
        r = self.run_guest_health("--notify", notify_result="delivered")
        self.assertIn("alert debounced", r.stdout)

    def test_the_legacy_guest_stamp_is_called_out_and_not_silently_ignored(self):
        # Ignoring it quietly would be a second silent behaviour on top of the
        # first. The run says which stamp it disbelieved and why.
        self.guest_stamp.write_text("%d\n" % (int(time.time()) - 120))
        r = self.run_guest_health("--notify", notify_result="delivered")
        self.assertIn("records no delivery", r.stdout, r.stdout)


# --------------------------------------------------------------------------- #
# the documented test mode leaves the live debounce stamps alone
# --------------------------------------------------------------------------- #

class TestModeTouchesNoLiveStampTest(TempTree):
    """Running the documented test mode must not buy six hours of real silence.

    Every one of these scripts documents an env var as "print the alert
    instead of sending it", and each one then simulated a delivery and wrote
    the LIVE debounce stamp. One documented test run on the Studio therefore
    silenced that alert path for its full window with nothing sent, and after
    Layer 0 the stamp asserts `delivered`, so healthcheck's suppression rule
    believes it.

    The stamps still have to be written somewhere, or every delivery-discipline
    test above would be testing nothing. The rule asserted here is narrower and
    is the one that matters on a live machine: the file production reads is
    never the file test mode writes.
    """

    LIVE = (".watchdog-alert", ".healthcheck-alert", ".guest_health.alert")

    def assert_no_live_stamp(self, where: str):
        for name in self.LIVE:
            path = self.dir / "data" / name
            self.assertFalse(
                path.exists(),
                "%s wrote the live stamp %s, so one documented test run goes "
                "quiet for the whole debounce window with nothing sent"
                % (where, name))

    def test_watchdog_test_mode_writes_no_live_stamp(self):
        self.touch_heartbeat(age_s=3600)
        r = self.run_watchdog(notify_result="delivered")
        self.assertIn("alert delivered:", r.stdout, "nothing was alerted on")
        self.assertTrue(self.wd_stamp.exists(),
                        "the stamp discipline must still be exercised")
        self.assert_no_live_stamp("watchdog.sh")

    def test_healthcheck_test_mode_writes_no_live_stamp(self):
        self.liveness.write_text("%d\n" % int(time.time()))
        self.touch_heartbeat(age_s=600)
        r = self.run_healthcheck("--notify", notify_result="delivered")
        self.assertIn("notify: alert delivered", r.stdout)
        self.assertTrue(self.hc_stamp.exists())
        self.assert_no_live_stamp("healthcheck.sh")

    def test_guest_health_test_mode_writes_no_live_stamp(self):
        r = self.run_guest_health("--notify", notify_result="delivered")
        self.assertIn("alert delivered", r.stdout)
        self.assertTrue(self.guest_stamp.exists())
        self.assert_no_live_stamp("guest_health.sh")

    def test_the_test_stamps_are_not_the_live_stamps(self):
        # Cheap, and it catches the one refactor that would quietly undo all
        # three: pointing the test path back at the production file.
        for prop in (self.wd_stamp, self.hc_stamp, self.guest_stamp):
            self.assertNotIn(prop.name, self.LIVE, prop.name)


# --------------------------------------------------------------------------- #
# Static guard: no alerter talks to osascript directly any more
# --------------------------------------------------------------------------- #

class NoDirectOsascriptTest(unittest.TestCase):
    """Every shell alerter routes through scripts/lib/notify.sh.

    Scoped to the alerters Layer 0 covers. scripts/selfupdate.sh still holds a
    direct osascript call and is deliberately outside this list rather than
    quietly exempted: it is recorded as remaining work, not as passing.
    """

    # Skipped when absent: the published tree is a curated subset
    # (scripts/public-exclude.txt) and a script that is not here cannot
    # invoke osascript. Discovered by running this suite inside the export.
    ALERTERS = ("watchdog.sh", "healthcheck.sh", "guest_health.sh",
                "offbox_watch.sh")

    def test_each_alerter_sources_the_shared_sender(self):
        for name in self.ALERTERS:
            if not (SCRIPTS / name).exists():
                continue
            with self.subTest(script=name):
                text = (SCRIPTS / name).read_text()
                self.assertIn("lib/notify.sh", text)
                self.assertTrue(
                    "ymir_notify_send" in text or "ymir_notify_simulate" in text,
                    "%s does not call the shared sender" % name)

    def test_no_alerter_invokes_osascript_itself(self):
        for name in self.ALERTERS:
            if not (SCRIPTS / name).exists():
                continue
            with self.subTest(script=name):
                for n, line in enumerate((SCRIPTS / name).read_text().splitlines(), 1):
                    stripped = line.strip()
                    if stripped.startswith("#"):
                        continue          # prose about the old bug is fine
                    self.assertNotIn(
                        "osascript", stripped,
                        "%s:%d still calls osascript directly" % (name, n))


if __name__ == "__main__":
    unittest.main()
