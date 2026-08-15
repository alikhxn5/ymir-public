"""The sender program notify.sh actually ships, driven against a fake transport.

Why this file exists. tests/test_alert_delivery.py proves the exit-code contract
with a stub named by YMIR_NOTIFY_SENDER, and a stub that exits 3 proves the
classification is wired up. It proves nothing about whether production can ever
produce a 3, and it could not: the embedded python read `send_text`, whose bool
return collapses a wedge into False, which classifies as failed. The 45s outer
perl alarm could not fire either, because `send_text`'s own 30s bound returns
first. So `hung`, which the design calls a first-class reportable state, was
reachable only from a test stub and never from the machine.

These tests run the real `_YMIR_NOTIFY_PY_PROG` through the real
`ymir_notify_send`, against a throwaway checkout whose `ymir.transports.imessage`
is a fake. Nothing is sent, no osascript runs, and no network or launchd is
touched. `ymir_notify_send` cd's into the root it is given and runs
`<root>/.venv/bin/python`, so a temp root with its own `ymir` package is enough
to swap the transport out without touching the real one.

The fake deliberately defines BOTH `send_text` (returning False on a wedge,
exactly as the real one now does) and `send_text_result`. That is what makes
test_a_wedged_send_is_reported_hung fail on the pre-fix program: reading the
bool yields False, SystemExit(1) and the word "failed".

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_notify_sender_program -v
"""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

# Source the shared sender and call it, so the test exercises the shipped file
# rather than a paraphrase of it. $0 is a placeholder, so arguments start at $1.
_SOURCE_AND_SEND = (
    '. "$1/scripts/lib/notify.sh" || exit 9; ymir_notify_send "$2" "$3" "$4"')

# A stand-in for ymir.transports.imessage. Same names, same result vocabulary,
# no osascript. FAKE_SEND_MODE picks which outcome the send reports.
_FAKE_TRANSPORT = '''
"""Fake iMessage transport for tests. Sends nothing, ever."""
import os

SEND_OK = "ok"
SEND_FAILED = "failed"
SEND_HUNG = "hung"

_MODE = os.environ.get("FAKE_SEND_MODE", "ok")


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
        return "%s: %s" % (self.status, self.detail) if self.detail else self.status


def _record(target, body):
    path = os.environ.get("FAKE_SEND_LOG")
    if path:
        with open(path, "a") as fh:
            fh.write("%s\\n%s" % (target, body))


def send_text_result(target, body, marker=True):
    _record(target, body)
    if _MODE == "hung":
        return SendResult(SEND_HUNG, "osascript did not return within 30s")
    if _MODE == "failed":
        return SendResult(SEND_FAILED, "osascript rc=1: some AppleScript error")
    if _MODE == "raise":
        raise OSError("osascript is not installed")
    return SendResult(SEND_OK)


def send_text(target, body, marker=True):
    # The bool front door. A wedge is False here, which is precisely why
    # reading this instead of send_text_result left "hung" unreachable.
    return send_text_result(target, body, marker=marker).ok
'''

# Same module without send_text_result: an older or partial checkout. The
# program must call that failed, never a silent delivery.
_FAKE_TRANSPORT_NO_RESULT = '''
def send_text(target, body, marker=True):
    return True
'''


def write_exec(path: Path, body: str) -> Path:
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


class SenderProgramTest(unittest.TestCase):
    """A throwaway checkout: fake transport, wrapper venv python, no live tree."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="ymir-notify-prog-"))
        venv_bin = self.root / ".venv" / "bin"
        venv_bin.mkdir(parents=True)
        # ymir_notify_send insists on <root>/.venv/bin/python and refuses to
        # fall back to any other interpreter, so give it one that execs this
        # test run's own python.
        write_exec(venv_bin / "python",
                   '#!/bin/bash\nexec %s "$@"\n' % sys.executable)
        self.install_transport(_FAKE_TRANSPORT)
        self.log = self.root / "sent.log"

    def install_transport(self, source: str) -> None:
        pkg = self.root / "ymir" / "transports"
        pkg.mkdir(parents=True, exist_ok=True)
        (self.root / "ymir" / "__init__.py").write_text("")
        (pkg / "__init__.py").write_text("")
        (pkg / "imessage.py").write_text(source)

    def send(self, *, mode="ok", target="test-chat", body="hello"):
        env = {**os.environ, "FAKE_SEND_MODE": mode,
               "FAKE_SEND_LOG": str(self.log)}
        env.pop("YMIR_NOTIFY_SENDER", None)   # the real program, not the stub
        env.pop("PYTHONPATH", None)           # only the fake checkout on sys.path
        proc = subprocess.run(
            ["/bin/bash", "-c", _SOURCE_AND_SEND, "notify",
             str(REPO), str(self.root), target, body],
            capture_output=True, text=True, timeout=120, env=env)
        lines = (proc.stdout or "").strip().splitlines()
        return proc, (lines[-1].strip() if lines else "")

    # ---------------------------------------------------------------- hung

    def test_a_wedged_send_is_reported_hung(self):
        # THE test this file exists for. The pre-fix program read send_text,
        # got False, exited 1 and called a wedged Messages "failed", so no
        # shell alerter could ever report the one state that means "the send
        # may or may not have gone out and nobody knows which".
        proc, word = self.send(mode="hung")
        self.assertEqual(word, "hung",
                         "a wedged send must keep its own name out to the shell")
        self.assertNotEqual(proc.returncode, 0, "hung is never a success")

    def test_a_wedged_send_says_why_on_stderr(self):
        proc, _word = self.send(mode="hung")
        self.assertIn("osascript did not return", proc.stderr)
        self.assertEqual((proc.stdout or "").strip(), "hung",
                         "stdout carries the result word and nothing else")

    # -------------------------------------------------------------- failed

    def test_a_refused_send_is_reported_failed(self):
        proc, word = self.send(mode="failed")
        self.assertEqual(word, "failed")
        self.assertNotEqual(proc.returncode, 0)

    def test_a_broken_environment_is_failed_and_not_hung(self):
        # send_text_result re-raises everything that is not a timeout. Those
        # are broken-environment faults, so they must not be dressed up as the
        # Messages wedge.
        proc, word = self.send(mode="raise")
        self.assertEqual(word, "failed")
        self.assertIn("OSError", proc.stderr)

    def test_a_transport_without_send_text_result_is_failed(self):
        # An older checkout on the box, or a partial deploy. Importing what is
        # not there must be a loud failure and never a quiet delivery.
        self.install_transport(_FAKE_TRANSPORT_NO_RESULT)
        proc, word = self.send(mode="ok")
        self.assertEqual(word, "failed")
        self.assertIn("cannot import send_text_result", proc.stderr)

    # ----------------------------------------------------------- delivered

    def test_a_send_that_goes_out_is_reported_delivered(self):
        proc, word = self.send(mode="ok")
        self.assertEqual(word, "delivered")
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_the_target_and_body_reach_the_sender_intact(self):
        body = "line one\nline two 'quoted' \"double\" ⚠️ $(whoami) `id`"
        proc, word = self.send(mode="ok", target="+15550001111", body=body)
        self.assertEqual(word, "delivered", proc.stderr)
        self.assertEqual(self.log.read_text(), "+15550001111\n" + body)


if __name__ == "__main__":
    unittest.main()
