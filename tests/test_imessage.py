"""iMessage transport: the request/own-reply gate, the self-mode echoed-
attachment suppression (Ymir must not answer files it just sent), atomic
state persistence, and the guid replay guard (iCloud re-syncs re-INSERT old
messages at fresh ROWIDs — they must not be answered twice). All offline —
pure functions plus a transport built with fake dispatcher/tasks and a temp
STATE path (never the live state file); the poll loop is driven with canned
fetch batches, no chat.db and no sends.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_imessage -v
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ymir.config import Config, IMessageCfg
from ymir.events import Reply
from ymir.transports import imessage as im
from ymir.transports.imessage import (
    _decode_attributed_body,
    is_request,
    looks_like_own_reply,
)


def _self_cfg() -> Config:
    return Config(imessage=IMessageCfg(mode="self", chat_identifier="+1555"))


def _handle_cfg() -> Config:
    return Config(imessage=IMessageCfg(mode="handle", allow_from=("+1999",)))


class RequestGateTest(unittest.TestCase):
    def test_self_mode_accepts_own_typed_message(self):
        row = {"text": "what's the weather", "is_from_me": True, "attachments": []}
        self.assertTrue(is_request(row, _self_cfg()))

    def test_self_mode_ignores_incoming(self):
        row = {"text": "hi", "is_from_me": False, "attachments": []}
        self.assertFalse(is_request(row, _self_cfg()))

    def test_own_reply_glyph_is_not_a_request(self):
        row = {"text": "⚡ here you go", "is_from_me": True, "attachments": []}
        self.assertFalse(is_request(row, _self_cfg()))

    def test_empty_and_no_attachments_is_not_a_request(self):
        row = {"text": "", "is_from_me": True, "attachments": []}
        self.assertFalse(is_request(row, _self_cfg()))

    def test_overlong_text_is_rejected(self):
        row = {"text": "x" * 5000, "is_from_me": True, "attachments": []}
        self.assertFalse(is_request(row, _self_cfg()))

    def test_handle_mode_accepts_incoming_only(self):
        cfg = _handle_cfg()
        self.assertTrue(is_request({"text": "hey", "is_from_me": False, "attachments": []}, cfg))
        self.assertFalse(is_request({"text": "hey", "is_from_me": True, "attachments": []}, cfg))

    def test_looks_like_own_reply(self):
        self.assertTrue(looks_like_own_reply("⚡ done"))
        self.assertTrue(looks_like_own_reply("✅ ok"))
        self.assertFalse(looks_like_own_reply("hello"))
        self.assertFalse(looks_like_own_reply(""))


class EchoedAttachmentTest(unittest.TestCase):
    def _transport(self) -> im.IMessageTransport:
        # None dispatcher/tasks: __init__ only stores them; we exercise pure
        # helpers. _load_state reads im.STATE — patched to a temp path by tests
        # that need persistence, harmless (missing → {}) otherwise.
        return im.IMessageTransport(_self_cfg(), None, None)

    def test_own_sent_file_is_suppressed(self):
        t = self._transport()
        t._note_sent_attachment("/tmp/reply-audio.m4a")
        row = {"is_from_me": True, "text": "", "attachments": ["/var/mobile/reply-audio.m4a"]}
        self.assertTrue(t._is_echoed_attachment(row))

    def test_unknown_attachment_is_not_suppressed(self):
        t = self._transport()
        t._note_sent_attachment("/tmp/reply-audio.m4a")
        row = {"is_from_me": True, "text": "", "attachments": ["/var/mobile/user-photo.jpg"]}
        self.assertFalse(t._is_echoed_attachment(row))

    def test_message_with_text_is_never_echo(self):
        t = self._transport()
        t._note_sent_attachment("reply-audio.m4a")
        row = {"is_from_me": True, "text": "look at this", "attachments": ["reply-audio.m4a"]}
        self.assertFalse(t._is_echoed_attachment(row))

    def test_incoming_attachment_is_not_echo(self):
        t = self._transport()
        t._note_sent_attachment("reply-audio.m4a")
        row = {"is_from_me": False, "text": "", "attachments": ["reply-audio.m4a"]}
        self.assertFalse(t._is_echoed_attachment(row))


def _blob_for(text: str) -> bytes:
    """A minimal typedstream blob the parser can decode: an NSString marker,
    then a 0x2b ('+') tag, a single length byte (<0x80), and the UTF-8 text."""
    payload = bytes([len(text.encode("utf-8"))]) + text.encode("utf-8")
    return b"streamtyped\x81\xe8\x03\x84\x01@\x84NSString\x94\x84\x01\x2b" + payload + b"\x86"


class AttributedBodyParserTest(unittest.TestCase):
    def test_decodes_short_string(self):
        self.assertEqual(_decode_attributed_body(_blob_for("hey there")), "hey there")

    def test_decodes_unicode(self):
        self.assertEqual(_decode_attributed_body(_blob_for("café ☕")), "café ☕")

    def test_none_and_empty_blob(self):
        self.assertIsNone(_decode_attributed_body(None))
        self.assertIsNone(_decode_attributed_body(b""))

    def test_no_nsstring_marker(self):
        self.assertIsNone(_decode_attributed_body(b"just some bytes, no marker"))

    def test_empty_text_yields_none(self):
        # a zero-length string decodes to "" → treated as no text
        self.assertIsNone(_decode_attributed_body(_blob_for("")))


class _FakeTasks:
    """run_sync stand-in: executes the blocking fn inline on the loop."""

    async def run_sync(self, fn, *args, **kwargs):
        return fn(*args, **kwargs)


class SendFailureTest(unittest.TestCase):
    def test_false_applescript_result_propagates_to_the_caller(self):
        transport = im.IMessageTransport(
            _self_cfg(), None, _FakeTasks())
        with mock.patch.object(im, "send_text", return_value=False):
            with self.assertRaises(RuntimeError):
                asyncio.run(
                    transport.make_send("+1555")(Reply(text="hello")))


class _FakeDispatcher:
    def __init__(self):
        self.handled: list = []

    async def handle(self, msg, send):
        self.handled.append(msg)


class _StopPoll(BaseException):
    """Raised by the fake fetch to break run()'s infinite loop. BaseException
    on purpose: the poll loop's broad `except Exception` must not swallow it
    (only CancelledError and this can escape)."""


def _row(rowid: int, guid: str, text: str, *, from_me: bool = True) -> dict:
    return {
        "rowid": rowid,
        "guid": guid,
        "text": text,
        "is_from_me": from_me,
        "chat_identifier": "+1555",
        "attachments": [],
    }


def _drive(transport: im.IMessageTransport, batches: list[list[dict]]) -> None:
    """Run the poll loop through `batches` (one row list per poll), then stop
    it by raising _StopPoll from the next fetch."""
    feed = iter(list(batches))

    def fake_fetch(conn, cfg, after_rowid):
        try:
            return next(feed)
        except StopIteration:
            raise _StopPoll from None

    orig = im.fetch_new
    im.fetch_new = fake_fetch
    try:
        with contextlib.suppress(_StopPoll):
            asyncio.run(transport.run())
    finally:
        im.fetch_new = orig


class ReplayGuardTest(unittest.TestCase):
    def setUp(self):
        self._old_state = im.STATE
        self._tmp = tempfile.TemporaryDirectory()
        im.STATE = Path(self._tmp.name) / "imessage.state.json"

    def tearDown(self):
        im.STATE = self._old_state
        self._tmp.cleanup()

    def _transport(self) -> tuple[im.IMessageTransport, _FakeDispatcher]:
        cfg = Config(imessage=IMessageCfg(
            mode="self", chat_identifier="+1555", poll_seconds=0.001,
        ))
        d = _FakeDispatcher()
        t = im.IMessageTransport(cfg, d, _FakeTasks())
        t._conn = object()  # satisfies _ensure_conn; the fake fetch ignores it
        t._state.setdefault("last_seen_rowid", 0)  # skip the first-boot tip jump
        return t, d

    def test_resynced_guid_is_skipped_but_cursor_advances(self):
        t, d = self._transport()
        with self.assertLogs("ymir.imessage", level="INFO") as logs:
            _drive(t, [
                # first poll: one real request, one filtered (incoming) row
                [_row(10, "G-1", "hello"),
                 _row(11, "G-F", "not for us", from_me=False)],
                # iCloud re-sync: G-1 comes back at a higher rowid, plus a new
                # request AND a legitimate repeat of the same text under a new
                # guid ("ok" twice must still work — guid-only dedupe)
                [_row(42, "G-1", "hello"),
                 _row(43, "G-2", "ok"),
                 _row(44, "G-3", "ok")],
            ])
        self.assertEqual([m.text for m in d.handled], ["hello", "ok", "ok"])
        self.assertTrue(any("replay guard" in line for line in logs.output))
        saved = json.loads(im.STATE.read_text())
        # the cursor moved past the replayed row, not just up to it
        self.assertEqual(saved["last_seen_rowid"], 44)
        # filtered rows are recorded too; the replayed guid is not re-added
        self.assertEqual(saved["seen_guids"], ["G-1", "G-F", "G-2", "G-3"])

    def test_seen_guids_capped_keeping_newest(self):
        t, _ = self._transport()
        total = im.SEEN_GUIDS_CAP + 25
        for i in range(total):
            t._record_seen_guid(f"guid-{i}")
        seen = t._state["seen_guids"]
        self.assertEqual(len(seen), im.SEEN_GUIDS_CAP)
        self.assertEqual(seen[0], "guid-25")  # oldest 25 evicted
        self.assertEqual(seen[-1], f"guid-{total - 1}")
        # the set mirror evicts in lockstep with the list
        self.assertEqual(t._seen_guids, set(seen))
        self.assertNotIn("guid-0", t._seen_guids)

    def test_legacy_state_without_seen_guids_loads_and_works(self):
        im.STATE.write_text(json.dumps({"last_seen_rowid": 7}))
        t, d = self._transport()
        self.assertFalse(t._state_corrupt)
        self.assertEqual(t._state["last_seen_rowid"], 7)
        self.assertEqual(t._state["seen_guids"], [])
        self.assertEqual(t._seen_guids, set())
        _drive(t, [[_row(8, "G-9", "hi")]])
        self.assertEqual([m.text for m in d.handled], ["hi"])
        self.assertEqual(json.loads(im.STATE.read_text())["seen_guids"], ["G-9"])

    def test_invalid_seen_guids_shapes_are_dropped_not_fatal(self):
        # wrong type entirely: reset to empty, the valid cursor survives
        im.STATE.write_text(json.dumps(
            {"last_seen_rowid": 3, "seen_guids": "not-a-list"}
        ))
        t, _ = self._transport()
        self.assertFalse(t._state_corrupt)
        self.assertEqual(t._state["last_seen_rowid"], 3)
        self.assertEqual(t._state["seen_guids"], [])
        # non-string entries: dropped individually, strings kept in order
        im.STATE.write_text(json.dumps(
            {"last_seen_rowid": 3, "seen_guids": ["a", 7, None, "b", ""]}
        ))
        t2, _ = self._transport()
        self.assertEqual(t2._state["seen_guids"], ["a", "b"])
        self.assertEqual(t2._seen_guids, {"a", "b"})

    def _patch_cap(self, cap: int) -> None:
        """Shrink SEEN_GUIDS_CAP for the duration of one test."""
        old = im.SEEN_GUIDS_CAP
        im.SEEN_GUIDS_CAP = cap
        self.addCleanup(setattr, im, "SEEN_GUIDS_CAP", old)

    def test_replay_batch_larger_than_old_cap_is_fully_skipped(self):
        # The antagonist's 900/900 experiment: consume 900 messages, then an
        # iCloud re-sync replays all 900 at higher rowids in ONE batch. Under
        # the old 800 cap the guard phase-locked with its own eviction —
        # recording each missed row evicted the guid exactly cap positions
        # ahead in the same batch — and every single row dispatched again.
        # The raised cap must hold the whole window: ZERO replay dispatches.
        n = 900
        t, d = self._transport()
        consume = [_row(i + 1, f"G-{i}", f"msg {i}") for i in range(n)]
        replay = [_row(10_000 + i, f"G-{i}", f"msg {i}") for i in range(n)]
        _drive(t, [consume, replay])
        self.assertEqual(len(d.handled), n)  # consume dispatched, replay: 0
        # the guard can only remember what fits — the cap must cover the window
        # (if this fires, SEEN_GUIDS_CAP was lowered below the test's premise)
        self.assertLessEqual(n, im.SEEN_GUIDS_CAP)
        saved = json.loads(im.STATE.read_text())
        # the cursor still advanced past every replayed row
        self.assertEqual(saved["last_seen_rowid"], 10_000 + n - 1)

    def test_guard_is_immune_to_its_own_batch_evictions(self):
        # Phase-lock regression, independent of the cap's size: with the FIFO
        # exactly full, ONE genuinely-new row at the head of a replay batch
        # evicts the oldest guid — which is the next row of the same batch.
        # The old code then missed it, re-recorded it, evicted the next guid,
        # and so on down the whole batch. The guard must consult evictions
        # made during the current batch and skip every replayed row.
        self._patch_cap(6)
        t, d = self._transport()
        consume = [_row(i + 1, f"G-{i}", f"msg {i}") for i in range(6)]
        replay = [_row(100, "G-new", "fresh")] + [
            _row(101 + i, f"G-{i}", f"msg {i}") for i in range(6)
        ]
        _drive(t, [consume, replay])
        # only the genuinely-new row dispatches from the second batch
        self.assertEqual([m.text for m in d.handled][6:], ["fresh"])
        self.assertEqual(len(d.handled), 7)

    def test_sanitizer_dedupes_and_keeps_lockstep_after_eviction(self):
        self._patch_cap(4)
        im.STATE.write_text(json.dumps(
            {"last_seen_rowid": 3, "seen_guids": ["dup", "a", "b", "dup", "c"]}
        ))
        t, _ = self._transport()
        # duplicates collapse (first occurrence kept) before the cap slice
        self.assertEqual(t._state["seen_guids"], ["dup", "a", "b", "c"])
        self.assertEqual(t._seen_guids, {"dup", "a", "b", "c"})
        # evicting past the cap forgets "dup" from list and set at once — no
        # stale second copy left in the list to fail the guard open or to
        # shrink effective capacity
        t._record_seen_guid("d")
        self.assertEqual(t._state["seen_guids"], ["a", "b", "c", "d"])
        self.assertEqual(t._seen_guids, set(t._state["seen_guids"]))
        self.assertNotIn("dup", t._seen_guids)


class AtomicStateTest(unittest.TestCase):
    def test_save_state_is_atomic_and_roundtrips(self):
        old = im.STATE
        try:
            with tempfile.TemporaryDirectory() as d:
                im.STATE = Path(d) / "imessage.state.json"
                t = im.IMessageTransport(_self_cfg(), None, None)
                t._state = {"last_seen_rowid": 4242}
                t._save_state()
                # no leftover temp files, and the file parses back exactly
                leftovers = list(Path(d).glob(".imessage.*"))
                self.assertEqual(leftovers, [])
                self.assertEqual(json.loads(im.STATE.read_text())["last_seen_rowid"], 4242)
        finally:
            im.STATE = old


if __name__ == "__main__":
    unittest.main()
