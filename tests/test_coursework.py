"""Tests for the coursework features: canvas client additions,
deadline_watch tiers and state, assignment_helper matching and output.

Offline and deterministic. No test touches the network or the brain.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_coursework -v
"""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from ymir.plugins.canvas import _is_submitted
from ymir.plugins import assignment_helper as ah
from ymir.plugins.deadline_watch import (
    DeadlineWatchPlugin,
    in_quiet_hours,
    prune,
    should_nudge,
    tier_for,
)


def _upcoming():
    return [
        {"course": "PHIL 1010", "title": "Kant Essay", "course_id": 1, "id": 11},
        {"course": "MKT 2400", "title": "Brand Audit", "course_id": 2, "id": 22},
        {"course": "PHIL 1010", "title": "Hume Essay", "course_id": 1, "id": 33},
    ]


class TestMatching(unittest.TestCase):
    """The existing assignment_helper matching helpers (built before today;
    these tests pin the behavior deadline_watch-era work relies on)."""

    def test_clear_winner(self):
        chosen = ah._match_assignment("draft my kant essay", _upcoming())
        self.assertEqual(chosen["id"], 11)

    def test_ambiguous_tie_returns_none(self):
        self.assertIsNone(ah._match_assignment("help with my phil essay", _upcoming()))

    def test_no_signal_returns_none(self):
        self.assertIsNone(ah._match_assignment("draft my assignment", _upcoming()))


class TestFormatting(unittest.TestCase):
    def test_strip_html(self):
        self.assertEqual(
            ah._strip_html("<p>Write&nbsp;an <b>essay</b>.</p>"), "Write an essay."
        )
        self.assertEqual(ah._strip_html(""), "")

    def test_rubric_text(self):
        detail = {
            "rubric": [
                {"description": "Thesis", "points": 20},
                {"description": "Sources", "points": 30, "long_description": "<p>Cite 5</p>"},
                "junk",
            ]
        }
        out = ah._rubric_text(detail)
        self.assertIn("Thesis (20 pts)", out)
        self.assertIn("Sources (30 pts)", out)
        self.assertIn("Cite 5", out)
        self.assertEqual(ah._rubric_text({}), "")

    def test_slug(self):
        self.assertEqual(ah._slug("PHIL 1010: Kant!"), "phil-1010-kant")
        self.assertEqual(ah._slug(""), "assignment")


class TestICloudFiling(unittest.TestCase):
    """New delta (owner decision 2026-08-03): drafts also file to iCloud
    Drive Ymir/Coursework via icloudfiler, best-effort."""

    def test_disabled_flag_skips(self):
        extras = {"assignment_helper": {"icloud": False}}
        with mock.patch.object(ah.icloudfiler, "file_out") as fo:
            self.assertIsNone(ah._file_icloud(extras, Path("/tmp/x.md")))
            fo.assert_not_called()

    def test_files_when_enabled(self):
        extras = {"assignment_helper": {"icloud": True}}
        dest = Path("/icloud/Ymir/Coursework/x.md")
        with mock.patch.object(ah.icloudfiler, "enabled", return_value=True), \
                mock.patch.object(ah.icloudfiler, "file_out", return_value=dest) as fo:
            self.assertEqual(ah._file_icloud(extras, Path("/tmp/x.md")), dest)
            fo.assert_called_once_with("Coursework", Path("/tmp/x.md"))

    def test_icloud_absent_skips(self):
        extras = {}
        with mock.patch.object(ah.icloudfiler, "enabled", return_value=False), \
                mock.patch.object(ah.icloudfiler, "file_out") as fo:
            self.assertIsNone(ah._file_icloud(extras, Path("/tmp/x.md")))
            fo.assert_not_called()


class TestIsSubmitted(unittest.TestCase):
    def test_none_and_non_dict_are_unsubmitted(self):
        self.assertFalse(_is_submitted(None))
        self.assertFalse(_is_submitted("submitted"))

    def test_submitted_at_wins(self):
        self.assertTrue(_is_submitted({"submitted_at": "2026-08-01T00:00:00Z"}))

    def test_workflow_states(self):
        for state in ("submitted", "graded", "pending_review"):
            self.assertTrue(_is_submitted({"workflow_state": state}))
        self.assertFalse(_is_submitted({"workflow_state": "unsubmitted"}))
        self.assertFalse(_is_submitted({}))


class TestTiers(unittest.TestCase):
    def test_boundaries(self):
        self.assertIsNone(tier_for(-1.0))
        self.assertIsNone(tier_for(0.0))
        self.assertEqual(tier_for(0.1), 3)
        self.assertEqual(tier_for(6.0), 3)
        self.assertEqual(tier_for(6.1), 2)
        self.assertEqual(tier_for(36.0), 2)
        self.assertEqual(tier_for(36.1), 1)
        self.assertEqual(tier_for(72.0), 1)
        self.assertIsNone(tier_for(72.1))

    def test_quiet_hours_wraparound(self):
        self.assertTrue(in_quiet_hours(23, 23, 8))
        self.assertTrue(in_quiet_hours(3, 23, 8))
        self.assertFalse(in_quiet_hours(8, 23, 8))
        self.assertFalse(in_quiet_hours(12, 23, 8))
        self.assertFalse(in_quiet_hours(5, 9, 9))  # start == end: disabled

    def test_should_nudge(self):
        now = 1_000_000.0
        self.assertFalse(should_nudge(None, None, 0.0, now))
        # first sighting fires
        self.assertTrue(should_nudge(1, None, 0.0, now))
        # tier upgrade fires at once
        self.assertTrue(should_nudge(3, 2, now - 60, now))
        # same tier respects spacing: T2 = 2h
        self.assertFalse(should_nudge(2, 2, now - 3600, now))
        self.assertTrue(should_nudge(2, 2, now - 2 * 3600, now))
        # T1 = 5h
        self.assertFalse(should_nudge(1, 1, now - 4 * 3600, now))
        self.assertTrue(should_nudge(1, 1, now - 5 * 3600, now))

    def test_prune(self):
        now = 1_000_000.0
        week = 7 * 86400
        state = {
            "keep": {"t": now, "tier": 1, "due_ts": now - week + 60},
            "drop": {"t": now, "tier": 1, "due_ts": now - week - 60},
            "malformed": {"t": now, "tier": 1},
        }
        out = prune(state, now)
        self.assertIn("keep", out)
        self.assertNotIn("drop", out)
        self.assertIn("malformed", out)  # no due_ts: keep, never crash


def _item(title, hours, submitted=False, cid=1, aid=None):
    return {
        "course": "PHIL 101",
        "course_id": cid,
        "assignment_id": aid or title,
        "title": title,
        "due": datetime.now(timezone.utc) + timedelta(hours=hours),
        "submitted": submitted,
        "points_possible": 100,
        "html_url": "",
    }


class TestTick(unittest.TestCase):
    """_tick with a faked client and a temp state file."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state_path = Path(self.tmp.name) / "deadline_watch.json"
        self.extras = {
            "canvas": {"base_url": "https://x.instructure.com", "token": "t"},
            "coursework": {"quiet_start": 23, "quiet_end": 8},
        }

    def _run(self, items, local_hour=12):
        fake = mock.Mock()
        fake.upcoming_detailed.return_value = items
        with mock.patch("ymir.plugins.deadline_watch._canvas") as m, mock.patch(
            "ymir.plugins.deadline_watch.STATE", self.state_path
        ):
            m.CanvasClient.return_value = fake
            m._fmt_due = lambda due, now=None: "soon"
            return DeadlineWatchPlugin._tick(self.extras, local_hour=local_hour)

    def test_nudges_and_debounce(self):
        text = self._run([_item("Essay", hours=4)])
        self.assertIsNotNone(text)
        self.assertIn("CRITICAL", text)
        self.assertIn("Essay", text)
        # second tick inside the 1h spacing: silence
        self.assertIsNone(self._run([_item("Essay", hours=4)]))

    def test_submitted_and_far_items_skipped(self):
        self.assertIsNone(self._run([_item("Done", 4, submitted=True)]))
        self.assertIsNone(self._run([_item("Far", 80)]))

    def test_quiet_hours_suppress_t1_t2_only(self):
        self.assertIsNone(self._run([_item("Soonish", hours=20)], local_hour=3))
        text = self._run([_item("Panic", hours=2)], local_hour=3)
        self.assertIsNotNone(text)
        self.assertIn("CRITICAL", text)

    def test_state_written_atomically(self):
        self._run([_item("Essay", hours=4)])
        state = json.loads(self.state_path.read_text())
        (key,) = state.keys()
        self.assertEqual(state[key]["tier"], 3)
