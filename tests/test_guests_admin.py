"""Tests for guests_admin — the owner's read-only view of the guest chatbox.

Fully offline and hermetic: no network, no `claude -p`, no brain of any kind
(the plugin makes zero brain calls, and one test enforces that by reading the
module's own source). Every store is redirected into a temp directory, so the
LIVE guest data under DATA/guests/ is never opened by this suite.

The contract pinned here:

  * listing works with 0, 1 and 3 guests, and reports tier, enabled state,
    message count, last activity, consent and brief state for each;
  * reading shows recent turns newest-last, capped, with an "N older" marker,
    and says something plain for an empty, missing or corrupt transcript;
  * a corrupt or absent store degrades to a sentence, never to a traceback;
  * an unknown name is answered, not guessed at;
  * nothing that could traverse the flat DATA/guests/ namespace is ever turned
    into a path, and the id rule is IDENTICAL to the transport's;
  * the plugin is owner-only: a message from any non-owner transport is refused
    before a single file is opened, and the guest transport has no route to the
    plugin layer at all;
  * the plugin is declared in the capability MANIFEST at the floor and its
    intents partition into exactly one routing family.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_guests_admin -v
"""

from __future__ import annotations

import asyncio
import inspect
import json
import pathlib
import tempfile
import time
import unittest
from unittest import mock

from ymir import capabilities as C
from ymir import families
from ymir.events import Message
from ymir.plugins import guests_admin as ga
from ymir.plugins.base import Context, discover
from ymir.plugins.guests_admin import GuestsAdminPlugin

TOKEN = "kR7pQz2mVx9LbN4tHs6yWd3fJg8cAe5u"   # 32 chars, never printed anywhere


class FakeTasks:
    async def run_sync(self, fn, *args, **kwargs):
        return fn(*args, **kwargs)


class ExplodingBrain:
    """Any attribute access is a test failure: this plugin never calls a brain."""

    def __getattr__(self, name):
        raise AssertionError(f"guests_admin touched the brain ({name})")


def _symbols(module) -> tuple[set, set]:
    """(bare names, attribute names) referenced anywhere in a module's CODE.

    Docstrings and comments are not code, so a module may describe what it does
    not do without failing a scan for it."""
    import ast

    tree = ast.parse(inspect.getsource(module))
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    attrs = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    return names, attrs


def person(gid="wilma", name="Wilma", **kw) -> dict:
    row = {"id": gid, "name": name, "token": TOKEN, "enabled": True}
    row.update(kw)
    return row


def roster(*people, enabled=True, **kw) -> dict:
    block = {"enabled": enabled, "people": list(people)}
    block.update(kw)
    return {"guests": block}


def make_ctx(extras=None) -> Context:
    async def _notify(chat_id, reply):  # never used by this plugin
        raise AssertionError("guests_admin sent a proactive message")

    return Context(config=None, brain=ExplodingBrain(), memory=None,
                   tasks=FakeTasks(), notify=_notify,
                   extras=extras if extras is not None else {})


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp = pathlib.Path(self.tmpdir.name)
        (self.tmp / "guests").mkdir()
        patch = mock.patch.object(ga, "DATA_DIR", self.tmp)
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(self.tmpdir.cleanup)

    # ---------------------------------------------------------------- fixtures

    def write_transcript(self, gid, turns):
        (self.tmp / "guests" / f"{gid}.json").write_text(
            json.dumps({"guest_id": gid, "turns": turns}))

    def write_raw(self, relative, text):
        path = self.tmp / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def write_consent(self, *rows):
        (self.tmp / "guests_consent.json").write_text(
            json.dumps({"version": 1, "entries": list(rows)}))

    def write_usage(self, **kw):
        doc = {"date": time.strftime("%Y-%m-%d"), "per_guest": {}, "total": 0,
               "attempts": {}, "attempts_total": 0, "briefs": {}, "commands": {}}
        doc.update(kw)
        (self.tmp / "guests_usage.json").write_text(json.dumps(doc))

    def write_brief(self, gid, **prefs):
        (self.tmp / "guests" / f"{gid}_brief.json").write_text(json.dumps(prefs))

    def turns(self, n, start=None, prefix="msg"):
        base = time.time() - n * 60 if start is None else start
        out = []
        for i in range(n):
            role = "user" if i % 2 == 0 else "assistant"
            out.append({"role": role, "text": f"{prefix} {i}", "ts": base + i * 60})
        return out

    # ------------------------------------------------------------------ driver

    def run_reply(self, text, extras=None, source="imessage", params=None):
        plugin = GuestsAdminPlugin()
        msg = Message(chat_id="owner-chat", text=text, source=source)
        return asyncio.run(plugin.handle(msg, params or {}, make_ctx(extras)))

    def run_plugin(self, text, extras=None, source="imessage", params=None):
        return self.run_reply(text, extras, source, params).text


# --------------------------------------------------------------------------- #
# listing
# --------------------------------------------------------------------------- #

class ListingTest(_Base):
    def test_no_guests_configured_at_all(self):
        out = self.run_plugin("guests", extras={})
        self.assertIn("No guest chatbox is configured", out)

    def test_block_present_but_nobody_listed(self):
        out = self.run_plugin("guests", extras=roster())
        self.assertIn("lists nobody", out)

    def test_one_guest_with_no_transcript_yet(self):
        out = self.run_plugin("guests", extras=roster(person()))
        self.assertIn("Wilma (wilma)", out)
        self.assertIn("no messages yet", out)
        self.assertIn("no consent recorded", out)
        self.assertIn("brief off", out)
        self.assertIn("1 configured", out)

    def test_three_guests_each_reported(self):
        self.write_transcript("wilma", self.turns(6))
        self.write_transcript("cody", self.turns(2))
        self.write_brief("wilma", topics=["ai"])
        self.write_consent({"guest_id": "wilma", "terms_version": "2026-07-30:ab"})
        self.write_usage(per_guest={"wilma": 26, "cody": 2}, total=28)
        out = self.run_plugin("guests", extras=roster(
            person(tier="trusted", brief=True),
            person("cody", "Cody"),
            person("sam", "Sam", enabled=False)))

        self.assertIn("3 configured", out)
        self.assertIn("28 of 120 messages used today", out)
        # Wilma: trusted, consented, brief set up, 3 of her 6 turns are hers.
        self.assertIn("Wilma (wilma) - trusted, enabled", out)
        self.assertIn("3 msgs / 6 turns", out)
        self.assertIn("consented, brief on, set up, 26/30 today", out)
        self.assertIn("near the cap", out)
        # Cody: standard, no consent row, brief off.
        self.assertIn("Cody (cody) - standard, enabled", out)
        self.assertIn("1 msg / 2 turns", out)
        self.assertIn("no consent recorded, brief off, 2/30 today", out)
        # Sam: disabled, nothing stored.
        self.assertIn("Sam (sam) - standard, DISABLED", out)

    def test_brief_enabled_but_not_yet_configured(self):
        out = self.run_plugin("guests", extras=roster(person(brief=True)))
        self.assertIn("brief on, not set up yet", out)

    def test_master_switch_state_is_visible(self):
        on = self.run_plugin("guests", extras=roster(person()))
        off = self.run_plugin("guests", extras=roster(person(), enabled=False))
        self.assertIn("Guest chatbox: ON", on)
        self.assertIn("Guest chatbox: OFF", off)

    def test_last_activity_is_reported(self):
        old = time.time() - 3 * 86400
        self.write_transcript("wilma", [{"role": "user", "text": "hi", "ts": old}])
        out = self.run_plugin("guests", extras=roster(person()))
        self.assertIn("last 3d ago", out)

    def test_a_roster_entry_the_transport_would_refuse_is_named(self):
        # An id that fails the transport's rule means that person's link 404s.
        # Silence here would leave the owner with no explanation anywhere.
        out = self.run_plugin("guests", extras=roster(person("Bad Id", "Nate")))
        self.assertIn("Nate", out)
        self.assertIn("404", out)

    def test_transcript_with_no_roster_entry_is_surfaced(self):
        self.write_transcript("expired", self.turns(4))
        out = self.run_plugin("guests", extras=roster(person()))
        self.assertIn("On disk with no roster entry: expired", out)

    def test_no_token_ever_appears_in_a_reply(self):
        self.write_transcript("wilma", self.turns(2))
        self.write_usage(per_guest={"wilma": 1}, total=1)
        for text in ("guests", "guests stats", "guests read wilma"):
            out = self.run_plugin(text, extras=roster(person()))
            self.assertNotIn(TOKEN, out, msg=text)


# --------------------------------------------------------------------------- #
# reading a conversation
# --------------------------------------------------------------------------- #

class ReadTest(_Base):
    def test_empty_transcript_reads_plainly(self):
        out = self.run_plugin("guests read wilma", extras=roster(person()))
        self.assertIn("No conversation stored for Wilma yet", out)

    def test_file_present_but_holding_no_turns(self):
        self.write_transcript("wilma", [])
        out = self.run_plugin("guests read wilma", extras=roster(person()))
        self.assertIn("no readable turns", out)

    def test_populated_transcript_is_newest_last(self):
        self.write_transcript("wilma", self.turns(4, prefix="line"))
        out = self.run_plugin("guests read wilma", extras=roster(person()))
        self.assertLess(out.index("line 0"), out.index("line 3"))
        self.assertIn("4 turns stored", out)
        self.assertIn("Wilma: line 0", out)
        self.assertIn("Ymir: line 1", out)
        self.assertNotIn("older turn", out)

    def test_cap_and_older_marker(self):
        self.write_transcript("wilma", self.turns(30, prefix="t"))
        out = self.run_plugin("guests read wilma", extras=roster(person()))
        self.assertIn("...10 older turns not shown.", out)
        self.assertNotIn("t 9\n", out)          # older than the window
        self.assertIn("t 29", out)              # newest survives
        self.assertEqual(out.count("] "), ga.DEFAULT_TURNS)

    def test_owner_can_ask_for_more_turns(self):
        self.write_transcript("wilma", self.turns(30, prefix="t"))
        out = self.run_plugin("guests read wilma 5", extras=roster(person()))
        self.assertIn("...25 older turns not shown.", out)
        self.assertEqual(out.count("] "), 5)

    def test_turn_count_is_capped_at_the_ceiling(self):
        self.write_transcript("wilma", self.turns(200, prefix="t"))
        out = self.run_plugin("guests read wilma 999", extras=roster(person()))
        self.assertEqual(out.count("] "), ga.MAX_TURNS_SHOWN)

    def test_long_turns_are_clipped_and_flattened(self):
        self.write_transcript("wilma", [
            {"role": "user", "text": "a" * 900 + "\nsecond line", "ts": time.time()}])
        out = self.run_plugin("guests read wilma", extras=roster(person()))
        self.assertIn("…", out)
        self.assertEqual(len(out.splitlines()), 2)   # header + one turn

    def test_resolution_by_id_name_and_case(self):
        self.write_transcript("wilma", self.turns(2, prefix="z"))
        for target in ("wilma", "Wilma", "WILMA", "wilma's chat"):
            out = self.run_plugin(f"guests read {target}", extras=roster(person()))
            self.assertIn("z 0", out, msg=target)

    def test_router_supplied_name_is_honored(self):
        self.write_transcript("cody", self.turns(2, prefix="c"))
        out = self.run_plugin("show me the guest chat", extras=roster(
            person(), person("cody", "Cody")), params={"guest": "Cody"})
        self.assertIn("c 0", out)

    def test_unknown_guest_is_answered_not_guessed(self):
        out = self.run_plugin("guests read bob", extras=roster(
            person(), person("cody", "Cody")))
        self.assertIn('No guest called "bob"', out)
        self.assertIn("Wilma", out)
        self.assertIn("Cody", out)

    def test_a_phrasing_with_no_read_verb_falls_back_to_the_listing(self):
        # "how are the guests doing" must not answer "no guest called doing".
        self.write_transcript("wilma", self.turns(2))
        out = self.run_plugin("how are the guests doing lately",
                              extras=roster(person()))
        self.assertIn("Guest chatbox:", out)
        self.assertNotIn("No guest called", out)

    def test_a_bare_name_after_guests_still_opens_the_conversation(self):
        self.write_transcript("wilma", self.turns(2, prefix="b"))
        out = self.run_plugin("guests wilma", extras=roster(person()))
        self.assertIn("b 0", out)

    def test_ambiguous_name_asks_instead_of_picking(self):
        out = self.run_plugin("guests read w", extras=roster(
            person(), person("wren", "Wren")))
        self.assertIn("Say the id", out)

    def test_read_without_a_name_asks_which(self):
        out = self.run_plugin("guests read", extras=roster(person()))
        self.assertIn("Which guest?", out)

    def test_orphan_transcript_is_readable_and_labeled(self):
        self.write_transcript("expired", self.turns(2, prefix="old"))
        out = self.run_plugin("guests read expired", extras=roster(person()))
        self.assertIn("old 0", out)
        self.assertIn("No roster entry any more", out)


# --------------------------------------------------------------------------- #
# broken stores
# --------------------------------------------------------------------------- #

class CorruptStoreTest(_Base):
    def test_corrupt_transcript_reads_as_a_sentence(self):
        self.write_raw("guests/wilma.json", "{not json at all")
        out = self.run_plugin("guests read wilma", extras=roster(person()))
        self.assertIn("will not parse", out)
        self.assertNotIn("Traceback", out)

    def test_corrupt_transcript_does_not_sink_the_listing(self):
        self.write_raw("guests/wilma.json", "]]]")
        self.write_transcript("cody", self.turns(2))
        out = self.run_plugin("guests", extras=roster(
            person(), person("cody", "Cody")))
        self.assertIn("transcript file unreadable", out)
        self.assertIn("Cody", out)

    def test_half_written_turns_keep_what_is_provable(self):
        self.write_transcript("wilma", [
            {"role": "user", "text": "kept", "ts": time.time()},
            {"role": "system", "text": "wrong role", "ts": time.time()},
            "not a dict",
            {"role": "assistant", "text": "also kept", "ts": "not a number"},
        ])
        out = self.run_plugin("guests read wilma", extras=roster(person()))
        self.assertIn("kept", out)
        self.assertIn("also kept", out)
        self.assertNotIn("wrong role", out)

    def test_absurd_timestamps_never_raise(self):
        self.write_raw("guests/wilma.json", json.dumps({
            "guest_id": "wilma",
            "turns": [{"role": "user", "text": "a", "ts": 1e30},
                      {"role": "assistant", "text": "b", "ts": -1e30},
                      {"role": "user", "text": "c", "ts": float("nan")}]}))
        listing = self.run_plugin("guests", extras=roster(person()))
        read = self.run_plugin("guests read wilma", extras=roster(person()))
        self.assertIn("Wilma", listing)
        self.assertIn("a", read)
        self.assertNotIn("Traceback", listing + read)

    def test_corrupt_consent_and_usage_files(self):
        self.write_raw("guests_consent.json", "{{{")
        self.write_raw("guests_usage.json", "nope")
        self.write_transcript("wilma", self.turns(2))
        listing = self.run_plugin("guests", extras=roster(person()))
        stats = self.run_plugin("guests stats", extras=roster(person()))
        self.assertIn("Wilma", listing)
        self.assertIn("0 of 120 global messages", stats)
        self.assertIn("usage file is unreadable", stats)

    def test_missing_data_directory_entirely(self):
        for path in (self.tmp / "guests").iterdir():
            path.unlink()
        (self.tmp / "guests").rmdir()
        out = self.run_plugin("guests", extras=roster(person()))
        self.assertIn("no messages yet", out)
        self.assertIn("Wilma", out)

    def test_stale_usage_file_reads_as_nothing_spent_today(self):
        (self.tmp / "guests_usage.json").write_text(json.dumps(
            {"date": "1999-01-01", "per_guest": {"wilma": 30}, "total": 30}))
        out = self.run_plugin("guests stats", extras=roster(person()))
        self.assertIn("0 of 120 global messages", out)
        self.assertIn("Wilma: 0 of 30", out)

    def test_malformed_roster_entries_never_crash(self):
        extras = {"guests": {"enabled": True,
                             "people": ["a string", {"no": "id"}, None,
                                        person()]}}
        out = self.run_plugin("guests", extras=extras)
        self.assertIn("Wilma", out)
        self.assertIn("malformed entry", out)

    def test_a_non_dict_guests_block_is_not_a_roster(self):
        out = self.run_plugin("guests", extras={"guests": ["wilma"]})
        self.assertIn("No guest chatbox is configured", out)

    def test_snapshot_failure_is_reported_not_raised(self):
        with mock.patch.object(ga, "snapshot", side_effect=RuntimeError("boom")):
            out = self.run_plugin("guests", extras=roster(person()))
        self.assertIn("Couldn't read the guest records", out)


# --------------------------------------------------------------------------- #
# stats
# --------------------------------------------------------------------------- #

class StatsTest(_Base):
    def test_totals_caps_and_near_cap_flagging(self):
        self.write_transcript("wilma", self.turns(10))
        self.write_transcript("cody", self.turns(4))
        self.write_consent({"guest_id": "wilma", "terms_version": "v1"},
                           {"guest_id": "cody", "terms_version": "v1"})
        self.write_usage(per_guest={"wilma": 25, "cody": 3}, total=28,
                         attempts_total=30, briefs={"wilma": 2})
        out = self.run_plugin("guests stats", extras=roster(
            person(), person("cody", "Cody")))
        self.assertIn("28 of 120 global messages", out)
        self.assertIn("Wilma: 25 of 30  <- near the cap", out)
        self.assertIn("Cody: 3 of 30", out)
        self.assertNotIn("Cody: 3 of 30  <-", out)
        self.assertIn("Attempts today: 30", out)
        self.assertIn("Briefs built today: 2", out)
        self.assertIn("2 guests, 14 stored turns, 2 consent rows", out)

    def test_global_cap_pressure_is_called_out(self):
        self.write_usage(per_guest={"wilma": 100}, total=100)
        out = self.run_plugin("guests stats", extras=roster(person()))
        self.assertIn("near the global cap", out)

    def test_custom_caps_from_the_roster_are_used(self):
        self.write_usage(per_guest={"wilma": 5}, total=5)
        out = self.run_plugin("guests stats", extras=roster(
            person(), daily_message_cap=10, global_daily_cap=20))
        self.assertIn("5 of 20 global messages", out)
        self.assertIn("Wilma: 5 of 10", out)

    def test_unconsented_guests_are_counted(self):
        out = self.run_plugin("guests stats", extras=roster(
            person(), person("cody", "Cody")))
        self.assertIn("2 of them have not accepted the terms", out)


# --------------------------------------------------------------------------- #
# the flat namespace
# --------------------------------------------------------------------------- #

class TraversalTest(_Base):
    ATTEMPTS = (
        "../config", "../../config.json", "guests/../../config",
        "/etc/passwd", "wilma/../cody", "Wilma", "WILMA_BRIEF",
        "wilma_brief", "a" * 80, "", ".", "..", "with space", "up\\down",
        "wilma\x00", "%2e%2e%2fconfig",
    )

    def test_valid_gid_refuses_every_traversal_shape(self):
        for bad in self.ATTEMPTS:
            self.assertFalse(ga.valid_gid(bad), msg=repr(bad))

    def test_valid_gid_accepts_what_the_transport_accepts(self):
        for good in ("wilma", "cody", "a-b_c", "g2", "x" * 64):
            self.assertTrue(ga.valid_gid(good), msg=good)

    def test_reserved_suffix_cannot_alias_a_brief_file(self):
        self.assertFalse(ga.valid_gid("wilma_brief"))

    def test_path_builders_refuse_an_unvalidated_id(self):
        for bad in ("../config", "wilma_brief", "Wilma"):
            with self.assertRaises(ValueError, msg=bad):
                ga._transcript_path(bad)
            with self.assertRaises(ValueError, msg=bad):
                ga._brief_path(bad)

    def test_loader_refuses_an_invalid_id_without_touching_disk(self):
        with mock.patch.object(ga, "_read_json") as reader:
            doc = ga._load_transcript("../../config")
        reader.assert_not_called()
        self.assertEqual(doc["turns"], [])
        self.assertEqual(doc["state"], "invalid")

    def test_a_traversal_request_reads_nothing_outside_the_guests_dir(self):
        secret = self.tmp / "secret.json"
        secret.write_text(json.dumps({"turns": [
            {"role": "user", "text": "TOP-SECRET-CANARY", "ts": time.time()}]}))
        for attempt in ("guests read ../secret", "guests read ../../etc/passwd",
                        "guests read wilma/../secret"):
            out = self.run_plugin(attempt, extras=roster(person()))
            self.assertNotIn("TOP-SECRET-CANARY", out, msg=attempt)
            self.assertIn("No guest called", out, msg=attempt)

    def test_a_stray_file_in_the_guests_dir_is_not_mistaken_for_a_guest(self):
        self.write_raw("guests/wilma_brief.json", json.dumps({"topics": ["x"]}))
        self.write_raw("guests/NotAGuest.json", json.dumps({"turns": []}))
        self.write_raw("guests/notes.txt", "hello")
        out = self.run_plugin("guests", extras=roster(person()))
        self.assertNotIn("wilma_brief", out)
        self.assertNotIn("NotAGuest", out)
        self.assertNotIn("notes", out)


# --------------------------------------------------------------------------- #
# owner-only
# --------------------------------------------------------------------------- #

class OwnerOnlyTest(_Base):
    def setUp(self):
        super().setUp()
        self.write_transcript("wilma", [
            {"role": "user", "text": "PRIVATE-GUEST-TEXT", "ts": time.time()}])

    def test_a_non_owner_source_is_refused(self):
        for source in ("guestweb", "guest", "", "agent", "tunnel"):
            out = self.run_plugin("guests", extras=roster(person()), source=source)
            self.assertIn("owner-only", out, msg=source)
            self.assertNotIn("Wilma", out, msg=source)

    def test_a_guest_principal_cannot_read_a_transcript_through_this_plugin(self):
        # Belt: the guest principal holds no capability at all. Braces: even
        # bound as one, a guest-sourced message is refused before any store is
        # opened, so the transcript text cannot reach the reply.
        self.assertEqual(C.profile(C.GUEST_PRINCIPAL), frozenset())
        self.assertEqual(C.profile(C.TRUSTED_GUEST_PRINCIPAL), frozenset({C.SEARCH}))
        with C.principal_scope(C.GUEST_PRINCIPAL):
            out = self.run_plugin("guests read wilma", extras=roster(person()),
                                  source="guestweb")
        self.assertNotIn("PRIVATE-GUEST-TEXT", out)
        self.assertIn("owner-only", out)

    def test_refusal_happens_before_any_file_is_opened(self):
        with mock.patch.object(ga, "snapshot") as snap, \
                mock.patch.object(ga, "_load_transcript") as load:
            out = self.run_plugin("guests read wilma", extras=roster(person()),
                                  source="guestweb")
        snap.assert_not_called()
        load.assert_not_called()
        self.assertIn("owner-only", out)

    def test_owner_transports_are_exactly_imessage_and_web(self):
        self.assertEqual(ga.OWNER_SOURCES, frozenset({"imessage", "web"}))
        for source in ("imessage", "web"):
            out = self.run_plugin("guests", extras=roster(person()), source=source)
            self.assertIn("Wilma", out, msg=source)

    def test_the_guest_transport_has_no_route_into_the_plugin_layer(self):
        # This is what makes "unreachable from a guest principal" structural
        # rather than a policy: the transport is handed no dispatcher and never
        # imports plugins, so no guest message can select any intent at all.
        from ymir.transports import guestweb

        params = inspect.signature(guestweb.GuestWebTransport.__init__).parameters
        for banned in ("dispatcher", "ctx", "memory", "notify", "approvals",
                       "plugins"):
            self.assertNotIn(banned, params)
        src = inspect.getsource(guestweb)
        for needle in ("from ..plugins", "import ymir.plugins", "guests_admin",
                       "from ..router", "Dispatcher"):
            self.assertNotIn(needle, src)

    def test_the_plugin_never_calls_a_brain(self):
        # AST, not a text scan: the prose above says "brain" and should be able
        # to. What must not exist is a brain REFERENCE in the code.
        names, attrs = _symbols(ga)
        self.assertNotIn("brain", names | attrs)
        for banned in ("chat", "agent", "deliberate", "guest_chat"):
            self.assertNotIn(banned, attrs, f"brain-shaped call: {banned}")

    def test_the_plugin_only_reads(self):
        # Every write verb in the stdlib file API, plus the atomic writer the
        # rest of the tree uses. A read-only view stays read-only.
        names, attrs = _symbols(ga)
        for banned in ("write_text", "write_bytes", "unlink", "rmdir", "mkdir",
                       "touch", "chmod", "rename", "replace", "mkstemp"):
            self.assertNotIn(banned, attrs, banned)
        for banned in ("open", "write_json_atomic"):
            self.assertNotIn(banned, names, banned)


# --------------------------------------------------------------------------- #
# the read view is ephemeral
# --------------------------------------------------------------------------- #

class EphemeralReadTest(_Base):
    """`Dispatcher._invoke` writes every reply into the owner's memory.db, and
    `facts` plus the nightly rollups mine that database. The read view is the
    one reply here that can quote a guest, so it is the one reply that must not
    be kept: it sets `Reply.ephemeral` and the dispatcher stores a placeholder
    instead (pinned end to end in tests/test_router.py).

    An edit that drops the flag fails here."""

    CANARY = "PRIVATE-GUEST-TEXT-51197"

    def setUp(self):
        super().setUp()
        self.write_transcript("wilma", [
            {"role": "user", "text": self.CANARY, "ts": time.time()},
            {"role": "assistant", "text": "understood", "ts": time.time()}])
        self.roster = roster(person(), person("cody", "Cody"))

    def test_the_read_view_sets_the_flag(self):
        for text in ("guests read wilma", "guest log wilma",
                     "guests show me wilma's chat", "guests wilma",
                     "read the guest conversation with wilma",
                     "guests read wilma 5"):
            reply = self.run_reply(text, extras=self.roster)
            self.assertIn(self.CANARY, reply.text, msg=text)
            self.assertTrue(reply.ephemeral, msg=text)

    def test_a_router_supplied_name_takes_the_same_path(self):
        reply = self.run_reply("show me the guest chat", extras=self.roster,
                               params={"guest": "Wilma"})
        self.assertIn(self.CANARY, reply.text)
        self.assertTrue(reply.ephemeral)

    def test_the_flag_belongs_to_the_path_not_to_the_sentence(self):
        # Empty and corrupt transcripts quote nobody, and still carry the flag:
        # the marker is on the read PATH, so no future rendering change can
        # leak by producing text where the flag was thought unnecessary.
        empty = self.run_reply("guests read cody", extras=self.roster)
        self.assertIn("No conversation stored", empty.text)
        self.assertTrue(empty.ephemeral)

        self.write_raw("guests/cody.json", "{not json")
        broken = self.run_reply("guests read cody", extras=self.roster)
        self.assertIn("will not parse", broken.text)
        self.assertTrue(broken.ephemeral)

    def test_no_reply_holding_a_guests_words_is_ever_storable(self):
        # The invariant, stated directly: if the canary is in the reply, the
        # reply is ephemeral. Checked over every phrasing this plugin answers.
        phrasings = ("guests", "guests stats", "guests usage",
                     "guests read wilma", "guests wilma",
                     "guests read bob", "guests read", "guests read v",
                     "how are the guests doing lately", "guest chatbox status",
                     "guests read ../../etc/passwd", "guests read wilma 100")
        for text in phrasings:
            reply = self.run_reply(text, extras=self.roster)
            if self.CANARY in reply.text:
                self.assertTrue(reply.ephemeral, msg=f"leaks: {text}")

    def test_the_listing_and_the_stats_are_ordinary_replies(self):
        # Deliberate: neither renders a word a guest wrote. They carry display
        # names, counts and caps, all from the owner's own roster and his own
        # machine's tallies, and he needs them in context for a follow-up.
        for text in ("guests", "guests stats", "guest chatbox status",
                     "how are the guests doing lately"):
            reply = self.run_reply(text, extras=self.roster)
            self.assertNotIn(self.CANARY, reply.text, msg=text)
            self.assertFalse(reply.ephemeral, msg=text)

    def test_answers_that_never_opened_a_transcript_are_ordinary(self):
        for text, needle in (("guests read bob", "No guest called"),
                             ("guests read", "Which guest?"),
                             ("guests read w", "Say the id")):
            reply = self.run_reply(text, extras=roster(
                person(), person("wren", "Wren")))
            self.assertIn(needle, reply.text, msg=text)
            self.assertFalse(reply.ephemeral, msg=text)

    def test_the_owner_only_refusal_is_an_ordinary_reply(self):
        reply = self.run_reply("guests read wilma", extras=self.roster,
                               source="guestweb")
        self.assertIn("owner-only", reply.text)
        self.assertNotIn(self.CANARY, reply.text)
        self.assertFalse(reply.ephemeral)

    def test_a_broken_store_message_is_an_ordinary_reply(self):
        with mock.patch.object(ga, "snapshot", side_effect=RuntimeError("boom")):
            reply = self.run_reply("guests read wilma", extras=self.roster)
        self.assertIn("Couldn't read the guest records", reply.text)
        self.assertFalse(reply.ephemeral)

    def test_the_field_exists_and_defaults_off(self):
        from ymir.events import Reply

        self.assertFalse(Reply(text="x").ephemeral)


# --------------------------------------------------------------------------- #
# manifest + routing coverage (keeps the rest of the suite green)
# --------------------------------------------------------------------------- #

class ManifestAndRoutingTest(unittest.TestCase):
    def test_declared_in_the_manifest_at_the_floor(self):
        self.assertIn("guests_admin", C.MANIFEST)
        self.assertEqual(C.profile("guests_admin"), frozenset({C.REPLY_CHANNEL}))
        for cap in C.PRIVILEGED:
            self.assertNotIn(cap, C.profile("guests_admin"))
        self.assertNotIn(C.PRIVATE_DATA, C.profile("guests_admin"))

    def test_the_self_declaration_agrees_with_the_manifest(self):
        self.assertEqual(GuestsAdminPlugin.capabilities, (C.REPLY_CHANNEL,))
        self.assertEqual(
            C.profile("guests_admin", GuestsAdminPlugin.capabilities),
            C.profile("guests_admin"))

    def test_the_gate_hands_this_principal_no_tools(self):
        who = C.Principal("guests_admin", GuestsAdminPlugin.capabilities)
        self.assertEqual(
            C.narrow(["Read", "Grep", "WebSearch", "WebFetch", "Bash"], who), [])

    def test_every_intent_lands_in_exactly_one_family(self):
        probs = families.partition_problems(GuestsAdminPlugin.intents)
        self.assertEqual(probs["unassigned"], [])
        self.assertEqual(probs["duplicates"], [])
        for intent in GuestsAdminPlugin.intents:
            self.assertIsNotNone(families.family_of(intent), intent)

    def test_no_family_name_is_shadowed(self):
        self.assertFalse(set(GuestsAdminPlugin.intents) & set(families.FAMILIES))

    def test_discovery_finds_it_with_no_intent_collision(self):
        by_intent = {}
        for plugin in discover():
            for intent in plugin.intents:
                self.assertNotIn(intent, by_intent,
                                 f"{intent} claimed twice ({plugin.name})")
                by_intent[intent] = plugin.name
        for intent in GuestsAdminPlugin.intents:
            self.assertEqual(by_intent.get(intent), "guests_admin", intent)

    def test_the_catalog_line_discriminates(self):
        entries = GuestsAdminPlugin().catalog_entries()
        self.assertEqual(len(entries), len(GuestsAdminPlugin.intents))
        for e in entries:
            self.assertIn("guest", e["description"].lower())


# --------------------------------------------------------------------------- #
# the transport pins — two modules, one convention
# --------------------------------------------------------------------------- #

class TransportPinTest(unittest.TestCase):
    """guestweb.py must not import plugins and this plugin must not import
    guestweb (it would drag FastAPI into plugin discovery), so the id rule and
    the file names are duplicated. Duplicated conventions drift; these pin
    them, exactly as tests/test_guestbrief.py pins the erasure path."""

    def test_the_id_rule_is_identical_to_the_transports(self):
        from ymir.transports import guestweb

        self.assertEqual(ga._ID_RE.pattern, guestweb._ID_RE.pattern)
        self.assertEqual(ga.RESERVED_ID_SUFFIXES, guestweb._RESERVED_ID_SUFFIXES)

    def test_the_cap_defaults_match_the_transport(self):
        from ymir.transports import guestweb

        self.assertEqual(ga.DEFAULT_DAILY_CAP, guestweb.DEFAULT_DAILY_CAP)
        self.assertEqual(ga.DEFAULT_GLOBAL_CAP, guestweb.DEFAULT_GLOBAL_CAP)

    def test_the_file_names_match_the_transports(self):
        from ymir.config import Config
        from ymir.transports.guestweb import GuestWebTransport

        with tempfile.TemporaryDirectory() as d:
            tmp = pathlib.Path(d)
            wt = GuestWebTransport(Config(extras={"guests": {}}), None,
                                   FakeTasks(), config_path=tmp / "config.json",
                                   data_dir=tmp)
            with mock.patch.object(ga, "DATA_DIR", tmp):
                for gid in ("wilma", "cody", "a-b_c"):
                    self.assertEqual(ga._transcript_path(gid),
                                     wt._transcript_path(gid), msg=gid)
                    self.assertEqual(ga._brief_path(gid), wt._brief_path(gid),
                                     msg=gid)
                self.assertEqual(ga._consent_path(), wt._consent_path)
                self.assertEqual(ga._usage_path(), wt._usage_path)

    def test_the_brief_fields_match_the_brief_plugin(self):
        from ymir.plugins import guestbrief

        self.assertEqual(set(ga.BRIEF_FIELDS), set(guestbrief.FIELDS))
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(ga, "DATA_DIR", pathlib.Path(d)):
                self.assertEqual(ga._brief_path("wilma").name,
                                 guestbrief._path("wilma").name)


# --------------------------------------------------------------------------- #
# parsing
# --------------------------------------------------------------------------- #

class ParseTest(unittest.TestCase):
    def test_list_phrasings(self):
        for text in ("guests", "guest list", "guests who", "Guests",
                     "ymir, guests", "guest roster", "guest chatbox status",
                     "who are my guests"):
            self.assertEqual(ga.parse(text)[0], "list", msg=text)

    def test_a_leftover_word_is_a_guess_not_a_read(self):
        # "guess" resolves against the roster and falls back to the listing;
        # only an explicit read verb turns a miss into "no guest called ...".
        self.assertEqual(ga.parse("how are the guests doing today")[0], "guess")
        self.assertEqual(ga.parse("guests read doing")[0], "read")

    def test_stats_phrasings(self):
        for text in ("guests stats", "guest usage", "guests quota",
                     "guests caps"):
            self.assertEqual(ga.parse(text)[0], "stats", msg=text)

    def test_read_phrasings_extract_the_name(self):
        cases = {
            "guests read wilma": "wilma",
            "guest log cody": "cody",
            "guests show me wilma's chat": "wilma",
            "read the guest conversation with cody": "cody",
            "guests transcript for sam": "sam",
        }
        for text, want in cases.items():
            mode, target, _ = ga.parse(text)
            self.assertEqual((mode, target), ("read", want), msg=text)

    def test_a_bare_name_after_guests_is_a_guess_at_that_guest(self):
        self.assertEqual(ga.parse("guests wilma")[:2], ("guess", "wilma"))

    def test_counts_are_parsed_and_bounded(self):
        self.assertEqual(ga.parse("guests read wilma 5")[2], 5)
        self.assertEqual(ga.parse("guests read wilma last 50 turns")[2], 50)
        self.assertEqual(ga.parse("guests read wilma 9999")[2],
                         ga.MAX_TURNS_SHOWN)
        self.assertEqual(ga.parse("guests read wilma 0")[2], 1)
        self.assertEqual(ga.parse("guests read wilma")[2], ga.DEFAULT_TURNS)

    def test_params_only_ever_supply_a_name(self):
        mode, target, _ = ga.parse("guests", {"guest": "Cody"})
        self.assertEqual((mode, target), ("read", "Cody"))
        # A path-shaped param is just a name that will fail to resolve; it can
        # never become a mode or a path.
        mode, target, _ = ga.parse("guests", {"guest": "../../config"})
        self.assertEqual(mode, "read")
        self.assertFalse(ga.valid_gid(target))

    def test_parse_never_raises(self):
        for text in (None, "", "   ", "guests " + "x" * 5000, "guests 🙂",
                     "read", "guests read ../../etc/passwd"):
            ga.parse(text)


if __name__ == "__main__":
    unittest.main()
