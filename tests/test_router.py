"""Tests for the Dispatcher's memory write — the one place every reply lands.

`Dispatcher._invoke` stores every plugin reply in the owner's memory.db, and
that database is what `facts` mines and what the nightly rollups summarize, so
whatever is written here eventually rides the owner's system prompts. A reply
that quotes SOMEONE ELSE back to him (a guest transcript excerpt) therefore has
to be sent without being kept, which is what `Reply.ephemeral` and
`router.EPHEMERAL_PLACEHOLDER` are for.

What is pinned here:

  * an ephemeral reply reaches the user in full, and its text is absent from
    memory.db afterwards — asserted against the STORED ROWS of a real
    `Memory` on a temp database, never a mock that could agree with a bug;
  * the placeholder is a fixed string: two different guest excerpts leave
    byte-identical rows behind, so the marker can carry no trace of what it
    stood in for;
  * the exchange still has its assistant row, so history stays paired;
  * an ordinary reply still stores byte-identically to the pre-flag behaviour
    (`reply.text or "[file]"`, same chat_id, source, role and meta);
  * the flag defaults to False and was appended, so no positional `Reply(...)`
    anywhere in the tree changed meaning;
  * end to end: the real `guests_admin` read view, dispatched through a real
    Dispatcher, shows the owner a guest's words and leaves none of them in
    memory.db.

Fully offline: no network, no `claude -p`, no live DATA directory. The brain is
a fake that only counts calls, and the memory database is a temp file.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_router -v
"""

from __future__ import annotations

import asyncio
import json
import pathlib
import sqlite3
import tempfile
import time
import unittest
from dataclasses import dataclass, field, fields
from unittest import mock

from ymir import transcribe as t_mod
from ymir.events import Message, Reply
from ymir.memory import Memory
from ymir.plugins.base import Context, Plugin
from ymir.router import EPHEMERAL_PLACEHOLDER, Dispatcher

GUEST_WORDS = "PRIVATE-GUEST-CONFESSION-9317"
OTHER_WORDS = "A-DIFFERENT-GUEST-SECRET-4402"


# --------------------------------------------------------------------------- #
# doubles — everything except memory, which is the real thing under test
# --------------------------------------------------------------------------- #

class FakeBrain:
    cc = True          # Max-plan backend: the metered cap check is skipped
    usage = None

    def __init__(self, intent="probe"):
        self.intent = intent
        self.calls: list[str] = []

    async def route(self, text, attachments, catalog, history=None):
        self.calls.append("route")
        return {"intent": self.intent, "params": {}}


class FakeTasks:
    def __init__(self):
        self.spawned = []

    def spawn(self, name, chat_id, coro, timeout=None):
        self.spawned.append(coro)
        return "t1"

    async def run_sync(self, fn, *args, **kwargs):
        return fn(*args, **kwargs)


@dataclass
class FakeConfig:
    voice: object = None
    extras: dict = field(default_factory=dict)


class EphemeralPlugin(Plugin):
    name = "probe"
    intents = ("probe",)
    description = "returns whatever text it was built with, marked ephemeral"

    def __init__(self, text=GUEST_WORDS):
        self._text = text

    async def handle(self, msg, params, ctx):
        return Reply(text=self._text, ephemeral=True)


class NormalPlugin(Plugin):
    name = "probe"
    intents = ("probe",)
    description = "an ordinary plugin reply"

    def __init__(self, text="the usual answer"):
        self._text = text

    async def handle(self, msg, params, ctx):
        return Reply(text=self._text)


class FileOnlyPlugin(Plugin):
    name = "probe"
    intents = ("probe",)
    description = "a reply that is a file and no text"

    ephemeral = False

    async def handle(self, msg, params, ctx):
        return Reply(files=["/tmp/chart.png"], ephemeral=self.ephemeral)


class ExplodingPlugin(Plugin):
    name = "probe"
    intents = ("probe",)
    description = "raises"

    async def handle(self, msg, params, ctx):
        raise RuntimeError("boom")


class _DispatchBase(unittest.TestCase):
    """A real Memory on a temp database, driven through a real Dispatcher."""

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp = pathlib.Path(self.tmpdir.name)
        self.addCleanup(self.tmpdir.cleanup)
        self.db = self.tmp / "memory.db"
        self.memory = Memory(path=self.db)

    def ctx(self, extras=None):
        async def notify(chat_id, reply):
            return None

        base = {"skills": {"enabled": False}}   # keep the run hermetic
        base.update(extras or {})
        return Context(config=FakeConfig(), brain=FakeBrain(),
                       memory=self.memory, tasks=FakeTasks(), notify=notify,
                       extras=base)

    def dispatch(self, plugin, text="probe me", chat_id="owner-chat",
                 source="imessage", ctx=None):
        """One full message lifecycle. Returns the replies that were SENT."""
        ctx = ctx if ctx is not None else self.ctx()
        d = Dispatcher(ctx, [plugin])
        sent: list[Reply] = []

        async def send(reply):
            sent.append(reply)

        async def go():
            await d.handle(Message(chat_id=chat_id, text=text, source=source),
                           send)
            for coro in ctx.tasks.spawned:
                await coro

        asyncio.run(go())
        return sent

    # ----------------------------------------------------------------- reading

    def rows(self):
        """Every row in the messages table, as stored. The real surface."""
        db = sqlite3.connect(self.db)
        try:
            return db.execute(
                "SELECT chat_id, source, role, content, meta FROM messages"
                " ORDER BY id"
            ).fetchall()
        finally:
            db.close()

    def contents(self):
        return [r[3] for r in self.rows()]


# --------------------------------------------------------------------------- #
# the leak this closes
# --------------------------------------------------------------------------- #

class EphemeralStorageTest(_DispatchBase):
    def test_the_owner_still_sees_the_whole_reply(self):
        sent = self.dispatch(EphemeralPlugin())
        self.assertEqual([r.text for r in sent], [GUEST_WORDS])
        self.assertTrue(sent[0].ephemeral)

    def test_the_guest_words_are_absent_from_memory_history(self):
        self.dispatch(EphemeralPlugin())
        history = self.memory.history("owner-chat")
        self.assertEqual([h["role"] for h in history], ["user", "assistant"])
        for turn in history:
            self.assertNotIn(GUEST_WORDS, turn["content"])
        self.assertEqual(history[-1]["content"], EPHEMERAL_PLACEHOLDER)

    def test_the_guest_words_are_absent_from_the_whole_database(self):
        # Not just from the window history() returns: from every row there is.
        self.dispatch(EphemeralPlugin())
        for content in self.contents():
            self.assertNotIn(GUEST_WORDS, content)

    def test_the_exchange_keeps_its_assistant_row(self):
        # The invariant the placeholder exists to preserve: a user turn with no
        # assistant turn after it reads as a message Ymir ignored.
        self.dispatch(EphemeralPlugin())
        roles = [r[2] for r in self.rows()]
        self.assertEqual(roles, ["user", "assistant"])

    def test_the_placeholder_never_carries_what_it_replaced(self):
        # Two different excerpts, byte-identical rows. A placeholder that
        # interpolated a name, a length or a preview would fail here.
        self.dispatch(EphemeralPlugin(GUEST_WORDS), text="probe one")
        first = self.rows()[-1]
        self.dispatch(EphemeralPlugin(OTHER_WORDS), text="probe one")
        second = self.rows()[-1]
        self.assertEqual(first, second)
        self.assertEqual(first[3], EPHEMERAL_PLACEHOLDER)

    def test_the_placeholder_is_a_plain_fixed_string(self):
        self.assertEqual(EPHEMERAL_PLACEHOLDER,
                         "[guest transcript excerpt withheld]")
        self.assertNotIn("{", EPHEMERAL_PLACEHOLDER)   # no format hole
        self.assertNotIn("%", EPHEMERAL_PLACEHOLDER)

    def test_an_ephemeral_file_reply_stores_the_placeholder_too(self):
        plugin = FileOnlyPlugin()
        plugin.ephemeral = True
        self.dispatch(plugin)
        self.assertEqual(self.contents()[-1], EPHEMERAL_PLACEHOLDER)

    def test_reading_twice_never_accumulates_the_text(self):
        self.dispatch(EphemeralPlugin(), text="probe once")
        self.dispatch(EphemeralPlugin(), text="probe twice")
        joined = "\n".join(self.contents())
        self.assertNotIn(GUEST_WORDS, joined)
        self.assertEqual(joined.count(EPHEMERAL_PLACEHOLDER), 2)


# --------------------------------------------------------------------------- #
# the untouched path — an ordinary reply must be stored exactly as before
# --------------------------------------------------------------------------- #

class OrdinaryStorageTest(_DispatchBase):
    def test_a_normal_reply_stores_byte_identically_to_before(self):
        text = "the usual answer, with a ünicode ✓ and a\nnewline"
        sent = self.dispatch(NormalPlugin(text), text="ask me",
                             chat_id="c-99", source="web")
        # Exactly what the pre-flag line wrote: `reply.text or "[file]"`, with
        # the same chat_id, source, role and (empty) meta.
        self.assertEqual(
            self.rows(),
            [("c-99", "web", "user", "ask me", "{}"),
             ("c-99", "web", "assistant", text, "{}")],
        )
        self.assertEqual(self.rows()[-1][3], sent[0].text)
        self.assertFalse(sent[0].ephemeral)
        self.assertNotIn(EPHEMERAL_PLACEHOLDER, self.contents())

    def test_a_file_only_reply_still_stores_the_file_marker(self):
        self.dispatch(FileOnlyPlugin())
        self.assertEqual(self.contents()[-1], "[file]")

    def test_a_plugin_failure_is_stored_like_any_other_reply(self):
        # The except branch builds a fresh Reply; it must not inherit a flag.
        sent = self.dispatch(ExplodingPlugin())
        self.assertIn("probe failed", sent[0].text)
        self.assertFalse(sent[0].ephemeral)
        self.assertEqual(self.contents()[-1], sent[0].text)

    def test_an_empty_reply_stores_nothing_and_sends_nothing(self):
        class Silent(Plugin):
            name = "probe"
            intents = ("probe",)
            description = "says nothing"

            async def handle(self, msg, params, ctx):
                return Reply()

        sent = self.dispatch(Silent())
        self.assertEqual(sent, [])
        self.assertEqual([r[2] for r in self.rows()], ["user"])


# --------------------------------------------------------------------------- #
# the field itself
# --------------------------------------------------------------------------- #

class ReplyFieldTest(unittest.TestCase):
    def test_ephemeral_defaults_to_false(self):
        self.assertFalse(Reply().ephemeral)
        self.assertFalse(Reply(text="hi").ephemeral)

    def test_it_was_appended_so_positional_replies_are_unchanged(self):
        # Every Reply(...) already in the tree is positional-safe only while
        # new fields are APPENDED. Inserting one earlier would silently turn
        # some plugin's `voice=True` into `ephemeral=True`.
        #
        # The invariant is the PREFIX, not which field happens to be last: a
        # correctly appended field (interim, 2026-08-14) must not fail this.
        # Assert the established order instead, so the test keeps catching an
        # insertion while allowing an append.
        names = [f.name for f in fields(Reply)]
        self.assertEqual(names[:5],
                         ["text", "files", "voice", "voice_only", "ephemeral"])
        r = Reply("t", ["/tmp/a.png"], True, True)
        self.assertEqual((r.text, r.files, r.voice, r.voice_only),
                         ("t", ["/tmp/a.png"], True, True))
        self.assertFalse(r.ephemeral)

    def test_an_ephemeral_reply_is_still_truthy_or_not_on_its_content(self):
        self.assertTrue(Reply(text="x", ephemeral=True))
        self.assertFalse(Reply(ephemeral=True))


# --------------------------------------------------------------------------- #
# the voice hook: audio folds into msg.text, everything else is untouched
# --------------------------------------------------------------------------- #

class AbsorbVoiceTest(_DispatchBase):
    """Direct tests of Dispatcher._absorb_voice against a real Dispatcher.

    The transcriber is monkeypatched at the module attribute the real
    `merge_transcripts` resolves, so the whole hook path runs: config read,
    audio filter, fold-in, meta flag, and the fail-soft catch."""

    def _absorb(self, msg, extras=None, transcriber=None):
        d = Dispatcher(self.ctx(extras=extras), [NormalPlugin()])

        async def go():
            if transcriber is None:
                await d._absorb_voice(msg)
                return
            with mock.patch.object(t_mod, "transcribe", transcriber):
                await d._absorb_voice(msg)

        asyncio.run(go())
        return msg

    @staticmethod
    def _returns(value):
        async def fake(path, model=t_mod.DEFAULT_MODEL, timeout=60.0, prompt=t_mod.DEFAULT_PROMPT):
            return value
        return fake

    def test_audio_attachment_folds_transcript_and_sets_meta(self):
        msg = Message(chat_id="c", text="", source="web",
                      attachments=["/tmp/note.m4a"])
        self._absorb(msg, transcriber=self._returns("hi"))
        self.assertIn("[voice transcript: hi]", msg.text)
        self.assertTrue(msg.meta.get("voice_in"))

    def test_non_audio_attachment_leaves_message_unchanged(self):
        async def boom(path, model=t_mod.DEFAULT_MODEL, timeout=60.0, prompt=t_mod.DEFAULT_PROMPT):
            raise AssertionError("non-audio must not be transcribed")
        msg = Message(chat_id="c", text="look at this", source="web",
                      attachments=["/tmp/doc.pdf"])
        self._absorb(msg, transcriber=boom)
        self.assertEqual(msg.text, "look at this")
        self.assertNotIn("voice_in", msg.meta)

    def test_transcriber_failure_leaves_message_unchanged(self):
        # The hook must swallow the error; a voice note that cannot be
        # transcribed proceeds with its original text.
        async def boom(path, model=t_mod.DEFAULT_MODEL, timeout=60.0, prompt=t_mod.DEFAULT_PROMPT):
            raise RuntimeError("model exploded")
        msg = Message(chat_id="c", text="", source="web",
                      attachments=["/tmp/note.m4a"])
        self._absorb(msg, transcriber=boom)   # must not raise
        self.assertEqual(msg.text, "")
        self.assertNotIn("voice_in", msg.meta)

    def test_string_false_in_config_disables_the_hook(self):
        async def boom(path, model=t_mod.DEFAULT_MODEL, timeout=60.0, prompt=t_mod.DEFAULT_PROMPT):
            raise AssertionError("must not transcribe when disabled")
        msg = Message(chat_id="c", text="", source="web",
                      attachments=["/tmp/note.m4a"])
        self._absorb(msg, extras={"transcribe": {"enabled": "false"}},
                     transcriber=boom)
        self.assertEqual(msg.text, "")
        self.assertNotIn("voice_in", msg.meta)

    def test_missing_config_means_enabled(self):
        # The owner wants voice on by default: no "transcribe" block at all
        # still transcribes.
        msg = Message(chat_id="c", text="", source="web",
                      attachments=["/tmp/note.m4a"])
        self._absorb(msg, transcriber=self._returns("default on"))
        self.assertIn("[voice transcript: default on]", msg.text)


# --------------------------------------------------------------------------- #
# end to end, with the real plugin
# --------------------------------------------------------------------------- #

class GuestsAdminEndToEndTest(_DispatchBase):
    """The actual leak, closed: the owner reads a guest's conversation and
    memory.db does not learn a word of it."""

    def setUp(self):
        super().setUp()
        from ymir.plugins import guests_admin as ga

        self.ga = ga
        (self.tmp / "guests").mkdir()
        patch = mock.patch.object(ga, "DATA_DIR", self.tmp)
        patch.start()
        self.addCleanup(patch.stop)
        (self.tmp / "guests" / "wilma.json").write_text(json.dumps({
            "guest_id": "wilma",
            "turns": [{"role": "user", "text": GUEST_WORDS, "ts": time.time()},
                      {"role": "assistant", "text": "I hear you.",
                       "ts": time.time()}]}))
        self.roster = {"guests": {"enabled": True, "people": [
            {"id": "wilma", "name": "Wilma", "token": "t" * 32,
             "enabled": True}]}}

    def _run(self, text, intent="guests"):
        from ymir.plugins.guests_admin import GuestsAdminPlugin

        ctx = self.ctx(extras=dict(self.roster))
        ctx.brain.intent = intent
        return self.dispatch(GuestsAdminPlugin(), text=text, ctx=ctx)

    def test_reading_a_guest_shows_the_owner_the_words_and_stores_none(self):
        sent = self._run("guests read wilma")
        self.assertIn(GUEST_WORDS, sent[0].text)          # he sees it
        self.assertTrue(sent[0].ephemeral)
        for content in self.contents():                   # memory does not
            self.assertNotIn(GUEST_WORDS, content)
        self.assertEqual(self.contents()[-1], EPHEMERAL_PLACEHOLDER)

    def test_a_bare_name_takes_the_same_protected_path(self):
        # "guests wilma" parses as a guess, resolves, and renders the same
        # transcript. It must carry the same flag as the explicit read verb.
        sent = self._run("guests wilma")
        self.assertIn(GUEST_WORDS, sent[0].text)
        self.assertTrue(sent[0].ephemeral)
        for content in self.contents():
            self.assertNotIn(GUEST_WORDS, content)

    def test_the_listing_is_ordinary_and_stays_in_memory(self):
        sent = self._run("guests")
        self.assertIn("Wilma", sent[0].text)
        self.assertFalse(sent[0].ephemeral)
        self.assertEqual(self.contents()[-1], sent[0].text)
        self.assertNotIn(GUEST_WORDS, "\n".join(self.contents()))


if __name__ == "__main__":
    unittest.main()
