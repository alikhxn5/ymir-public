"""Tests for scripts/watchdog.sh and scripts/healthcheck.sh — the external
half of the monitoring stack (the dead-man's switch).

These run the REAL bash scripts against a throwaway YMIR_DIR, always in test
mode (YMIR_WATCHDOG_TEST=1 / YMIR_HEALTHCHECK_TEST=1): no launchctl calls, no
kickstarts, no real iMessages — actions are echoed as "[TEST] would ..."
lines that the assertions read back.

Covered — watchdog:
  * healthy run is no longer silent: logs one "ok" line + writes the
    .watchdog-liveness stamp (the daemon's selfmonitor watches that stamp)
  * liveness stamp is ALSO written on trouble runs (stamp == "ran", not "healthy")
  * stale/missing heartbeat -> would-kickstart -> would-alert
  * alert debounce window + garbled stamp tolerance
  * recovery: one "all clear" message when a previously-alerted outage ends
  * selfmonitor-registration probe: a booted daemon whose self_check job never
    registered is flagged UNMONITORED (with boot grace + disabled opt-out)

Covered — healthcheck:
  * poll failures are scoped since boot; incidents are also rolling-windowed
  * structured errors are de-duplicated and tracebacks are not double-counted
  * dependency degradation is visible/notified without marking core unhealthy
  * watchdog liveness stamp check
  * --notify: debounced alert, watchdog-suppression, one-shot recovery

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_watchdog -v
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
WATCHDOG = REPO / "scripts" / "watchdog.sh"
HEALTHCHECK = REPO / "scripts" / "healthcheck.sh"


def _ts(offset_s: float = 0.0) -> str:
    """A ymir.log-style timestamp `offset_s` seconds in the past."""
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - offset_s)) + ",000"


class ScriptBase(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="ymir-wd-test-"))
        (self.dir / "data").mkdir()
        self.write_config()
        self.touch_heartbeat()

    def write_config(self, *, web_enabled=False, imsg_enabled=False,
                     chat_id="test-chat", selfmonitor_enabled=True, port=59987):
        cfg = {
            "web": {"enabled": web_enabled, "port": port, "token": "tok-test-abc"},
            "imessage": {"enabled": imsg_enabled, "chat_identifier": chat_id},
            "selfmonitor": {"enabled": selfmonitor_enabled},
        }
        (self.dir / "config.json").write_text(json.dumps(cfg))

    def touch_heartbeat(self, age_s: float = 0.0):
        hb = self.dir / ".heartbeat"
        hb.touch()
        if age_s:
            t = time.time() - age_s
            os.utime(hb, (t, t))

    # ------------------------------------------------------------------ run

    def run_watchdog(self, extra_env=None):
        env = {**os.environ, "YMIR_DIR": str(self.dir), "YMIR_WATCHDOG_TEST": "1"}
        env.update(extra_env or {})
        return subprocess.run(
            ["/bin/bash", str(WATCHDOG)],
            capture_output=True, text=True, timeout=60, env=env,
        )

    def run_healthcheck(self, *args, extra_env=None):
        env = {
            **os.environ,
            "YMIR_DIR": str(self.dir),
            "YMIR_HC_OFFLINE": "1",
            "YMIR_HC_SKIP_LAUNCHD": "1",
            "YMIR_HEALTHCHECK_TEST": "1",
        }
        env.update(extra_env or {})
        return subprocess.run(
            ["/bin/bash", str(HEALTHCHECK), *args],
            capture_output=True, text=True, timeout=60, env=env,
        )

    @property
    def liveness(self) -> Path:
        return self.dir / "data" / ".watchdog-liveness"

    @property
    def alert_stamp(self) -> Path:
        # .test suffix: every run here is in the script's own test mode, and
        # test mode now moves the debounce stamp aside. YMIR_WATCHDOG_TEST=1 is
        # documented as "echo instead of messaging" and it used to write the
        # LIVE stamp anyway, so one documented test run on the Studio silenced
        # real paging for the whole window. Behaviour under test is unchanged.
        return self.dir / "data" / ".watchdog-alert.test"


# --------------------------------------------------------------------------- #
# watchdog: liveness stamp + no more silent-healthy
# --------------------------------------------------------------------------- #

class WatchdogLivenessTest(ScriptBase):
    def test_healthy_run_logs_and_stamps(self):
        r = self.run_watchdog()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("ok hb=", r.stdout, "healthy runs must no longer be silent")
        self.assertTrue(self.liveness.exists(), "liveness stamp must be written")
        stamp = int(self.liveness.read_text().strip())
        self.assertLess(abs(time.time() - stamp), 60)

    def test_trouble_run_also_stamps(self):
        # stamp means "watchdog RAN", not "everything healthy" — a dead daemon
        # must not make the watchdog itself look dead to the selfmonitor.
        self.touch_heartbeat(age_s=3600)
        r = self.run_watchdog()
        self.assertEqual(r.returncode, 0)
        self.assertTrue(self.liveness.exists())

    def test_healthy_clears_alert_stamp(self):
        self.alert_stamp.write_text("123\n")
        self.run_watchdog()
        self.assertFalse(self.alert_stamp.exists())


class WatchdogTroubleTest(ScriptBase):
    def test_stale_heartbeat_kickstarts_and_alerts(self):
        self.touch_heartbeat(age_s=3600)
        r = self.run_watchdog()
        self.assertIn("[TEST] would kickstart com.adept.ymir", r.stdout)
        self.assertIn("[TEST] would iMessage test-chat", r.stdout)
        self.assertIn("stopped responding", r.stdout)
        self.assertTrue(self.alert_stamp.exists())

    def test_missing_heartbeat_alerts(self):
        (self.dir / ".heartbeat").unlink()
        r = self.run_watchdog()
        self.assertIn("heartbeat file missing", r.stdout)
        self.assertIn("[TEST] would iMessage", r.stdout)

    def test_alert_debounced_within_window(self):
        # "delivered" is load-bearing. Only a stamp that records a confirmed
        # delivery is allowed to hold the window open; a bare epoch records an
        # attempt at most, and tests.test_stamp_delivery_proof holds that half.
        self.touch_heartbeat(age_s=3600)
        self.alert_stamp.write_text(f"{int(time.time())} delivered\n")
        r = self.run_watchdog()
        self.assertIn("trouble but debounced", r.stdout)
        self.assertNotIn("[TEST] would iMessage", r.stdout)

    def test_alert_after_debounce_window(self):
        self.touch_heartbeat(age_s=3600)
        self.alert_stamp.write_text(f"{int(time.time()) - 4000} delivered\n")
        r = self.run_watchdog()
        self.assertIn("[TEST] would iMessage", r.stdout)

    def test_garbled_alert_stamp_treated_as_zero(self):
        self.touch_heartbeat(age_s=3600)
        self.alert_stamp.write_text("garbage\n")
        r = self.run_watchdog()
        self.assertIn("[TEST] would iMessage", r.stdout)
        # Stamp rewritten as "<epoch> delivered". Field 1 starts the debounce
        # window; field 2 is the proof of delivery that healthcheck.sh reads
        # before it suppresses its own page. A bare epoch is no longer proof.
        stamp = self.alert_stamp.read_text().strip().split()
        self.assertTrue(stamp[0].isdigit(), stamp)
        self.assertEqual(stamp[1:], ["delivered"], stamp)


class WatchdogRecoveryTest(ScriptBase):
    def test_recovery_sends_one_all_clear(self):
        # previously alerted AND told (the stamp records the delivery), now
        # healthy -> one all-clear + rm. A stamp that records no delivery gets
        # no all clear, because he was never paged about the outage it claims;
        # tests.test_stamp_delivery_proof covers that half.
        self.alert_stamp.write_text(f"{int(time.time()) - 600} delivered\n")
        r = self.run_watchdog()
        self.assertIn("all clear", r.stdout)
        # "delivered", not "sent": the script now reports what the sender
        # confirmed rather than the fact that it made an attempt.
        self.assertIn("recovery notice delivered", r.stdout)
        self.assertFalse(self.alert_stamp.exists())
        # next healthy run: quiet again
        r2 = self.run_watchdog()
        self.assertNotIn("all clear", r2.stdout)


# --------------------------------------------------------------------------- #
# watchdog: selfmonitor-registration probe (monitoring-absent canary)
# --------------------------------------------------------------------------- #

class MonitorRegisteredProbeTest(ScriptBase):
    def _write_ymir_log(self, boot_age_s, registered: bool):
        lines = [f"{_ts(boot_age_s)} I ymir.main | ymir starting imessage=True web=True key=set"]
        if registered:
            lines.append(
                f"{_ts(boot_age_s - 5)} I ymir.plugins.selfmonitor | "
                "selfmonitor self_check registered every_hours=0.5"
            )
        (self.dir / "data" / "ymir.log").write_text("\n".join(lines) + "\n")

    def test_unregistered_monitor_is_flagged(self):
        self._write_ymir_log(boot_age_s=900, registered=False)
        r = self.run_watchdog()
        self.assertIn("UNMONITORED", r.stdout)
        self.assertIn("[TEST] would iMessage", r.stdout)

    def test_registered_monitor_is_quiet(self):
        self._write_ymir_log(boot_age_s=900, registered=True)
        r = self.run_watchdog()
        self.assertIn("ok hb=", r.stdout)
        self.assertNotIn("UNMONITORED", r.stdout)

    def test_boot_grace_period(self):
        self._write_ymir_log(boot_age_s=120, registered=False)
        r = self.run_watchdog()
        self.assertNotIn("UNMONITORED", r.stdout, "no verdict inside the 10-min boot grace")

    def test_disabled_selfmonitor_is_not_flagged(self):
        self.write_config(selfmonitor_enabled=False)
        self._write_ymir_log(boot_age_s=900, registered=False)
        r = self.run_watchdog()
        self.assertNotIn("UNMONITORED", r.stdout)

    def test_restart_resets_registration_window(self):
        # registered before the LAST boot only -> still unmonitored now
        log = (
            f"{_ts(4000)} I ymir.main | ymir starting imessage=True\n"
            f"{_ts(3990)} I ymir.plugins.selfmonitor | selfmonitor self_check registered every_hours=0.5\n"
            f"{_ts(900)} I ymir.main | ymir starting imessage=True\n"
        )
        (self.dir / "data" / "ymir.log").write_text(log)
        r = self.run_watchdog()
        self.assertIn("UNMONITORED", r.stdout)


# --------------------------------------------------------------------------- #
# healthcheck: since-boot scoping + stamp + notify
# --------------------------------------------------------------------------- #

class HealthcheckTest(ScriptBase):
    def setUp(self):
        super().setUp()
        self.liveness.write_text(f"{int(time.time())}\n")
        self._write_launchd_log()

    def _write_launchd_log(self, post_boot_lines=()):
        pre = [
            f"{_ts(9000)} E ymir.transports.imessage | poll iteration failed",
            f"{_ts(8900)} E ymir.old | ancient error",
            "Traceback (most recent call last):",
            f"{_ts(8000)} I ymir.main | ymir starting imessage=True web=True key=set",
        ]
        (self.dir / "data" / "launchd.log").write_text(
            "\n".join(list(pre) + list(post_boot_lines)) + "\n"
        )

    def test_all_green_offline(self):
        r = self.run_healthcheck()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("ALL CHECKS PASS", r.stdout)

    def test_historical_failures_do_not_poison(self):
        # pre-boot poll failure + errors exist in the log; since-boot is clean
        r = self.run_healthcheck()
        self.assertIn("✓ 0 poll failures since boot", r.stdout)
        self.assertIn("✓ 0 core incidents in last 60m", r.stdout)

    def test_post_boot_poll_failure_counts(self):
        self._write_launchd_log([
            f"{_ts(60)} E ymir.transports.imessage | poll iteration failed",
        ])
        r = self.run_healthcheck()
        self.assertEqual(r.returncode, 1)
        self.assertIn("✗ 1 poll failures since boot", r.stdout)

    def test_single_char_level_errors_are_counted(self):
        self._write_launchd_log([
            f"{_ts(50)} E ymir.brain | something exploded",
            f"{_ts(40)} C ymir.kernel | worse",
        ])
        r = self.run_healthcheck()
        self.assertIn("✗ 2 core incident(s) in last 60m", r.stdout)

    def test_traceback_lines_and_duplicate_signatures_are_not_double_counted(self):
        line = f"{_ts(50)} E ymir.brain | something exploded"
        self._write_launchd_log([
            line,
            "Traceback (most recent call last):",
            "  File \"brain.py\", line 1, in call",
            line,
        ])
        r = self.run_healthcheck()
        self.assertIn("✗ 1 core incident(s) in last 60m", r.stdout)

    def test_brain_failure_logged_by_plugin_is_dependency_incident(self):
        self._write_launchd_log([
            f"{_ts(50)} E ymir.markets | live market brief generation failed",
            "Traceback (most recent call last):",
            "  File \"ymir/brain.py\", line 1, in _cc",
            "ymir.brain.BrainError: claude-code failed: category=quota",
        ])
        r = self.run_healthcheck()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("✓ 0 core incidents in last 60m", r.stdout)
        self.assertIn("⚠ 1 dependency incident(s) in last 60m", r.stdout)

    def test_old_post_boot_error_falls_out_of_rolling_window(self):
        self._write_launchd_log([
            f"{_ts(7200)} E ymir.brain | old in this long-lived process",
        ])
        r = self.run_healthcheck()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("✓ 0 core incidents in last 60m", r.stdout)

    def test_provider_snapshot_is_dependency_degradation_not_core_failure(self):
        (self.dir / "data" / "provider_health.json").write_text(json.dumps({
            "status": "degraded", "category": "quota",
            "retry_after": time.time() + 120,
        }))
        r = self.run_healthcheck()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("Claude provider degraded (quota; retry in", r.stdout)
        self.assertIn("CORE HEALTHY; 1 DEPENDENCY CHECK(S) DEGRADED", r.stdout)

    def test_invalid_window_config_falls_back_safely(self):
        r = self.run_healthcheck(extra_env={"YMIR_HC_ERROR_WINDOW_S": "oops"})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("0 core incidents in last 60m", r.stdout)

    def test_stale_heartbeat_fails(self):
        self.touch_heartbeat(age_s=600)
        r = self.run_healthcheck()
        self.assertEqual(r.returncode, 1)
        self.assertIn("heartbeat stale", r.stdout)

    def test_missing_watchdog_stamp_fails(self):
        self.liveness.unlink()
        r = self.run_healthcheck()
        self.assertEqual(r.returncode, 1)
        self.assertIn("watchdog liveness stamp missing", r.stdout)

    def test_stale_watchdog_stamp_fails(self):
        self.liveness.write_text(f"{int(time.time()) - 4000}\n")
        r = self.run_healthcheck()
        self.assertEqual(r.returncode, 1)
        self.assertIn("watchdog stamp stale", r.stdout)


class HealthcheckNotifyTest(ScriptBase):
    def setUp(self):
        super().setUp()
        self.liveness.write_text(f"{int(time.time())}\n")

    @property
    def hc_stamp(self) -> Path:
        # .test suffix, same reason as alert_stamp above.
        return self.dir / "data" / ".healthcheck-alert.test"

    def test_failure_notifies_once_then_debounces(self):
        self.touch_heartbeat(age_s=600)
        r = self.run_healthcheck("--notify")
        self.assertIn("[TEST] would iMessage test-chat", r.stdout)
        # "delivered", not "sent". The stamp and the log line both wait for the
        # sender to confirm the message went out.
        self.assertIn("notify: alert delivered", r.stdout)
        self.assertTrue(self.hc_stamp.exists())
        r2 = self.run_healthcheck("--notify")
        self.assertIn("notify: debounced", r2.stdout)
        self.assertEqual(r2.stdout.count("[TEST] would iMessage"), 0)

    def test_recovery_sends_all_clear_and_clears_stamp(self):
        # The stamp has to record a delivery for an all clear to make sense.
        self.hc_stamp.write_text(f"{int(time.time()) - 600} delivered\n")
        r = self.run_healthcheck("--notify")
        self.assertEqual(r.returncode, 0)
        self.assertIn("all clear", r.stdout)
        self.assertIn("notify: recovery delivered", r.stdout)
        self.assertFalse(self.hc_stamp.exists())

    def test_watchdog_alert_suppresses_healthcheck_alert(self):
        # Same outage: the watchdog already reached the user minutes ago. The
        # stamp has to say "delivered" for that to count. Suppressing on a bare
        # epoch is what turned a silent watchdog into a silent healthcheck too,
        # and tests/test_alert_delivery.py holds that line from the other side.
        self.touch_heartbeat(age_s=600)
        self.alert_stamp.write_text(f"{int(time.time()) - 120} delivered\n")
        r = self.run_healthcheck("--notify")
        self.assertIn("notify: suppressed", r.stdout)
        self.assertNotIn("[TEST] would iMessage", r.stdout)

    def test_no_notify_flag_never_messages(self):
        self.touch_heartbeat(age_s=600)
        r = self.run_healthcheck()
        self.assertNotIn("[TEST] would iMessage", r.stdout)
        self.assertFalse(self.hc_stamp.exists())

    def test_healthy_without_prior_alert_is_quiet(self):
        r = self.run_healthcheck("--notify")
        self.assertEqual(r.returncode, 0)
        self.assertNotIn("[TEST] would iMessage", r.stdout)


if __name__ == "__main__":
    unittest.main()
