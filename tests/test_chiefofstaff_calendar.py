"""Tests for chiefofstaff's host-aware calendar read (2026-08-11).

On the MacBook fallback host Calendar.app is not running, so morningbrief's
_todays_events raises AppleScript -600 and the chief's 18:00 plan silently
dropped the calendar section — degraded output presented as complete, because
the synthesis prompt orders the model to "never note missing data". Two fixes
under test:

  1. _calendar_events: on a "not running" (-600) failure, launch Calendar in
     the background (`open -gja`, not an Apple event, so no new TCC surface)
     and retry EXACTLY once. Any other error, including AutomationDenied,
     passes through untouched, and a healthy first read never launches
     anything — the Studio path stays byte-identical.

  2. Honest degradation: gather_signals now reports which sources FAILED
     (distinct from merely empty), and the owner-visible paths append a
     fixed, deterministic note when calendar is among them — appended OUTSIDE
     the LLM, so the "never note missing data" prompt rule cannot suppress it.

Offline and deterministic. No test runs osascript, launches an app, sleeps,
or touches the brain.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_chiefofstaff_calendar -v
"""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ymir.events import Message
from ymir.plugins import chiefofstaff
from ymir.plugins.base import Context
from ymir.plugins.chiefofstaff import (
    _CAL_UNAVAILABLE_NOTE,
    ChiefOfStaffPlugin,
    _calendar_events,
    gather_signals,
)
from ymir.plugins.icloud import AutomationDenied

#: The exact failure seen live (data/ymir.log, 2026-08-10 18:00:33).
_NOT_RUNNING_MSG = (
    "181:524: execution error: Calendar got an error:"
    " Application isn't running. (-600)"
)


class FakeTasks:
    async def run_sync(self, fn, *args, **kwargs):
        return fn(*args, **kwargs)


def make_ctx(extras=None, notify=None):
    async def _drop(chat_id, reply):
        return None

    return Context(
        config=None, brain=None, memory=None, tasks=FakeTasks(),
        notify=notify or _drop, scheduler=None, extras=extras or {},
    )


# --------------------------------------------------------------------------- #
# the launch-and-retry read
# --------------------------------------------------------------------------- #

class CalendarRetryTest(unittest.TestCase):
    """_calendar_events: one launch, one retry, only on 'not running'."""

    def _run(self, outcomes):
        """Drive _calendar_events with scripted _todays_events outcomes.
        Returns (result_or_exception, read_count, launch_count)."""
        reads = []
        launches = []

        def fake_events():
            reads.append(1)
            outcome = outcomes[len(reads) - 1]
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        with mock.patch.object(chiefofstaff, "_todays_events", fake_events), \
                mock.patch.object(chiefofstaff, "_launch_calendar",
                                  lambda: launches.append(1)), \
                mock.patch.object(chiefofstaff.time, "sleep", lambda s: None):
            try:
                result = _calendar_events()
            except Exception as e:  # noqa: BLE001 — the test inspects it
                result = e
        return result, len(reads), len(launches)

    def test_not_running_launches_then_retries_exactly_once(self):
        result, reads, launches = self._run(
            [RuntimeError(_NOT_RUNNING_MSG), "Home | Dinner | tonight"]
        )
        self.assertEqual(result, "Home | Dinner | tonight")
        self.assertEqual(reads, 2)
        self.assertEqual(launches, 1)

    def test_a_second_failure_reraises_and_never_loops(self):
        result, reads, launches = self._run(
            [RuntimeError(_NOT_RUNNING_MSG), RuntimeError(_NOT_RUNNING_MSG)]
        )
        self.assertIsInstance(result, RuntimeError)
        self.assertIn("-600", str(result))
        self.assertEqual(reads, 2)
        self.assertEqual(launches, 1)

    def test_an_unrelated_error_does_not_launch_anything(self):
        result, reads, launches = self._run(
            [RuntimeError("execution error: something else entirely (-1728)")]
        )
        self.assertIsInstance(result, RuntimeError)
        self.assertEqual(reads, 1)
        self.assertEqual(launches, 0)

    def test_automation_denied_passes_straight_through(self):
        result, reads, launches = self._run([AutomationDenied("Calendar")])
        self.assertIsInstance(result, AutomationDenied)
        self.assertEqual(reads, 1)
        self.assertEqual(launches, 0)

    def test_a_healthy_read_is_untouched(self):
        """Studio path: Calendar answers first try — no launch, no retry."""
        result, reads, launches = self._run(["Work | Standup | 9am"])
        self.assertEqual(result, "Work | Standup | 9am")
        self.assertEqual(reads, 1)
        self.assertEqual(launches, 0)


class LaunchCommandTest(unittest.TestCase):
    def test_open_gja_background_launch_bounded_by_a_timeout(self):
        """open(1), hidden+background, no Apple event, and never unbounded."""
        with mock.patch.object(chiefofstaff.subprocess, "run") as run:
            chiefofstaff._launch_calendar()
        args, kwargs = run.call_args
        self.assertEqual(args[0], ["open", "-gja", "Calendar"])
        self.assertLessEqual(kwargs.get("timeout", float("inf")), 30)


# --------------------------------------------------------------------------- #
# gather_signals — failures are reported, not silently dropped
# --------------------------------------------------------------------------- #

class GatherSignalsFailureTest(unittest.TestCase):
    def _gather(self, cal):
        with mock.patch.object(chiefofstaff, "_calendar_events", cal), \
                mock.patch.object(chiefofstaff, "_reminders",
                                  lambda: "call the bank"), \
                mock.patch.object(chiefofstaff, "_health_block", lambda d: ""), \
                mock.patch.object(chiefofstaff, "_finance_block", lambda: ""), \
                mock.patch.object(chiefofstaff, "_habits_block", lambda: ""):
            return asyncio.run(gather_signals(make_ctx(), "owner-chat"))

    def test_a_failed_source_lands_in_the_failed_set(self):
        def boom():
            raise RuntimeError(_NOT_RUNNING_MSG)

        bundle, failed = self._gather(boom)
        self.assertNotIn("calendar", bundle)
        self.assertIn("calendar", failed)
        self.assertEqual(bundle.get("reminders"), "call the bank")
        self.assertNotIn("reminders", failed)

    def test_no_failures_means_an_empty_set(self):
        bundle, failed = self._gather(lambda: "Home | Dinner | tonight")
        self.assertEqual(failed, set())
        self.assertEqual(bundle.get("calendar"), "Home | Dinner | tonight")

    def test_an_empty_source_is_not_a_failure(self):
        """Nothing on the calendar is an answer, not an outage — no note."""
        bundle, failed = self._gather(lambda: "")
        self.assertNotIn("calendar", bundle)
        self.assertEqual(failed, set())

    def test_automation_denied_is_also_reported(self):
        def denied():
            raise AutomationDenied("Calendar")

        _, failed = self._gather(denied)
        self.assertIn("calendar", failed)


# --------------------------------------------------------------------------- #
# the degradation note — deterministic, outside the LLM
# --------------------------------------------------------------------------- #

class NoteTextTest(unittest.TestCase):
    def test_the_note_is_fixed_and_names_the_calendar(self):
        self.assertTrue(_CAL_UNAVAILABLE_NOTE.startswith("\n\n"))
        self.assertIn("calendar", _CAL_UNAVAILABLE_NOTE.lower())
        self.assertIn("unavailable", _CAL_UNAVAILABLE_NOTE.lower())


class HandleNoteTest(unittest.TestCase):
    _SYNTH = "Do the hard thing tonight while you're fresh."

    def _handle(self, bundle, failed, synth=_SYNTH):
        async def fake_gather(ctx, chat_id):
            return dict(bundle), set(failed)

        async def fake_synth(ctx, chat_id, b, mode, system_extra=""):
            return synth

        msg = Message(chat_id="owner-chat", text="chief", source="imessage")
        with mock.patch.object(chiefofstaff, "gather_signals", fake_gather), \
                mock.patch.object(chiefofstaff, "_synthesize", fake_synth):
            return asyncio.run(ChiefOfStaffPlugin().handle(msg, {}, make_ctx()))

    def test_plan_carries_the_note_when_calendar_failed(self):
        reply = self._handle({"now": "x", "reminders": "r"}, {"calendar"})
        self.assertEqual(reply.text, self._SYNTH + _CAL_UNAVAILABLE_NOTE)

    def test_plan_is_byte_identical_when_calendar_worked(self):
        reply = self._handle(
            {"now": "x", "calendar": "Home | Dinner", "reminders": "r"}, set()
        )
        self.assertEqual(reply.text, self._SYNTH)

    def test_quiet_day_still_notes_a_dead_calendar(self):
        """'Nothing from any of your sources' must not claim it saw the
        calendar when the calendar read failed."""
        reply = self._handle({"now": "x"}, {"calendar"})
        self.assertTrue(reply.text.endswith(_CAL_UNAVAILABLE_NOTE))

    def test_quiet_day_with_a_healthy_calendar_has_no_note(self):
        reply = self._handle({"now": "x"}, set())
        self.assertNotIn(_CAL_UNAVAILABLE_NOTE, reply.text)

    def test_other_failed_sources_do_not_trigger_the_calendar_note(self):
        reply = self._handle({"now": "x", "reminders": "r"}, {"health"})
        self.assertEqual(reply.text, self._SYNTH)


class ProactiveJobNoteTest(unittest.TestCase):
    _BUNDLE = {"now": "x", "reminders": "file the form"}
    _SYNTH = (
        "Reminder backlog is colliding with tomorrow's deadline —"
        " clear the form tonight, then rest."
    )

    def _run_job(self, failed, synth=_SYNTH):
        sent = []

        async def notify(chat_id, reply):
            sent.append(reply)

        async def fake_gather(ctx, chat_id):
            return dict(self._BUNDLE), set(failed)

        async def fake_synth(ctx, chat_id, b, mode, system_extra=""):
            return synth

        ctx = make_ctx(notify=notify)
        job = ChiefOfStaffPlugin()._make_job(ctx, "owner-chat", 18)
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.object(chiefofstaff, "STATE_PATH",
                                  Path(td) / "state.json"), \
                mock.patch.object(chiefofstaff, "gather_signals", fake_gather), \
                mock.patch.object(chiefofstaff, "_synthesize", fake_synth):
            asyncio.run(job())
        return sent

    def test_the_evening_send_carries_the_note(self):
        sent = self._run_job({"calendar"})
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0].text, "🧭 " + self._SYNTH + _CAL_UNAVAILABLE_NOTE)

    def test_the_evening_send_is_byte_identical_when_calendar_worked(self):
        sent = self._run_job(set())
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0].text, "🧭 " + self._SYNTH)

    def test_a_calm_day_stays_silent_even_with_a_dead_calendar(self):
        """The note must never turn a no-send calm day into a ping."""
        sent = self._run_job({"calendar"}, synth="Calm stretch, nothing pressing.")
        self.assertEqual(sent, [])


if __name__ == "__main__":
    unittest.main()
