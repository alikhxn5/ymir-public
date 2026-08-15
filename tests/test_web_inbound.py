"""Tests for WebTransport inbound-frame parsing.

Found by the stress harness: a '{'-prefixed frame with BROKEN JSON fell back
to bare-text and would dispatch to the LLM router — a buggy client could
silently burn Max quota on garbage. Malformed *protocol* frames (they carry a
"type" marker) must be dropped; genuine human text that merely starts with
'{' must still go through.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_web_inbound -v
"""

from __future__ import annotations

import unittest

from ymir.transports.web import WebTransport


def _wt() -> WebTransport:
    # _parse_inbound / _valid_attachment need no constructor state.
    return WebTransport.__new__(WebTransport)


class ParseInboundTest(unittest.TestCase):
    def test_valid_msg_frame(self):
        text, atts = _wt()._parse_inbound('{"type":"msg","text":"hi there"}')
        self.assertEqual(text, "hi there")
        self.assertEqual(atts, [])

    def test_bare_text_passes_through(self):
        text, atts = _wt()._parse_inbound("plain old message")
        self.assertEqual(text, "plain old message")

    def test_broken_protocol_frame_is_dropped(self):
        # broken JSON that is clearly an attempted protocol frame -> drop,
        # never dispatch (it would cost a claude -p routing call).
        text, atts = _wt()._parse_inbound('{"type":"msg","text":"hi')
        self.assertEqual((text, atts), ("", []))

    def test_wrong_type_json_frame_is_dropped(self):
        text, atts = _wt()._parse_inbound('{"type":"ping"}')
        self.assertEqual((text, atts), ("", []))

    def test_human_text_starting_with_brace_still_dispatches(self):
        # a person pasting JSON-ish text without a "type" marker is a message
        text, atts = _wt()._parse_inbound('{ "a": 1 } what does this mean?')
        self.assertEqual(text, '{ "a": 1 } what does this mean?')

    def test_invalid_attachments_are_stripped(self):
        text, atts = _wt()._parse_inbound(
            '{"type":"msg","text":"see files","attachments":["/etc/passwd","../x"]}'
        )
        self.assertEqual(text, "see files")
        self.assertEqual(atts, [])


class SpawnGoalValidationTest(unittest.TestCase):
    """agents_spawn must REJECT a non-string goal, not str()-coerce it into a
    garbage goal like "['not', 'a', 'string']" (found live on the Agents tab
    via the stress harness). _clean_goal is the pure validator behind it."""

    def test_string_goal_passes(self):
        self.assertEqual(WebTransport._clean_goal("research SSD deals"),
                         "research SSD deals")

    def test_whitespace_is_trimmed(self):
        self.assertEqual(WebTransport._clean_goal("  hi there  "), "hi there")

    def test_non_string_goal_is_rejected(self):
        for bad in (["not", "a", "string"], {"a": 1}, 42, None):
            self.assertIsNone(WebTransport._clean_goal(bad))

    def test_too_short_goal_is_rejected(self):
        self.assertIsNone(WebTransport._clean_goal("ab"))


if __name__ == "__main__":
    unittest.main()
