"""Ymir must not answer its own replies.

Run:  cd ~/ymir && bash scripts/test.sh -q   (NOT a bare unittest discover)

WHY THIS EXISTS (2026-08-10)
----------------------------
In self mode Ymir sends AS the owner, so its own replies land in chat.db with
`is_from_me=1` and are structurally identical to something he typed. The only
defence was `looks_like_own_reply`, which tests whether the first character is
one of twelve glyphs.

Measured against the real corpus in data/memory.db: of 92 assistant replies,
that check caught **4**. The other 88 were eligible to be re-ingested as fresh
requests, routed, and answered, which is what produced dispatches on days the
owner sent nothing. 87 were short enough to clear the length cap too.

The fix mirrors the echoed-ATTACHMENT guard that already existed a few lines
away: note what we send, skip it when it comes back. What is pinned here:

  * a glyph-less reply, the 96% case, is suppressed;
  * the marker is CONSUMED, so the owner typing those same words later still
    routes - silently eating his input is a worse failure than answering one
    duplicate;
  * a failed send unwinds its marker, so a message that never reached the chat
    cannot swallow anything;
  * incidental whitespace does not defeat the match;
  * the guard is inert outside self mode, where is_from_me already separates
    the two speakers;
  * the buffer is bounded, because this daemon runs for weeks.

Offline: pure helpers on a transport built with None dispatcher/tasks, no
chat.db, no osascript, no sends.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from ymir.config import Config, IMessageCfg
from ymir.transports import imessage as im
from ymir.transports.imessage import is_request, looks_like_own_reply
from tests.test_imessage import _FakeDispatcher, _FakeTasks, _drive, _row as _prow


def _self_cfg() -> Config:
    return Config(imessage=IMessageCfg(mode="self", chat_identifier="+1555"))


def _handle_cfg() -> Config:
    return Config(imessage=IMessageCfg(mode="handle", allow_from=("+1999",)))


def _row(text: str, is_from_me: bool = True) -> dict:
    return {"text": text, "is_from_me": is_from_me, "attachments": []}


#: Real replies from the owner's corpus that the glyph check does NOT catch.
LEAKY_REPLIES = [
    "YMIR READY",
    "Hey Alikhan! Good to hear from you. What can I help you with today?",
    "Minecraft is opening now — the launcher should be up on your screen.",
    "Volume turned up — it's now at 83% (I bumped it up 20 points).",
    "Hey again! I'm here — what would you like to do next?",
]


class TheOldGuardWasNotEnough(unittest.TestCase):
    """Documents the hole this file closes, so nobody re-narrows the fix."""

    def test_real_replies_pass_the_glyph_check(self):
        for text in LEAKY_REPLIES:
            with self.subTest(text=text[:40]):
                self.assertFalse(
                    looks_like_own_reply(text),
                    "this reply starts with a glyph, so it is a bad example "
                    "for the hole being tested",
                )

    def test_and_therefore_read_as_requests(self):
        """Without the new guard these are indistinguishable from user input."""
        for text in LEAKY_REPLIES:
            with self.subTest(text=text[:40]):
                self.assertTrue(is_request(_row(text), _self_cfg()))


class EchoedTextTest(unittest.TestCase):
    def _t(self) -> im.IMessageTransport:
        return im.IMessageTransport(_self_cfg(), None, None)

    def test_glyphless_reply_is_suppressed(self):
        t = self._t()
        for text in LEAKY_REPLIES:
            with self.subTest(text=text[:40]):
                t._note_sent_text(text)
                self.assertTrue(t._is_echoed_text(_row(text)))

    def test_marker_is_consumed_so_the_owner_can_say_it_himself(self):
        """One send swallows exactly one echo, never a second."""
        t = self._t()
        t._note_sent_text("on my way")
        self.assertTrue(t._is_echoed_text(_row("on my way")))
        self.assertFalse(
            t._is_echoed_text(_row("on my way")),
            "the guard kept swallowing a phrase the owner may legitimately type",
        )

    def test_text_never_sent_is_not_suppressed(self):
        t = self._t()
        t._note_sent_text("something else entirely")
        self.assertFalse(t._is_echoed_text(_row("what is due this week")))

    def test_whitespace_differences_still_match(self):
        t = self._t()
        t._note_sent_text("done  —  Downloads is  cleaned up")
        self.assertTrue(t._is_echoed_text(_row("  done — Downloads is cleaned up  ")))

    def test_failed_send_unwinds_its_marker(self):
        """A message that never reached the chat must not swallow his words."""
        t = self._t()
        t._note_sent_text("retry that")
        t._forget_sent_text("retry that")
        self.assertFalse(t._is_echoed_text(_row("retry that")))

    def test_forget_is_safe_when_nothing_was_noted(self):
        t = self._t()
        t._forget_sent_text("never sent")  # must not raise

    def test_empty_and_missing_text_are_not_echoes(self):
        t = self._t()
        for body in ("", "   ", None):
            with self.subTest(body=body):
                self.assertFalse(t._is_echoed_text({"text": body, "is_from_me": True}))

    def test_inbound_message_is_never_an_echo(self):
        """is_from_me=0 is someone else. Never suppress that."""
        t = self._t()
        t._note_sent_text("hello")
        self.assertFalse(t._is_echoed_text(_row("hello", is_from_me=False)))

    def test_guard_is_inert_outside_self_mode(self):
        """In handle mode is_from_me already separates the two speakers."""
        t = im.IMessageTransport(_handle_cfg(), None, None)
        t._note_sent_text("hello")
        self.assertFalse(t._is_echoed_text(_row("hello")))

    def test_buffer_is_bounded(self):
        """This daemon runs for weeks; the guard must not grow without limit."""
        t = self._t()
        cap = t._sent_texts.maxlen
        self.assertIsNotNone(cap, "the echo buffer is unbounded")
        for i in range(cap + 50):
            t._note_sent_text(f"message number {i}")
        self.assertEqual(len(t._sent_texts), cap)

    def test_buffer_holds_hashes_not_the_owners_words(self):
        t = self._t()
        secret = "my routing number is 123456789"
        t._note_sent_text(secret)
        self.assertNotIn(secret, list(t._sent_texts))
        self.assertNotIn("123456789", "".join(t._sent_texts))


class EchoedTextThroughThePollLoop(unittest.TestCase):
    """The helper being right is not the same as the poll loop calling it.

    Written after a mutation test showed that deleting the call site broke no
    test at all: every assertion above targets the helper directly. This class
    drives the real `run()` loop with canned batches and asserts on what the
    dispatcher was actually handed.
    """

    def setUp(self):
        self._old_state = im.STATE
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        im.STATE = Path(self._tmp.name) / "imessage.state.json"
        self.addCleanup(lambda: setattr(im, "STATE", self._old_state))

    def _transport(self):
        cfg = Config(imessage=IMessageCfg(
            mode="self", chat_identifier="+1555", poll_seconds=0.001,
        ))
        d = _FakeDispatcher()
        t = im.IMessageTransport(cfg, d, _FakeTasks())
        t._conn = object()
        t._state.setdefault("last_seen_rowid", 0)
        return t, d

    def test_own_reply_never_reaches_the_dispatcher(self):
        t, d = self._transport()
        reply = "Minecraft is opening now — the launcher should be up."
        t._note_sent_text(reply)
        _drive(t, [[_prow(1, "g1", reply), _prow(2, "g2", "what is due this week")]])
        seen = [m.text for m in d.handled]
        self.assertNotIn(reply, seen,
                         "Ymir answered its own reply: the poll loop is not "
                         "consulting the echo guard")
        self.assertIn("what is due this week", seen,
                      "the guard swallowed a real message from the owner")

    def test_cursor_still_advances_past_a_suppressed_echo(self):
        """A skipped row must not be re-read forever."""
        t, d = self._transport()
        t._note_sent_text("YMIR READY")
        _drive(t, [[_prow(7, "g7", "YMIR READY")]])
        self.assertGreaterEqual(t._state.get("last_seen_rowid", 0), 7)


if __name__ == "__main__":
    unittest.main()
