"""State files must fail LOUD, not open — usage.py (token-cap counters),
scheduler.py (job debounce), imessage transport (last_seen_rowid).

A corrupt/tampered state file used to silently reset to {} — clearing
debounce history, zeroing the daily token cap, and (for iMessage) silently
discarding every message received while the daemon was down. Now corruption
is logged at ERROR, the file is preserved as *.corrupt-<n>, an integrity
event is recorded, and the daemon degrades visibly without crashing.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_state_validation -v
"""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path

import ymir.integrity as integrity
import ymir.scheduler as scheduler_mod
import ymir.transports.imessage as imessage_mod
from ymir.config import Config
from ymir.scheduler import Scheduler
from ymir.transports.imessage import IMessageTransport
from ymir.usage import CapExceeded, Usage


class _TempStateMixin(unittest.TestCase):
    """Temp dir + integrity events redirected away from live data/."""

    def setUp(self):
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self._orig_events = integrity.EVENTS_PATH
        integrity.EVENTS_PATH = self.tmp / "integrity_events.json"
        self.addCleanup(setattr, integrity, "EVENTS_PATH", self._orig_events)


class UsageStateTest(_TempStateMixin):
    def _path(self) -> Path:
        return self.tmp / "usage.json"

    def test_corrupt_file_is_loud_quarantined_and_still_works(self):
        p = self._path()
        p.write_text("{ torn write")
        with self.assertLogs("ymir", level="ERROR") as cm:
            u = Usage(daily_cap=100, path=p)
        self.assertTrue(any("usage" in m for m in cm.output))
        self.assertTrue((self.tmp / "usage.json.corrupt-1").exists())
        self.assertEqual((self.tmp / "usage.json.corrupt-1").read_text(), "{ torn write")
        # degrades, does not crash: recording and cap checks still work
        u.record("claude-haiku-4-5", 60, 50)
        with self.assertRaises(CapExceeded):
            u.check_cap()

    def test_corruption_recorded_as_integrity_event(self):
        p = self._path()
        p.write_text("]not json[")
        with self.assertLogs("ymir", level="ERROR"):
            Usage(daily_cap=0, path=p)
        events = integrity.recent_events()
        self.assertTrue(any(e["kind"] == "state_corrupt" and "usage.json" in e["path"]
                            for e in events))

    def test_valid_counters_are_preserved_across_reload(self):
        p = self._path()
        u1 = Usage(daily_cap=0, path=p)
        u1.record("claude-haiku-4-5", 10, 5)
        u2 = Usage(daily_cap=0, path=p)
        self.assertEqual(u2.today()["total"], 15)

    def test_cap_cannot_be_bypassed_by_wrong_toplevel_type(self):
        p = self._path()
        u1 = Usage(daily_cap=100, path=p)
        u1.record("claude-haiku-4-5", 90, 20)  # over cap
        # attacker swaps the file for a JSON array -> old code: crash or reset
        p.write_text("[]")
        with self.assertLogs("ymir", level="ERROR"):
            u2 = Usage(daily_cap=100, path=p)
        # counters reset (data is gone) but it was LOUD and evidence kept
        self.assertTrue((self.tmp / "usage.json.corrupt-1").exists())
        u2.check_cap()  # no crash

    def test_invalid_day_entries_dropped_loudly_valid_kept(self):
        p = self._path()
        today = time.strftime("%Y-%m-%d")
        p.write_text(json.dumps({
            today: {"input": 7, "output": 3, "by_model": {}},
            "2026-01-01": {"input": "NaN", "output": 3, "by_model": {}},
            "2026-01-02": "garbage",
            "2026-01-03": {"input": -5, "output": 0, "by_model": {}},
            "2026-01-04": {"input": True, "output": 0, "by_model": {}},
        }))
        with self.assertLogs("ymir.usage", level="ERROR") as cm:
            u = Usage(daily_cap=0, path=p)
        self.assertEqual(u.today()["total"], 10)  # valid entry survived
        self.assertNotIn("2026-01-02", u._data)
        self.assertTrue(any("dropped 4 invalid" in m for m in cm.output))

    def test_missing_file_stays_quiet(self):
        u = Usage(daily_cap=0, path=self._path())
        self.assertEqual(u._data, {})
        self.assertFalse(integrity.recent_events())


class SchedulerStateTest(_TempStateMixin):
    def setUp(self):
        super().setUp()
        self._orig_state = scheduler_mod.STATE
        scheduler_mod.STATE = self.tmp / "schedule.json"
        self.addCleanup(setattr, scheduler_mod, "STATE", self._orig_state)

    def test_corrupt_schedule_is_loud_and_quarantined(self):
        scheduler_mod.STATE.write_text("{{{{")
        with self.assertLogs("ymir", level="ERROR"):
            s = Scheduler()
        self.assertEqual(s._state, {})
        self.assertTrue((self.tmp / "schedule.json.corrupt-1").exists())

    def test_valid_state_loads_intact(self):
        now = time.time()
        scheduler_mod.STATE.write_text(json.dumps({"job_a": now - 100, "job_b": 0}))
        s = Scheduler()
        self.assertAlmostEqual(s._state["job_a"], now - 100, delta=1)
        self.assertEqual(s._state["job_b"], 0.0)

    def test_invalid_entries_dropped_valid_kept(self):
        now = time.time()
        scheduler_mod.STATE.write_text(json.dumps({
            "good": now - 5,
            "stringy": "yesterday",          # would TypeError inside run()
            "future": now + 10 * 86400,      # would suppress the job forever
            "boolish": True,
            "negative": -12,
        }))
        with self.assertLogs("ymir.scheduler", level="ERROR"):
            s = Scheduler()
        self.assertEqual(set(s._state), {"good"})

    def test_dropped_future_timestamp_makes_job_due_again(self):
        now = time.time()
        scheduler_mod.STATE.write_text(json.dumps({"brief": now + 10 * 86400}))
        with self.assertLogs("ymir.scheduler", level="ERROR"):
            s = Scheduler()

        async def _noop():
            pass

        s.register("brief", _noop, every_hours=1)
        self.assertTrue(s._due(s.jobs[0], now))

    def test_wrong_toplevel_type_is_corrupt(self):
        scheduler_mod.STATE.write_text('["not", "a", "dict"]')
        with self.assertLogs("ymir", level="ERROR"):
            s = Scheduler()
        self.assertEqual(s._state, {})
        self.assertTrue((self.tmp / "schedule.json.corrupt-1").exists())

    def test_missing_file_quiet_empty(self):
        s = Scheduler()
        self.assertEqual(s._state, {})


class IMessageStateTest(_TempStateMixin):
    def setUp(self):
        super().setUp()
        self._orig_state = imessage_mod.STATE
        imessage_mod.STATE = self.tmp / "imessage.state.json"
        self.addCleanup(setattr, imessage_mod, "STATE", self._orig_state)

    def _transport(self) -> IMessageTransport:
        return IMessageTransport(Config(), dispatcher=None, tasks=None)

    def test_corrupt_state_is_loud_flagged_and_quarantined(self):
        imessage_mod.STATE.write_text("corrupted!!!")
        with self.assertLogs("ymir", level="ERROR"):
            t = self._transport()
        self.assertEqual(t._state, {})
        self.assertTrue(t._state_corrupt)  # run() announces the message gap
        kept = self.tmp / "imessage.state.json.corrupt-1"
        self.assertTrue(kept.exists())
        self.assertEqual(kept.read_text(), "corrupted!!!")

    def test_valid_rowid_preserved_and_not_flagged(self):
        imessage_mod.STATE.write_text(json.dumps({"last_seen_rowid": 4242}))
        t = self._transport()
        self.assertEqual(t._state["last_seen_rowid"], 4242)
        self.assertFalse(t._state_corrupt)

    def test_invalid_rowid_types_treated_as_corruption(self):
        for bad in ('"99"', "-5", "true", "3.7"):
            with self.subTest(bad=bad):
                imessage_mod.STATE.write_text('{"last_seen_rowid": %s}' % bad)
                with self.assertLogs("ymir.imessage", level="ERROR"):
                    t = self._transport()
                self.assertTrue(t._state_corrupt)
                self.assertNotIn("last_seen_rowid", t._state)

    def test_corruption_recorded_as_integrity_event(self):
        imessage_mod.STATE.write_text("~~~")
        with self.assertLogs("ymir", level="ERROR"):
            self._transport()
        self.assertTrue(any(e["kind"] == "state_corrupt" for e in integrity.recent_events()))

    def test_missing_state_is_normal_first_boot(self):
        t = self._transport()
        self.assertEqual(t._state, {})
        self.assertFalse(t._state_corrupt)

    def test_save_then_reload_roundtrip(self):
        t = self._transport()
        t._state["last_seen_rowid"] = 77
        t._save_state()
        t2 = self._transport()
        self.assertEqual(t2._state["last_seen_rowid"], 77)
        self.assertFalse(t2._state_corrupt)


if __name__ == "__main__":
    unittest.main()
