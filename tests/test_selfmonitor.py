"""Tests for the selfmonitor plugin, the log error ledger, and the scheduler
observability hooks — the in-process half of the monitoring stack.

Deterministic and offline: NO network, NO launchctl, NO ps against the real
system (every system-touching helper is monkeypatched), NO real iMessage —
alerts land in an in-memory `sent` list via the notify fake.

Covered:
  * GAP A — a check that CRASHES yields a loud red finding, never a green one
  * stale-but-present heartbeat now carries a real alert (was red + silent)
  * multi-volume disk check, watchdog dead-man's switch (stamp + launchctl),
    second-instance detection, process-health (rss/fd) thresholds
  * log error ledger: capture rules, warning allowlist, secret scrubbing,
    errors_since, reset
  * GAP D — ledger activity escalates through _run_check exactly once,
    debounces within cooldown, and sends a recovery note after it
  * _reconcile debounce/recovery discipline incl. the err:* anti-flap guard
  * integrity SEAM: absent module is quiet, present module is consumed,
    crashing module is loud
  * scheduler hooks: last_tick advances; job exceptions and timeouts land in
    job_failures without killing the loop
  * fixed log scan matches the real single-char level format
  * outage awareness: all-net job failures + a failing direct probe collapse
    into ONE "offline" story; mixed/online failures keep per-job alerts and
    never even dial the probe; the scheduler's own timeout-kill signature
    counts as a net error; a declared outage is STICKY across quiet passes
    (no flap, no false recovery) until the probe sees the network back

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_selfmonitor -v
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path

from ymir import audit as ymir_audit
from ymir import log as ymir_log
# imported at module scope: GreenBase stubs sys.modules["ymir.integrity"],
# which ymir.scheduler imports from — a lazy import inside a GreenBase test
# would hit the stub and blow up
from ymir import scheduler as ymir_scheduler
from ymir.events import Message, Reply
from ymir.plugins import selfmonitor
from ymir.plugins.selfmonitor import Finding, SelfMonitorPlugin, _reconcile


# --------------------------------------------------------------------------- #
# audit isolation
#
# selfmonitor proves a page went out by reading the audit row the iMessage
# sender writes, because ctx.notify returns normally even when there is no
# transport to send through. make_ctx's notify fake therefore writes that row,
# and this redirect keeps every one of them out of live data/audit.sqlite3.
# --------------------------------------------------------------------------- #

_AUDIT_TMP = None
_SAVED_AUDIT = None


def setUpModule():
    global _AUDIT_TMP, _SAVED_AUDIT
    _AUDIT_TMP = Path(tempfile.mkdtemp(prefix="selfmon-audit-"))
    _SAVED_AUDIT = ymir_audit._default
    ymir_audit._default = ymir_audit.Audit(_AUDIT_TMP / "audit.sqlite3")


def tearDownModule():
    ymir_audit._default = _SAVED_AUDIT


# --------------------------------------------------------------------------- #
# fakes
# --------------------------------------------------------------------------- #

class FakeTasks:
    def __init__(self, records=None):
        self.records = records or []

    async def run_sync(self, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    def list(self, limit=30):
        return self.records[:limit]


class FakeScheduler:
    def __init__(self):
        self.jobs = {}
        self.last_tick = time.time()
        self.job_failures = {}

    def register(self, name, run, every_hours=None, at_hour=None):
        self.jobs[name] = {"run": run, "every_hours": every_hours, "at_hour": at_hour}


class FakeIMessage:
    def __init__(self, chat_identifier="owner-chat", enabled=False):
        self.chat_identifier = chat_identifier
        self.enabled = enabled


class FakeConfig:
    def __init__(self, chat_identifier="owner-chat", imsg_enabled=False):
        self.imessage = FakeIMessage(chat_identifier, imsg_enabled)


class FakeBrain:
    cc = False  # API-backend path: CLI check is skipped (green)
    usage = None


def make_ctx(*, extras=None, chat_identifier="owner-chat", tasks=None,
             scheduler=None, imsg_enabled=False):
    sent = []

    async def notify(chat_id, reply: Reply):
        # Model what the real transport does, audit row included. selfmonitor
        # reads that row as its proof of delivery, because notify itself
        # returns None just as quietly when nothing was sent at all.
        ymir_audit.get_audit().append(
            actor="daemon", action="imessage.send_text", target=chat_id,
            args={"len": len(reply.text)}, result="ok")
        sent.append((chat_id, reply.text))

    from ymir.plugins.base import Context

    ctx = Context(
        config=FakeConfig(chat_identifier, imsg_enabled),
        brain=FakeBrain(),
        memory=None,
        tasks=tasks or FakeTasks(),
        notify=notify,
        scheduler=scheduler if scheduler is not None else FakeScheduler(),
        extras=extras if extras is not None else {"icloud_sync": {"enabled": False}},
    )
    return ctx, sent


def run(coro):
    return asyncio.run(coro)


# --------------------------------------------------------------------------- #
# base: redirect every path constant + patch every system-touching helper to
# a green default, so each test flips exactly one thing
# --------------------------------------------------------------------------- #

class GreenBase(unittest.TestCase):
    def setUp(self):
        self._tmp = Path(tempfile.mkdtemp(prefix="selfmon-test-"))
        self._saved = {}
        for name, val in {
            "STATE": self._tmp / "selfmonitor_state.json",
            "HEARTBEAT": self._tmp / ".heartbeat",
            "LOGFILE": self._tmp / "ymir.log",
            "SCHEDULE": self._tmp / "schedule.json",
            "WATCHDOG_STAMP": self._tmp / ".watchdog-liveness",
            "IMSG_STATE": self._tmp / "imessage.state.json",
        }.items():
            self._saved[name] = getattr(selfmonitor, name)
            setattr(selfmonitor, name, val)
        # green system-probe defaults
        for name, fn in {
            "_disk_usages": lambda: [("/", 100.0), ("data/", 200.0)],
            "_logdir_writable": lambda: True,  # real DATA may not exist off-Studio
            "_launchctl_loaded": lambda label: True,
            "_ymir_instance_count": lambda: 1,
            "_proc_stats": lambda: {"rss_mb": 200.0, "fds": 40, "fd_limit": 256},
            "_chatdb_readable": lambda: True,
            "_find_claude": lambda: "/fake/claude",
        }.items():
            self._saved[name] = getattr(selfmonitor, name)
            setattr(selfmonitor, name, fn)
        selfmonitor.HEARTBEAT.touch()
        selfmonitor.WATCHDOG_STAMP.write_text(str(time.time()))
        # Green integrity stub: the REAL ymir.integrity reports an unarmed
        # baseline (red) until baseline() is run, which would make every
        # "all green" assertion below about integrity rather than the probe
        # under test. Seam behavior itself is covered by IntegritySeamTest.
        self._saved_integrity = sys.modules.get("ymir.integrity")
        healthy = types.ModuleType("ymir.integrity")
        healthy.verify = lambda: types.SimpleNamespace(
            ok=True, findings=[],
            summary=lambda: "integrity: no findings",
            alert_text=lambda: "",
        )
        sys.modules["ymir.integrity"] = healthy
        ymir_log.reset_ledger()

    def tearDown(self):
        for name, val in self._saved.items():
            setattr(selfmonitor, name, val)
        if self._saved_integrity is not None:
            sys.modules["ymir.integrity"] = self._saved_integrity
        else:
            sys.modules.pop("ymir.integrity", None)
        import ymir
        if hasattr(ymir, "integrity"):
            delattr(ymir, "integrity")

    def gather(self, ctx=None, state=None):
        if ctx is None:
            ctx, _ = make_ctx()
        return run(selfmonitor._gather(ctx, state if state is not None else {}))

    def by_key(self, findings):
        return {f.key: f for f in findings}


# --------------------------------------------------------------------------- #
# baseline: everything green
# --------------------------------------------------------------------------- #

class BaselineTest(GreenBase):
    def test_all_green(self):
        findings = self.gather()
        reds = [f for f in findings if not f.ok]
        self.assertEqual(reds, [], f"expected all green, got reds: {[(f.key, f.detail) for f in reds]}")
        keys = {f.key for f in findings}
        for expected in ("tasks", "brain", "disk", "heartbeat", "usage",
                         "scheduler", "logerrors", "watchdog", "instances",
                         "proc", "imsg", "agents", "backup", "integrity"):
            self.assertIn(expected, keys)

    def test_status_card_lists_every_finding(self):
        findings = self.gather()
        card = selfmonitor._status_card(findings)
        self.assertIn("all systems nominal", card)
        for f in findings:
            self.assertIn(f.label, card)


# --------------------------------------------------------------------------- #
# GAP A — crashed checks are loud, never green
# --------------------------------------------------------------------------- #

class CrashedCheckTest(GreenBase):
    def test_crashed_check_is_red_with_alert(self):
        def boom():
            raise RuntimeError("disk probe exploded")
        selfmonitor._disk_usages = boom
        f = self.by_key(self.gather())["disk"]
        self.assertFalse(f.ok, "a crashed check must NOT report green")
        self.assertIn("CHECK CRASHED", f.detail)
        self.assertIn("RuntimeError", f.detail)
        self.assertTrue(f.alert, "a crashed check must carry an alert")
        self.assertIn("UNKNOWN", f.alert)

    def test_every_probe_crash_is_red(self):
        # crash each patched probe in turn; its finding must go red every time
        cases = {
            "_disk_usages": "disk",
            "_launchctl_loaded": "watchdog",
            "_ymir_instance_count": "instances",
            "_proc_stats": "proc",
        }
        for probe, key in cases.items():
            with self.subTest(probe=probe):
                saved = getattr(selfmonitor, probe)
                def boom(*a, **k):
                    raise OSError("probe down")
                setattr(selfmonitor, probe, boom)
                try:
                    f = self.by_key(self.gather())[key]
                    self.assertFalse(f.ok)
                    self.assertTrue(f.alert)
                finally:
                    setattr(selfmonitor, probe, saved)

    def test_crashed_helper_scrubs_secrets(self):
        f = selfmonitor._crashed(
            "x", "X", RuntimeError("token sk-ant-api03-" + "a" * 40 + " leaked")
        )
        self.assertNotIn("a" * 40, f.detail)


# --------------------------------------------------------------------------- #
# individual checks
# --------------------------------------------------------------------------- #

class HeartbeatTest(GreenBase):
    def test_stale_heartbeat_alerts_loudly(self):
        old = time.time() - 900
        os.utime(selfmonitor.HEARTBEAT, (old, old))
        f = self.by_key(self.gather())["heartbeat"]
        self.assertFalse(f.ok)
        self.assertTrue(f.alert, "stale heartbeat used to be red with an EMPTY alert")
        self.assertIn("starved", f.alert)

    def test_missing_heartbeat_alerts(self):
        selfmonitor.HEARTBEAT.unlink()
        f = self.by_key(self.gather())["heartbeat"]
        self.assertFalse(f.ok)
        self.assertIn("missing", f.alert)


class DiskTest(GreenBase):
    def test_low_volume_is_red_and_named(self):
        selfmonitor._disk_usages = lambda: [("/", 100.0), ("data/", 1.2)]
        f = self.by_key(self.gather())["disk"]
        self.assertFalse(f.ok)
        self.assertIn("data/", f.alert)

    def test_reports_multiple_volumes(self):
        f = self.by_key(self.gather())["disk"]
        self.assertIn("/", f.detail)
        self.assertIn("data/", f.detail)


class WatchdogCheckTest(GreenBase):
    def test_fresh_stamp_and_loaded_job_green(self):
        f = self.by_key(self.gather())["watchdog"]
        self.assertTrue(f.ok, f.detail)

    def test_stale_stamp_is_red(self):
        selfmonitor.WATCHDOG_STAMP.write_text(
            str(time.time() - selfmonitor.WATCHDOG_STALE_S - 60)
        )
        f = self.by_key(self.gather())["watchdog"]
        self.assertFalse(f.ok)
        self.assertIn("WATCHDOG", f.alert)
        self.assertIn("launchctl bootstrap", f.alert)

    def test_missing_stamp_is_red(self):
        selfmonitor.WATCHDOG_STAMP.unlink()
        f = self.by_key(self.gather())["watchdog"]
        self.assertFalse(f.ok)

    def test_unloaded_job_is_red_even_with_fresh_stamp(self):
        selfmonitor._launchctl_loaded = lambda label: False
        f = self.by_key(self.gather())["watchdog"]
        self.assertFalse(f.ok)
        self.assertIn("NOT loaded", f.detail)

    def test_launchctl_unavailable_relies_on_stamp(self):
        selfmonitor._launchctl_loaded = lambda label: None
        f = self.by_key(self.gather())["watchdog"]
        self.assertTrue(f.ok, "fresh stamp + undeterminable launchctl should stay green")

    def test_garbled_stamp_falls_back_to_mtime(self):
        selfmonitor.WATCHDOG_STAMP.write_text("not-a-number")
        age = selfmonitor._watchdog_stamp_age()
        self.assertIsNotNone(age)
        self.assertLess(age, 60)


class InstancesTest(GreenBase):
    def test_two_instances_is_red(self):
        selfmonitor._ymir_instance_count = lambda: 2
        f = self.by_key(self.gather())["instances"]
        self.assertFalse(f.ok)
        self.assertIn("2 Ymir instances", f.alert)

    def test_zero_visible_is_green(self):
        # running the card outside the daemon must not cry wolf
        selfmonitor._ymir_instance_count = lambda: 0
        f = self.by_key(self.gather())["instances"]
        self.assertTrue(f.ok)


class ProcHealthTest(GreenBase):
    def test_high_rss_is_red(self):
        selfmonitor._proc_stats = lambda: {"rss_mb": 4000.0, "fds": 40, "fd_limit": 256}
        f = self.by_key(self.gather())["proc"]
        self.assertFalse(f.ok)
        self.assertIn("RSS", f.alert)

    def test_fd_pressure_is_red(self):
        selfmonitor._proc_stats = lambda: {"rss_mb": 100.0, "fds": 250, "fd_limit": 256}
        f = self.by_key(self.gather())["proc"]
        self.assertFalse(f.ok)
        self.assertIn("fds", f.alert)

    def test_real_probe_returns_sane_shape(self):
        st = self._saved["_proc_stats"]()  # the real stdlib/ps implementation
        self.assertGreater(st["rss_mb"], 0)
        self.assertGreaterEqual(st["fds"], 0)


class IMessagePathTest(GreenBase):
    def test_disabled_is_green(self):
        f = self.by_key(self.gather())["imsg"]
        self.assertTrue(f.ok)
        self.assertIn("disabled", f.detail)

    def test_unreadable_chatdb_is_red(self):
        def denied():
            raise PermissionError("no FDA")
        selfmonitor._chatdb_readable = denied
        ctx, _ = make_ctx(imsg_enabled=True)
        f = self.by_key(self.gather(ctx))["imsg"]
        self.assertFalse(f.ok)
        self.assertIn("Full Disk Access", f.alert)


class SchedulerCheckTest(GreenBase):
    def test_stale_tick_is_red(self):
        sch = FakeScheduler()
        sch.last_tick = time.time() - selfmonitor.SCHED_TICK_STALE_S - 120
        ctx, _ = make_ctx(scheduler=sch)
        f = self.by_key(self.gather(ctx))["scheduler"]
        self.assertFalse(f.ok)
        self.assertIn("ticked", f.alert)

    def test_new_job_failures_alert_with_names(self):
        sch = FakeScheduler()
        sch.job_failures = {
            "icloud_backup": {"count": 2, "last_ts": time.time(), "last_error": "OSError: boom"},
        }
        ctx, _ = make_ctx(scheduler=sch)
        f = self.by_key(self.gather(ctx))["scheduler"]
        self.assertFalse(f.ok)
        self.assertIn("icloud_backup", f.alert)

    def test_already_seen_failures_stay_green(self):
        sch = FakeScheduler()
        sch.job_failures = {
            "j": {"count": 2, "last_ts": time.time() - 9000, "last_error": "x"},
        }
        ctx, _ = make_ctx(scheduler=sch)
        state = {"checks": {"scheduler": {"fail_count": 2}}}
        f = self.by_key(self.gather(ctx, state))["scheduler"]
        self.assertTrue(f.ok, f.detail)


class AgentsCheckTest(GreenBase):
    class FakeKernel:
        max_runtime_s = 600.0

        def __init__(self, procs):
            self._procs = procs

        def list(self, limit=50):
            return self._procs[:limit]

    def test_no_kernel_is_green(self):
        f = self.by_key(self.gather())["agents"]
        self.assertTrue(f.ok)

    def test_running_agents_within_ceiling_green(self):
        ctx, _ = make_ctx()
        ctx.kernel = self.FakeKernel([{"state": "running", "elapsed": 30.0, "name": "a"}])
        f = self.by_key(self.gather(ctx))["agents"]
        self.assertTrue(f.ok)
        self.assertIn("1 running", f.detail)

    def test_stuck_agent_is_red(self):
        ctx, _ = make_ctx()
        ctx.kernel = self.FakeKernel([
            {"state": "running", "elapsed": 600.0 * 2 + 60, "name": "wedged"},
            {"state": "done", "elapsed": 12.0, "name": "fine"},
        ])
        f = self.by_key(self.gather(ctx))["agents"]
        self.assertFalse(f.ok)
        self.assertIn("wedged", f.alert)


class BackupTest(GreenBase):
    def test_disabled_is_green(self):
        ctx, _ = make_ctx(extras={"icloud_sync": {"enabled": False}})
        f = self.by_key(self.gather(ctx))["backup"]
        self.assertTrue(f.ok)

    def test_stale_backup_is_red(self):
        saved = selfmonitor._backup_age_h
        selfmonitor._backup_age_h = lambda: (30.0, "")
        try:
            ctx, _ = make_ctx(extras={"icloud_sync": {"enabled": True, "every_hours": 6}})
            f = self.by_key(self.gather(ctx))["backup"]
            self.assertFalse(f.ok)
            self.assertIn("stale", f.alert)
        finally:
            selfmonitor._backup_age_h = saved

    def test_never_backed_up_is_red(self):
        saved = selfmonitor._backup_age_h
        selfmonitor._backup_age_h = lambda: (None, "never")
        try:
            ctx, _ = make_ctx(extras={"icloud_sync": {}})
            f = self.by_key(self.gather(ctx))["backup"]
            self.assertFalse(f.ok)
        finally:
            selfmonitor._backup_age_h = saved

    def test_icloud_unavailable_is_informational(self):
        saved = selfmonitor._backup_age_h
        selfmonitor._backup_age_h = lambda: (None, "icloud_unavailable")
        try:
            ctx, _ = make_ctx(extras={"icloud_sync": {}})
            f = self.by_key(self.gather(ctx))["backup"]
            self.assertTrue(f.ok)
        finally:
            selfmonitor._backup_age_h = saved


class LogScanTest(GreenBase):
    def test_matches_single_char_level_format(self):
        selfmonitor.LOGFILE.write_text(
            "2026-07-27 10:00:00,123 I ymir.x | fine\n"
            "2026-07-27 10:00:01,123 E ymir.x | boom happened\n"
            "Traceback (most recent call last):\n"
            "2026-07-27 10:00:02,123 W ymir.x | just a warning\n"
            "old style ERROR literal line\n"
        )
        count, last = selfmonitor._scan_log_errors()
        self.assertEqual(count, 3, "must catch E-lines, tracebacks AND legacy ERROR text")
        self.assertIn("ERROR literal", last)


# --------------------------------------------------------------------------- #
# integrity SEAM
# --------------------------------------------------------------------------- #

class IntegritySeamTest(GreenBase):
    def _install(self, **attrs):
        mod = types.ModuleType("ymir.integrity")
        for k, v in attrs.items():
            setattr(mod, k, v)
        sys.modules["ymir.integrity"] = mod

    def test_absent_module_is_quiet_green(self):
        # ymir.integrity now ships, so simulate a build without it.
        saved = sys.modules.pop("ymir.integrity", None)
        sys.modules["ymir.integrity"] = None  # import raises -> "absent" path
        try:
            f = self.by_key(self.gather())["integrity"]
        finally:
            if saved is not None:
                sys.modules["ymir.integrity"] = saved
            else:
                sys.modules.pop("ymir.integrity", None)
        self.assertTrue(f.ok)
        self.assertIn("not installed", f.detail)

    def test_unarmed_baseline_is_visible_but_never_pages(self):
        # The real ymir.integrity before baseline() is run: red on the status
        # card so it can't be forgotten, but no proactive alert — it recurs
        # every run and telling the owner twice does not arm it.
        class _Rep:
            ok = False
            findings = [types.SimpleNamespace(severity="medium", kind="no_baseline")]

            def summary(self):
                return "integrity: 0 high / 1 medium / 0 low finding(s)"

            def alert_text(self):
                return "Integrity alert: 0 high, 1 medium finding(s)."

        self._install(verify=lambda: _Rep())
        f = self.by_key(self.gather())["integrity"]
        self.assertFalse(f.ok, "unarmed detection must show red on the card")
        self.assertEqual(f.alert, "", "unarmed detection must not page")
        self.assertIn("NOT ARMED", f.detail)

    def test_real_drift_still_pages(self):
        class _Rep:
            ok = False
            findings = [types.SimpleNamespace(severity="high", kind="modified")]

            def summary(self):
                return "integrity: 1 high / 0 medium / 0 low finding(s)"

            def alert_text(self):
                return "Integrity alert: 1 high.\n[HIGH] modified: ymir/plugins/device.py"

        self._install(verify=lambda: _Rep())
        f = self.by_key(self.gather())["integrity"]
        self.assertFalse(f.ok)
        self.assertIn("device.py", f.alert)

    def test_present_module_status_is_consumed(self):
        self._install(selfmonitor_status=lambda: {
            "ok": False, "detail": "config.json drifted from baseline",
            "alert": "integrity: config drift",
        })
        f = self.by_key(self.gather())["integrity"]
        self.assertFalse(f.ok)
        self.assertIn("drifted", f.detail)
        self.assertEqual(f.alert, "integrity: config drift")

    def test_present_module_ok_is_green(self):
        self._install(verify=lambda: {"ok": True, "detail": "42 files verified"})
        f = self.by_key(self.gather())["integrity"]
        self.assertTrue(f.ok)
        self.assertIn("42 files", f.detail)

    def test_crashing_module_is_loud(self):
        def boom():
            raise ValueError("baseline corrupt")
        self._install(verify=boom)
        f = self.by_key(self.gather())["integrity"]
        self.assertFalse(f.ok)
        self.assertIn("CHECK CRASHED", f.detail)

    def test_module_without_known_api_is_quiet(self):
        self._install(something_else=lambda: None)
        f = self.by_key(self.gather())["integrity"]
        self.assertTrue(f.ok)

    def test_sync_entrypoint_runs_off_the_event_loop(self):
        # The real verify() hashes the plugin tree and shells out to git; a
        # bare call would stall the loop, so sync callables go to a thread.
        seen = {}

        def probe():
            seen["thread"] = threading.current_thread()
            return {"ok": True, "detail": "ran in a worker"}

        self._install(verify=probe)
        f = self.by_key(self.gather())["integrity"]
        self.assertTrue(f.ok)
        self.assertIsNot(seen["thread"], threading.main_thread(),
                         "sync verify() must not run on the loop thread")

    def test_async_entrypoint_is_still_awaited(self):
        async def probe():
            return {"ok": True, "detail": "async status consumed"}

        self._install(selfmonitor_status=probe)
        f = self.by_key(self.gather())["integrity"]
        self.assertTrue(f.ok)
        self.assertIn("async status consumed", f.detail)


# --------------------------------------------------------------------------- #
# log error ledger
# --------------------------------------------------------------------------- #

class LedgerTest(unittest.TestCase):
    def setUp(self):
        ymir_log.reset_ledger()
        self.handler = ymir_log._LedgerHandler()
        self.loggers = []

    def tearDown(self):
        for lg, was_propagating in self.loggers:
            lg.removeHandler(self.handler)
            lg.propagate = was_propagating
        ymir_log.reset_ledger()

    def _logger(self, name):
        lg = logging.getLogger(name)
        self.loggers.append((lg, lg.propagate))
        lg.addHandler(self.handler)
        lg.propagate = False
        return lg

    def test_error_from_any_ymir_logger_is_captured(self):
        self._logger("ymir.plugins.whatever").error("it broke")
        led = ymir_log.error_ledger()
        self.assertIn("ymir.plugins.whatever", led)
        self.assertEqual(led["ymir.plugins.whatever"]["errors"], 1)
        self.assertIn("it broke", led["ymir.plugins.whatever"]["last_msg"])

    def test_warning_allowlist(self):
        self._logger("ymir.transports.imessage").warning("chat.db error, will reconnect")
        self._logger("ymir.plugins.random").warning("meh")
        led = ymir_log.error_ledger()
        self.assertIn("ymir.transports.imessage", led)
        self.assertEqual(led["ymir.transports.imessage"]["warnings"], 1)
        self.assertNotIn("ymir.plugins.random", led)

    def test_info_never_captured(self):
        self._logger("ymir.transports.imessage").info("all good")
        self.assertEqual(ymir_log.error_ledger(), {})

    def test_secret_scrubbing(self):
        token = "sk_" + "A1b2" * 12
        self._logger("ymir.brain").error("auth failed with %s", token)
        led = ymir_log.error_ledger()
        self.assertNotIn(token, led["ymir.brain"]["last_msg"])
        self.assertIn("[redacted]", led["ymir.brain"]["last_msg"])

    def test_errors_since_filters_by_time(self):
        lg = self._logger("ymir.scheduler")
        lg.error("old failure")
        cutoff = time.time() + 0.05
        self.assertEqual(ymir_log.errors_since(cutoff), {})
        time.sleep(0.06)
        lg.error("new failure")
        self.assertIn("ymir.scheduler", ymir_log.errors_since(cutoff))

    def test_ledger_bounds_distinct_keys(self):
        for i in range(ymir_log._LEDGER_MAX_KEYS + 10):
            lg = self._logger(f"ymir.k{i}")
            lg.error("x")
        led = ymir_log.error_ledger()
        self.assertLessEqual(len(led), ymir_log._LEDGER_MAX_KEYS + 1)
        self.assertIn(ymir_log._OVERFLOW_KEY, led)

    def test_bad_format_args_never_raise(self):
        self._logger("ymir.x").error("bad %d", "not-an-int")
        self.assertIn("ymir.x", ymir_log.error_ledger())

    def test_scrub_keeps_paths(self):
        s = ymir_log.scrub("open failed /Users/you/ymir/data/ymir.log now")
        self.assertIn("/Users/you/ymir/data/ymir.log", s)


# --------------------------------------------------------------------------- #
# _reconcile: debounce + recovery + anti-flap
# --------------------------------------------------------------------------- #

class ReconcileTest(unittest.TestCase):
    def test_new_problem_alerts_once_then_debounces(self):
        state = {}
        red = [Finding("disk", "Disk", False, "low", alert="disk low!")]
        now = time.time()
        self.assertEqual(_reconcile(red, state, 6.0, now), ["disk low!"])
        self.assertEqual(_reconcile(red, state, 6.0, now + 60), [])

    def test_realerts_after_cooldown(self):
        state = {}
        red = [Finding("disk", "Disk", False, "low", alert="disk low!")]
        now = time.time()
        _reconcile(red, state, 6.0, now)
        out = _reconcile(red, state, 6.0, now + 6 * 3600 + 1)
        self.assertEqual(out, ["disk low!"])

    def test_recovery_note_once(self):
        state = {}
        now = time.time()
        _reconcile([Finding("disk", "Disk", False, "low", alert="disk low!")], state, 6.0, now)
        green = [Finding("disk", "Disk", True, "fine again")]
        out = _reconcile(green, state, 6.0, now + 60)
        self.assertEqual(len(out), 1)
        self.assertIn("recovered", out[0])
        self.assertEqual(_reconcile(green, state, 6.0, now + 120), [])

    def test_err_keys_hold_recovery_until_cooldown(self):
        state = {}
        now = time.time()
        red = [Finding("err:x", "Errors: x", False, "boom", alert="x errors")]
        _reconcile(red, state, 6.0, now)
        green = [Finding("err:x", "Errors: x", True, "quiet")]
        # within cooldown: no recovery yet, marker intact (anti-flap)
        self.assertEqual(_reconcile(green, state, 6.0, now + 1800), [])
        self.assertTrue(state["checks"]["err:x"]["alerted_at"])
        # after cooldown: one recovery
        out = _reconcile(green, state, 6.0, now + 6 * 3600 + 1)
        self.assertEqual(len(out), 1)
        self.assertIn("recovered", out[0])

    def test_red_without_alert_text_stays_silent_and_starts_no_cooldown(self):
        # A red finding that carries no alert text is deliberately silent
        # (_integrity_finding builds exactly one, kinds == {"no_baseline"}).
        # Stamping it bought the full cooldown for a page nobody composed, and
        # the next run's REAL alert on the same key was swallowed on arrival.
        state = {}
        now = time.time()
        out = _reconcile([Finding("x", "X", False, "d")], state, 6.0, now)
        self.assertEqual(out, [])
        self.assertIsNone(
            state["checks"]["x"].get("alerted_at"),
            "a finding that raised no page must buy no silence for the next one",
        )

        # One minute later the same key produces a real alert. It must fire now,
        # not six hours from now.
        loud = [Finding("x", "X", False, "d", alert="x is tampered with")]
        self.assertEqual(
            _reconcile(loud, state, 6.0, now + 60), ["x is tampered with"],
            "the silent red suppressed a real alert on the same key",
        )
        self.assertEqual(state["checks"]["x"]["alerted_at"], now + 60)

    def test_a_silent_red_going_green_emits_no_false_all_clear(self):
        # The mirror of the rule above: nothing was announced, so there is
        # nothing to announce the end of.
        state = {}
        now = time.time()
        _reconcile([Finding("x", "X", False, "d")], state, 6.0, now)
        self.assertEqual(
            _reconcile([Finding("x", "X", True, "fine")], state, 6.0, now + 60), [],
            "an all-clear for a page that was never sent is a false statement",
        )


# --------------------------------------------------------------------------- #
# GAP D end-to-end: ledger -> _run_check -> notify, debounced, with recovery
# --------------------------------------------------------------------------- #

class EscalationTest(GreenBase):
    def setUp(self):
        super().setUp()
        self.handler = ymir_log._LedgerHandler()
        self.lg = logging.getLogger("ymir.transports.imessage")
        self.lg.addHandler(self.handler)
        self.lg.propagate = False

    def tearDown(self):
        self.lg.removeHandler(self.handler)
        self.lg.propagate = True
        super().tearDown()

    def test_send_failure_reaches_user_once(self):
        ctx, sent = make_ctx()
        plugin = SelfMonitorPlugin()
        self.lg.error("send_text failed: osascript exploded")
        run(plugin._run_check(ctx))
        self.assertEqual(len(sent), 1)
        self.assertIn("transports.imessage", sent[0][1])
        self.assertIn("osascript exploded", sent[0][1])
        # same errors, next window: nothing new, within anti-flap hold -> silent
        run(plugin._run_check(ctx))
        self.assertEqual(len(sent), 1)

    def test_repeat_errors_within_cooldown_stay_quiet(self):
        ctx, sent = make_ctx()
        plugin = SelfMonitorPlugin()
        self.lg.error("send_text failed: 1")
        run(plugin._run_check(ctx))
        self.lg.error("send_text failed: 2")
        run(plugin._run_check(ctx))
        self.assertEqual(len(sent), 1, "same source within cooldown must not re-buzz")

    def test_recovery_after_cooldown(self):
        ctx, sent = make_ctx(extras={"icloud_sync": {"enabled": False},
                                     "selfmonitor": {"alert_cooldown_hours": 0}})
        plugin = SelfMonitorPlugin()
        self.lg.error("send_text failed: once")
        run(plugin._run_check(ctx))
        self.assertEqual(len(sent), 1)
        run(plugin._run_check(ctx))  # quiet window, cooldown 0 -> recovery fires
        self.assertEqual(len(sent), 2)
        self.assertIn("recovered", sent[1][1])

    def test_warnings_below_threshold_do_not_alert(self):
        ctx, sent = make_ctx()
        plugin = SelfMonitorPlugin()
        self.lg.warning("chat.db error, will reconnect: locked")
        run(plugin._run_check(ctx))
        self.assertEqual(sent, [])

    def test_warning_burst_alerts(self):
        ctx, sent = make_ctx()
        plugin = SelfMonitorPlugin()
        for i in range(selfmonitor.WARN_ESCALATE_THRESHOLD):
            self.lg.warning("chat.db error, will reconnect: %d", i)
        run(plugin._run_check(ctx))
        self.assertEqual(len(sent), 1)
        self.assertIn("warning(s)", sent[0][1])

    def test_error_sources_are_capped_per_run(self):
        ctx, sent = make_ctx()
        plugin = SelfMonitorPlugin()
        extra = []
        try:
            for i in range(selfmonitor.MAX_ERR_FINDINGS + 3):
                lg = logging.getLogger(f"ymir.src{i}")
                lg.addHandler(self.handler)
                lg.propagate = False
                extra.append(lg)
                lg.error("boom %d", i)
            run(plugin._run_check(ctx))
            self.assertEqual(len(sent), 1)
            text = sent[0][1]
            # capped findings + one folded summary, never a storm
            self.assertLessEqual(text.count("⚠️"), selfmonitor.MAX_ERR_FINDINGS + 1)
            self.assertIn("more source(s)", text)
        finally:
            for lg in extra:
                lg.removeHandler(self.handler)
                lg.propagate = True

    def test_no_chat_identifier_logs_instead_of_crashing(self):
        ctx, sent = make_ctx(chat_identifier="")
        plugin = SelfMonitorPlugin()
        self.lg.error("send_text failed: x")
        run(plugin._run_check(ctx))  # must not raise
        self.assertEqual(sent, [])

    def test_state_survives_round_trip(self):
        ctx, sent = make_ctx()
        plugin = SelfMonitorPlugin()
        self.lg.error("send_text failed: x")
        run(plugin._run_check(ctx))
        raw = json.loads(selfmonitor.STATE.read_text())
        self.assertIn("checks", raw)
        self.assertIn("sentry_seen", raw)
        self.assertIn("ymir.transports.imessage", raw["sentry_seen"])


# --------------------------------------------------------------------------- #
# plugin surface
# --------------------------------------------------------------------------- #

class PluginSurfaceTest(GreenBase):
    def test_handle_returns_card(self):
        ctx, _ = make_ctx()
        reply = run(SelfMonitorPlugin().handle(
            Message(chat_id="c", text="selfcheck", source="imessage"), {}, ctx))
        self.assertIn("Ymir self-check", reply.text)

    def test_disabled_short_circuits(self):
        ctx, _ = make_ctx(extras={"selfmonitor": {"enabled": False}})
        reply = run(SelfMonitorPlugin().handle(
            Message(chat_id="c", text="selfcheck", source="imessage"), {}, ctx))
        self.assertIn("disabled", reply.text)

    def test_startup_registers_job(self):
        ctx, _ = make_ctx()
        run(SelfMonitorPlugin().startup(ctx))
        self.assertIn("self_check", ctx.scheduler.jobs)

    def test_startup_disabled_registers_nothing(self):
        ctx, _ = make_ctx(extras={"selfmonitor": {"enabled": False}})
        run(SelfMonitorPlugin().startup(ctx))
        self.assertEqual(ctx.scheduler.jobs, {})


# --------------------------------------------------------------------------- #
# scheduler observability hooks
# --------------------------------------------------------------------------- #

class SchedulerHooksTest(unittest.TestCase):
    def setUp(self):
        import ymir.scheduler as sched_mod
        self.sched_mod = sched_mod
        self._tmp = Path(tempfile.mkdtemp(prefix="sched-test-"))
        self._orig_state = sched_mod.STATE
        self._orig_timeout = sched_mod.JOB_TIMEOUT_S
        sched_mod.STATE = self._tmp / "schedule.json"
        sched_mod.JOB_TIMEOUT_S = 0.05

    def tearDown(self):
        self.sched_mod.STATE = self._orig_state
        self.sched_mod.JOB_TIMEOUT_S = self._orig_timeout

    def test_failures_and_tick_recorded_without_killing_loop(self):
        sched = self.sched_mod.Scheduler()

        async def bad_job():
            raise ValueError("job exploded")

        async def slow_job():
            await asyncio.sleep(1.0)

        ran = []

        async def good_job():
            ran.append(1)

        sched.register("bad", bad_job, every_hours=0)
        sched.register("slow", slow_job, every_hours=0)
        sched.register("good", good_job, every_hours=0)

        async def drive():
            task = asyncio.create_task(sched.run())
            for _ in range(100):
                await asyncio.sleep(0.02)
                if len(sched.job_failures) >= 2 and ran:
                    break
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

        asyncio.run(drive())
        self.assertGreater(sched.last_tick, 0, "loop tick must be stamped")
        self.assertIn("bad", sched.job_failures)
        self.assertIn("ValueError", sched.job_failures["bad"]["last_error"])
        self.assertIn("slow", sched.job_failures)
        self.assertIn("timeout", sched.job_failures["slow"]["last_error"])
        self.assertEqual(ran, [1], "other jobs must still run after failures")


# --------------------------------------------------------------------------- #
# network-outage awareness: all-net job failures + a down probe == ONE story
# --------------------------------------------------------------------------- #

class OfflineAwarenessTest(GreenBase):
    """The scheduler check must tell "the internet is out" apart from "my jobs
    are broken": only when EVERY recent failure looks like a network error AND
    the direct probe agrees does the offline finding fire instead of per-job
    scheduler trouble. The probe is a real socket dial, so it is always patched
    here — these tests must never touch the network."""

    # realistic last_error strings that must match _NET_ERR_RE
    _DNS_ERR = ("RuntimeError: likes fetch failed: Failed to resolve "
                "'api-v2.soundcloud.com' (nodename nor servname provided)")
    _TIMEOUT_ERR = "BrainError: request timed out"

    def setUp(self):
        super().setUp()
        # park the real probe in _saved so GreenBase.tearDown restores it no
        # matter what each test assigns over it
        self._saved["_net_down"] = selfmonitor._net_down

    def _ctx_with_failures(self, failures):
        sch = FakeScheduler()
        sch.job_failures = failures
        return make_ctx(scheduler=sch)[0]

    def test_all_net_failures_while_down_is_one_offline_story(self):
        selfmonitor._net_down = lambda: True
        now = time.time()
        ctx = self._ctx_with_failures({
            "soundcloud_watch": {"count": 1, "last_ts": now - 60,
                                 "last_error": self._DNS_ERR},
            "worldbrief": {"count": 2, "last_ts": now - 120,
                           "last_error": self._TIMEOUT_ERR},
        })
        by = self.by_key(self.gather(ctx))
        off = by["offline"]
        self.assertFalse(off.ok, "offline finding must go red while the net is down")
        self.assertIn("📵", off.alert)
        sch_f = by["scheduler"]
        self.assertTrue(sch_f.ok,
                        f"net-only failures must NOT be scheduler trouble: {sch_f.detail}")
        self.assertNotIn("job failure(s)", sch_f.alert)

    def test_net_looking_failures_while_online_stay_scheduler_trouble(self):
        # same failure shapes, but the probe says we're online -> the errors
        # are the jobs' own problem: per-job alert, offline stays green
        selfmonitor._net_down = lambda: False
        now = time.time()
        ctx = self._ctx_with_failures({
            "soundcloud_watch": {"count": 1, "last_ts": now - 60,
                                 "last_error": self._DNS_ERR},
            "worldbrief": {"count": 2, "last_ts": now - 120,
                           "last_error": self._TIMEOUT_ERR},
        })
        by = self.by_key(self.gather(ctx))
        sch_f = by["scheduler"]
        self.assertFalse(sch_f.ok)
        self.assertIn("soundcloud_watch", sch_f.alert)
        self.assertIn("worldbrief", sch_f.alert)
        off = by["offline"]
        self.assertTrue(off.ok)
        self.assertIn("reachable", off.detail)

    def test_mixed_failures_never_dial_the_probe(self):
        # one net error + one plain bug: not an outage story, and the probe
        # must not even be consulted — raising proves it was never called
        # (a call would surface as a CHECK CRASHED scheduler finding)
        def must_not_probe():
            raise AssertionError("_net_down must not be called for mixed failures")
        selfmonitor._net_down = must_not_probe
        now = time.time()
        ctx = self._ctx_with_failures({
            "soundcloud_watch": {"count": 1, "last_ts": now - 60,
                                 "last_error": self._DNS_ERR},
            "weeklypost": {"count": 1, "last_ts": now - 30,
                           "last_error": "ValueError: boom"},
        })
        by = self.by_key(self.gather(ctx))
        off = by["offline"]
        self.assertTrue(off.ok, "mixed failures must not be reported as an outage")
        sch_f = by["scheduler"]
        self.assertFalse(sch_f.ok)
        self.assertNotIn("CHECK CRASHED", sch_f.detail)
        self.assertIn("job failure(s)", sch_f.alert)

    def test_scheduler_timeout_kill_counts_as_net_error(self):
        # a job hung on a dead socket is killed BY THE SCHEDULER, whose
        # signature carries no socket-error text — it must still count toward
        # "all recent failures look like the network", or one hung job breaks
        # the one-story suppression and per-job trouble alerts fire anyway
        sig = f"timeout after {ymir_scheduler.JOB_TIMEOUT_S:.0f}s"
        self.assertIsNotNone(selfmonitor._NET_ERR_RE.search(sig),
                             f"_NET_ERR_RE must match {sig!r}")
        selfmonitor._net_down = lambda: True
        now = time.time()
        ctx = self._ctx_with_failures({
            "soundcloud_likes": {"count": 1, "last_ts": now - 60,
                                 "last_error": sig},
            "worldbrief": {"count": 1, "last_ts": now - 120,
                           "last_error": self._DNS_ERR},
        })
        by = self.by_key(self.gather(ctx))
        self.assertFalse(by["offline"].ok,
                         "a scheduler-killed hung job must not break the outage story")
        self.assertTrue(by["scheduler"].ok, by["scheduler"].detail)

    def test_sustained_outage_holds_red_without_flapping(self):
        # THE flap bug: self_check runs every 30m but a failing job retries on
        # its own (slower) cadence, so most outage passes see new_fail == 0.
        # The offline finding must stay red across those quiet passes — no
        # false "recovered" note, no re-armed 📵 — until the probe actually
        # sees the network back, and recovery is exactly ONE note.
        selfmonitor._net_down = lambda: True
        now = time.time()
        sch = FakeScheduler()
        sch.job_failures = {
            "market_watch": {"count": 1, "last_ts": now - 60,
                             "last_error": self._DNS_ERR},
        }
        ctx, sent = make_ctx(scheduler=sch)
        plugin = SelfMonitorPlugin()

        run(plugin._run_check(ctx))  # outage declared
        self.assertEqual(len(sent), 1)
        self.assertIn("📵", sent[0][1])

        # quiet passes: no new failures, probe still down -> total silence
        run(plugin._run_check(ctx))
        run(plugin._run_check(ctx))
        self.assertEqual(len(sent), 1, f"outage must not flap: {sent[1:]}")
        st = json.loads(selfmonitor.STATE.read_text())
        self.assertTrue(st["checks"]["offline"]["down"], "outage must persist in state")
        self.assertTrue(st["checks"]["offline"]["alerted_at"],
                        "cooldown marker must survive quiet passes")

        # the next watch-cycle failure mid-outage: still ONE story, no re-buzz
        sch.job_failures["market_watch"] = {
            "count": 2, "last_ts": time.time(), "last_error": self._DNS_ERR,
        }
        run(plugin._run_check(ctx))
        self.assertEqual(len(sent), 1, "mid-outage failures must not re-arm the alert")

        # network back: exactly one recovered note, then silence
        selfmonitor._net_down = lambda: False
        run(plugin._run_check(ctx))
        self.assertEqual(len(sent), 2)
        self.assertIn("recovered", sent[1][1])
        self.assertIn("Network", sent[1][1])
        run(plugin._run_check(ctx))
        self.assertEqual(len(sent), 2, "recovery must be exactly one note")
        st = json.loads(selfmonitor.STATE.read_text())
        self.assertFalse(st["checks"]["offline"]["down"])

    def test_offline_recovery_sends_one_note(self):
        # a previously-alerted outage + a green Network finding -> exactly one
        # "recovered" note, then silence ("offline" is not an err:* key, so
        # recovery is not held for the anti-flap cooldown)
        now = time.time()
        state = {"checks": {"offline": {"alerted_at": now - 3600}}}
        green = [Finding("offline", "Network", True, "reachable")]
        out = _reconcile(green, state, 6.0, now)
        self.assertEqual(len(out), 1)
        self.assertIn("recovered", out[0])
        self.assertIn("Network", out[0])
        self.assertEqual(_reconcile(green, state, 6.0, now + 60), [])


class NetProbeTargetsTest(GreenBase):
    """_net_down itself must not hinge on a single provider: a filter that
    blocks one raw-IP target while general connectivity works must NOT read as
    an outage (which would suppress per-job detail and, with the sticky outage
    mechanism, persist a false 'down'). Sockets are always faked here — these
    tests must never touch the network."""

    class _FakeSocket:
        """Stands in for the socket module inside selfmonitor: dials succeed
        only for hosts in `up`, getaddrinfo per `dns_ok`."""

        def __init__(self, up, dns_ok=True):
            self._up = set(up)
            self._dns_ok = dns_ok
            self.dialed = []

        def create_connection(self, addr, timeout=None):
            self.dialed.append(addr[0])
            if addr[0] not in self._up:
                raise OSError(f"[fake] connect to {addr[0]} blocked")
            return types.SimpleNamespace(close=lambda: None)

        def getaddrinfo(self, host, port):
            if not self._dns_ok:
                raise OSError("[fake] resolve failed")
            return []

    def setUp(self):
        super().setUp()
        # park the real module in _saved so GreenBase.tearDown restores it
        self._saved["socket"] = selfmonitor.socket

    def test_probes_multiple_independent_targets(self):
        targets = selfmonitor._NET_PROBE_TARGETS
        self.assertGreaterEqual(len(targets), 2,
                                "probe must dial 2+ independent raw-IP targets")
        self.assertGreaterEqual(len({h for h, _ in targets}), 2)

    def test_one_target_blocked_is_not_offline(self):
        # first target firewalled, second reachable, DNS fine -> online, so
        # per-job failure alerts keep their detail instead of the 📵 story
        first, second = (h for h, _ in selfmonitor._NET_PROBE_TARGETS[:2])
        fake = self._FakeSocket(up={second})
        selfmonitor.socket = fake
        self.assertFalse(selfmonitor._net_down(),
                         f"{first} alone being blocked must not mean offline")
        self.assertIn(second, fake.dialed, "must fall through to the next target")

    def test_all_targets_down_is_offline(self):
        fake = self._FakeSocket(up=set())
        selfmonitor.socket = fake
        self.assertTrue(selfmonitor._net_down())
        # every target was actually tried before declaring the outage
        self.assertEqual(fake.dialed,
                         [h for h, _ in selfmonitor._NET_PROBE_TARGETS])

    def test_dial_up_but_dns_dead_is_offline(self):
        # raw IP reachable but resolution broken: still (correctly) offline
        first = selfmonitor._NET_PROBE_TARGETS[0][0]
        selfmonitor.socket = self._FakeSocket(up={first}, dns_ok=False)
        self.assertTrue(selfmonitor._net_down())


if __name__ == "__main__":
    unittest.main()
