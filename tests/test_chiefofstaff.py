"""Tests for the chiefofstaff motivation policy (2026-08-03).

Covers only the motivation additions: the snooze phrase parsing, the snooze
window arithmetic, the addon's register, and the persona gate in front of it.
The synthesis machinery itself is exercised live and stays untested here (it
would need brain calls).

The gate matters as much as the register. The addon shipped in EVERY chief of
staff prompt with no persona gating at all, so the persona layer's coaching
switch did not reach the one surface that does the most coaching.

Offline and deterministic. No test touches the network or the brain.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_chiefofstaff -v
"""

from __future__ import annotations

import unittest
from pathlib import Path

from ymir.plugins import chiefofstaff
from ymir.plugins.chiefofstaff import (
    _MOTIVATION_ADDON,
    _SNOOZE_S,
    _motivation_active,
    _motivation_addon,
    _snooze_action,
)


class SnoozeActionTest(unittest.TestCase):
    def test_off_phrases(self):
        for text in ("not now", "please stop motivating me", "no motivation today",
                     "Not now.", "STOP MOTIVATING"):
            self.assertEqual(_snooze_action(text), "off", text)

    def test_on_phrase(self):
        self.assertEqual(_snooze_action("motivate me"), "on")
        self.assertEqual(_snooze_action("ok, motivate me again"), "on")

    def test_ordinary_asks_are_none(self):
        for text in ("what's my plan", "focus", "situation report", ""):
            self.assertIsNone(_snooze_action(text), text)


class MotivationActiveTest(unittest.TestCase):
    def test_active_by_default(self):
        self.assertTrue(_motivation_active({}, 1_000_000.0))

    def test_snoozed_while_until_is_future(self):
        now = 1_000_000.0
        state = {"motivation_snooze_until": now + 60}
        self.assertFalse(_motivation_active(state, now))

    def test_reactivates_after_expiry(self):
        now = 1_000_000.0
        state = {"motivation_snooze_until": now - 60}
        self.assertTrue(_motivation_active(state, now))

    def test_malformed_state_never_raises(self):
        self.assertTrue(_motivation_active({"motivation_snooze_until": "x"}, 1.0))

    def test_snooze_is_seven_days(self):
        self.assertEqual(_SNOOZE_S, 7 * 86400)


class AddonRegisterTest(unittest.TestCase):
    def test_one_line_max_and_the_finishing_register(self):
        self.assertIn("ONE", _MOTIVATION_ADDON)
        self.assertIn("finish", _MOTIVATION_ADDON)
        self.assertIn("Marcus Aurelius", _MOTIVATION_ADDON)
        self.assertIn("Kant", _MOTIVATION_ADDON)

    def test_silence_is_the_default(self):
        self.assertIn("silence is the default", _MOTIVATION_ADDON.lower())

    def test_no_pep_when_low(self):
        self.assertIn("no pep", _MOTIVATION_ADDON)


class MotivationGateTest(unittest.TestCase):
    """Two independent gates, and BOTH must be open for the addon to ship.

    persona coaching is the standing answer to "do I want a coach at all";
    the snooze is the in-the-moment "not this week". Neither substitutes for
    the other, and a config with no persona block gets no coaching, because
    an unconfigured persona layer is an off persona layer.
    """

    _COACH = {"persona": {"enabled": True, "style": "aurelian"}}
    _NO_COACH = {"persona": {"enabled": True, "style": "aurelian",
                             "coaching": False}}
    _NOW = 1_000_000.0

    def test_coaching_on_and_no_snooze_ships_the_addon(self):
        self.assertEqual(_motivation_addon(self._COACH, {}, self._NOW),
                         _MOTIVATION_ADDON)

    def test_coaching_reaches_any_style_not_just_aurelian(self):
        extras = {"persona": {"enabled": True, "style": "scientist",
                              "coaching": True}}
        self.assertEqual(_motivation_addon(extras, {}, self._NOW),
                         _MOTIVATION_ADDON)

    def test_no_persona_block_means_no_addon(self):
        self.assertEqual(_motivation_addon({}, {}, self._NOW), "")
        self.assertEqual(_motivation_addon({"persona": "garbage"}, {},
                                           self._NOW), "")

    def test_coaching_off_means_no_addon(self):
        self.assertEqual(_motivation_addon(self._NO_COACH, {}, self._NOW), "")

    def test_a_disabled_persona_means_no_addon(self):
        self.assertEqual(_motivation_addon(
            {"persona": {"enabled": False, "coaching": True}}, {},
            self._NOW), "")

    def test_the_snooze_still_wins_while_coaching_is_on(self):
        snoozed = {"motivation_snooze_until": self._NOW + 60}
        expired = {"motivation_snooze_until": self._NOW - 60}
        self.assertEqual(_motivation_addon(self._COACH, snoozed, self._NOW), "")
        self.assertEqual(_motivation_addon(self._COACH, expired, self._NOW),
                         _MOTIVATION_ADDON)

    def test_malformed_snooze_state_still_reads_as_active(self):
        self.assertEqual(
            _motivation_addon(self._COACH, {"motivation_snooze_until": "x"},
                              self._NOW), _MOTIVATION_ADDON)

    def test_the_addon_has_exactly_one_way_into_a_prompt(self):
        """A second, ungated reference would quietly reopen the hole: the
        constant may appear only where it is defined and inside the gate."""
        src = Path(chiefofstaff.__file__).read_text()
        uses = [ln for ln in src.splitlines()
                if "_MOTIVATION_ADDON" in ln
                and not ln.lstrip().startswith("#")]
        self.assertEqual(len(uses), 2, uses)


if __name__ == "__main__":
    unittest.main()
