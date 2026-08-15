"""A debounce stamp may silence an alert only if it proves he was told.

Two defects, one theme. Both let a file on disk claim a page that never
happened, which is the same class of lie as the 205 logged sends that chat.db
has no record of.

1. Legacy bare-epoch stamps. `healthcheck.sh` already refused to trust a bare
   epoch in the WATCHDOG's stamp, but its own debounce compared the epoch
   alone, `watchdog.sh` did the same with its own, and `guest_health_check.py`
   parsed the legacy format happily. The Studio has `.healthcheck-alert` and
   `.guest_health.alert` on disk right now as bare epochs, written for pages
   that were never delivered, so deploying the branch that fixes the alerting
   would have kept guest alerts quiet for hours while Wilma stayed locked
   out. A bare epoch now reads as "not delivered" everywhere.

2. Test mode wrote the LIVE stamp. `YMIR_GUEST_TEST=1` is documented as "print
   the alert instead of sending it", and `YMIR_WATCHDOG_TEST` /
   `YMIR_HEALTHCHECK_TEST` as "echo instead of sending". All three then wrote
   the real debounce stamp, so running the documented test mode once on the
   Studio silenced real alerting for the whole window with nothing sent. Test
   mode now keeps its own `.test` stamp, which production never reads.

Every test here fails on the pre-fix scripts. Nothing sends a message, touches
launchd, or leaves the loopback interface.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_stamp_delivery_proof -v
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "scripts"
WATCHDOG = SCRIPTS / "watchdog.sh"
HEALTHCHECK = SCRIPTS / "healthcheck.sh"
GUEST_HEALTH = SCRIPTS / "guest_health.sh"

SENTINEL = "999 delivered\n"   # a live stamp no test-mode run may ever rewrite


def _dead_port() -> int:
    """A port nothing listens on, so the guest surface probe is refused fast."""
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class _GuestPing(BaseHTTPRequestHandler):
    def do_GET(self):                       # noqa: N802 (BaseHTTPRequestHandler API)
        body = b'{"ok":true}'
        self.send_response(200 if self.path == "/gapi/ping" else 404)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):           # keep the test output clean
        return


class StampTree(unittest.TestCase):
    """A throwaway YMIR_DIR. Never the live checkout, never live data/."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="ymir-stamp-test-"))
        (self.dir / "data").mkdir()
        self.guests_port = _dead_port()
        self.write_config()
        self.touch_heartbeat()
        self.liveness.write_text("%d\n" % int(time.time()))
        self._server = None

    def tearDown(self):
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()

    # -------------------------------------------------------------- fixture

    def write_config(self):
        cfg = {
            "web": {"enabled": False, "port": 59987, "token": "tok-test-abc"},
            "imessage": {"enabled": False, "chat_identifier": "test-chat"},
            "selfmonitor": {"enabled": True},
            "guests": {"port": self.guests_port, "people": []},
        }
        (self.dir / "config.json").write_text(json.dumps(cfg))

    def serve_guest_surface(self):
        """Bring the guest surface UP so the checker reaches its healthy path."""
        self._server = HTTPServer(("127.0.0.1", 0), _GuestPing)
        self.guests_port = self._server.server_address[1]
        self.write_config()
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def touch_heartbeat(self, age_s: float = 0.0):
        hb = self.dir / ".heartbeat"
        hb.touch()
        if age_s:
            t = time.time() - age_s
            os.utime(hb, (t, t))

    # ---------------------------------------------------------------- paths

    @property
    def liveness(self) -> Path:
        return self.dir / "data" / ".watchdog-liveness"

    @property
    def live_wd(self) -> Path:
        return self.dir / "data" / ".watchdog-alert"

    @property
    def test_wd(self) -> Path:
        return self.dir / "data" / ".watchdog-alert.test"

    @property
    def live_hc(self) -> Path:
        return self.dir / "data" / ".healthcheck-alert"

    @property
    def test_hc(self) -> Path:
        return self.dir / "data" / ".healthcheck-alert.test"

    @property
    def live_guest(self) -> Path:
        return self.dir / "data" / ".guest_health.alert"

    @property
    def test_guest(self) -> Path:
        return self.dir / "data" / ".guest_health.alert.test"

    # ------------------------------------------------------------------ run

    def run_watchdog(self, *, notify_result="delivered"):
        env = {**os.environ, "YMIR_DIR": str(self.dir),
               "YMIR_WATCHDOG_TEST": "1",
               "YMIR_NOTIFY_TEST_RESULT": notify_result}
        return subprocess.run(["/bin/bash", str(WATCHDOG)],
                              capture_output=True, text=True, timeout=90, env=env)

    def run_healthcheck(self, *args, notify_result="delivered"):
        env = {**os.environ, "YMIR_DIR": str(self.dir),
               "YMIR_HC_OFFLINE": "1", "YMIR_HC_SKIP_LAUNCHD": "1",
               "YMIR_HEALTHCHECK_TEST": "1",
               "YMIR_NOTIFY_TEST_RESULT": notify_result}
        return subprocess.run(["/bin/bash", str(HEALTHCHECK), *args],
                              capture_output=True, text=True, timeout=90, env=env)

    def run_guest_health(self, *args, notify_result="delivered"):
        env = {**os.environ, "YMIR_DIR": str(self.dir),
               "YMIR_GUEST_TEST": "1",
               "YMIR_NOTIFY_TEST_RESULT": notify_result}
        return subprocess.run(["/bin/bash", str(GUEST_HEALTH), *args],
                              capture_output=True, text=True, timeout=90, env=env)


# --------------------------------------------------------------------------- #
# a legacy bare-epoch stamp buys no silence
# --------------------------------------------------------------------------- #

class LegacyStampDoesNotSilenceTest(StampTree):
    def test_a_bare_epoch_stamp_does_not_debounce_the_watchdog(self):
        self.touch_heartbeat(age_s=3600)
        self.test_wd.write_text("%d\n" % int(time.time()))
        r = self.run_watchdog()
        self.assertIn("[TEST] would iMessage", r.stdout,
                      "a stamp that proves nothing must not hold the window")
        self.assertIn("records no delivery", r.stdout)

    def test_a_bare_epoch_stamp_does_not_debounce_the_healthcheck(self):
        self.touch_heartbeat(age_s=600)
        self.test_hc.write_text("%d\n" % int(time.time()))
        r = self.run_healthcheck("--notify")
        self.assertNotIn("notify: debounced", r.stdout)
        self.assertIn("notify: alert delivered", r.stdout)
        self.assertIn("records no delivery", r.stdout)

    def test_a_bare_epoch_stamp_does_not_debounce_the_guest_alert(self):
        # The live .guest_health.alert on the Studio is exactly this shape, and
        # it was suppressing a real lockout.
        self.test_guest.write_text("%d\n" % int(time.time()))
        r = self.run_guest_health("--notify")
        self.assertIn("[TEST] would iMessage owner:", r.stdout)
        self.assertIn("records no delivery", r.stdout)

    def test_a_delivered_stamp_still_debounces_the_guest_alert(self):
        # The other half of the pair. Asserting only the line above would pass
        # against a script with no debounce at all.
        self.test_guest.write_text("%d delivered\n" % int(time.time()))
        r = self.run_guest_health("--notify")
        self.assertNotIn("[TEST] would iMessage owner:", r.stdout)
        self.assertIn("alert debounced", r.stdout)


# --------------------------------------------------------------------------- #
# a legacy stamp gets no all clear, because he was never told there was a problem
# --------------------------------------------------------------------------- #

class LegacyStampGetsNoAllClearTest(StampTree):
    def test_watchdog_clears_a_legacy_stamp_without_sending_an_all_clear(self):
        self.test_wd.write_text("%d\n" % (int(time.time()) - 600))
        r = self.run_watchdog()
        self.assertNotIn("[TEST] would iMessage", r.stdout,
                         "an all clear for an outage he never heard about")
        self.assertFalse(self.test_wd.exists(),
                         "the stamp must not survive to debounce the next page")

    def test_healthcheck_clears_a_legacy_stamp_without_sending_an_all_clear(self):
        self.test_hc.write_text("%d\n" % (int(time.time()) - 600))
        r = self.run_healthcheck("--notify")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("[TEST] would iMessage", r.stdout)
        self.assertNotIn("notify: recovery delivered", r.stdout)
        self.assertFalse(self.test_hc.exists())

    def test_guest_check_clears_a_legacy_stamp_without_sending_an_all_clear(self):
        self.serve_guest_surface()          # loopback only, so guests read green
        self.test_guest.write_text("%d\n" % (int(time.time()) - 600))
        r = self.run_guest_health("--notify")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("[TEST] would iMessage owner:", r.stdout)
        self.assertFalse(self.test_guest.exists())

    def test_a_delivered_guest_stamp_still_gets_its_all_clear(self):
        # The pairing again: the recovery path has to survive the fix.
        self.serve_guest_surface()
        self.test_guest.write_text("%d delivered\n" % (int(time.time()) - 600))
        r = self.run_guest_health("--notify")
        self.assertIn("[TEST] would iMessage owner:", r.stdout)
        self.assertIn("all clear", r.stdout)
        self.assertFalse(self.test_guest.exists())


# --------------------------------------------------------------------------- #
# test mode never touches the stamp production reads
# --------------------------------------------------------------------------- #

class TestModeLeavesProductionAloneTest(StampTree):
    def test_watchdog_test_mode_does_not_write_the_live_stamp(self):
        self.touch_heartbeat(age_s=3600)
        self.live_wd.write_text(SENTINEL)
        r = self.run_watchdog()
        self.assertIn("[TEST] would iMessage", r.stdout)
        self.assertEqual(self.live_wd.read_text(), SENTINEL,
                         "a documented test run rewrote the live debounce stamp")
        self.assertTrue(self.test_wd.exists(),
                        "the stamp discipline itself must still be exercised")

    def test_healthcheck_test_mode_does_not_write_the_live_stamp(self):
        self.touch_heartbeat(age_s=600)
        self.live_hc.write_text(SENTINEL)
        r = self.run_healthcheck("--notify")
        self.assertIn("notify: alert delivered", r.stdout)
        self.assertEqual(self.live_hc.read_text(), SENTINEL)
        self.assertTrue(self.test_hc.exists())

    def test_guest_test_mode_does_not_write_the_live_stamp(self):
        self.live_guest.write_text(SENTINEL)
        r = self.run_guest_health("--notify")
        self.assertIn("[TEST] would iMessage owner:", r.stdout)
        self.assertEqual(self.live_guest.read_text(), SENTINEL,
                         "YMIR_GUEST_TEST=1 silenced real guest alerting")
        self.assertTrue(self.test_guest.exists())

    def test_healthcheck_test_mode_does_not_read_the_live_watchdog_stamp(self):
        # Suppression is the other direction the live file leaks in through: a
        # test run must not be steered by production state either.
        self.touch_heartbeat(age_s=600)
        self.live_wd.write_text("%d delivered\n" % (int(time.time()) - 120))
        r = self.run_healthcheck("--notify")
        self.assertNotIn("notify: suppressed", r.stdout)
        self.assertIn("notify: alert delivered", r.stdout)


if __name__ == "__main__":
    unittest.main()
