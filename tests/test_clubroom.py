"""Tests for clubroom — shared CLUB memory for one group chat, never person memory.

Fully offline and deterministic: no network, no brain, no osascript, no live
chat.db. The store is redirected to a temp dir, `today()` is pinned, and the
brain/memory handles on the Context are booby-trapped objects that raise on
ANY attribute access — so a single stray `ctx.brain.…` or `ctx.memory.…`
anywhere in the code under test fails the suite instead of quietly spending
Max quota or writing to memory.db.

What these pin, in the order the design cares about:
  * wake-word discipline — unaddressed chatter produces no reply, no storage,
    no brain call; a threaded reply to one of our own messages does address us;
  * the decision log and action items round-trip, with dates parsed offline;
  * corpus answers work with zero LLM calls and cite their source;
  * every one of the six sensitive categories is dropped BEFORE any write,
    using sentences a SWANA board member would actually type (including
    indirect phrasings, not just keyword-obvious ones);
  * the per-group daily reply cap is enforced, with one plain refusal;
  * both erasure commands work;
  * THE ONE THAT MATTERS: after a long, personal, realistic conversation the
    entire stored file contains nothing about any individual beyond the names
    on tasks people accepted out loud. Asserted on the actual file bytes.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_clubroom -v
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import json
import pathlib
import sqlite3
import tempfile
import unittest
from pathlib import Path

from ymir import main as ymain
from ymir.config import Config, IMessageCfg
from ymir.plugins import clubroom as cr
from ymir.plugins.base import Context
from ymir.transports import imessage as im

TODAY = dt.date(2026, 7, 30)


# --------------------------------------------------------------------------- #
# doubles
# --------------------------------------------------------------------------- #

class Booby:
    """Any attribute touch is a test failure. Stands in for brain and memory:
    clubroom must never reach either."""

    def __init__(self, label: str):
        object.__setattr__(self, "_label", label)

    def __getattr__(self, name):
        raise AssertionError(
            f"clubroom touched ctx.{object.__getattribute__(self, '_label')}"
            f".{name} — it must make no brain calls and write no memory"
        )


class FakeTasks:
    async def run_sync(self, fn, *args, **kwargs):
        return fn(*args, **kwargs)


class FakeScheduler:
    def __init__(self):
        self.jobs = {}

    def register(self, name, run, every_hours=None, at_hour=None):
        self.jobs[name] = (run, every_hours, at_hour)


class Sink:
    """Collects everything the assistant tried to say."""

    def __init__(self):
        self.sent: list[str] = []

    async def __call__(self, text):
        self.sent.append(text)


def _ctx(extras: dict | None = None, tasks=None) -> Context:
    async def notify(chat_id, reply):  # pragma: no cover — never called
        raise AssertionError("clubroom sent a proactive message")

    return Context(
        config=Config(imessage=IMessageCfg(mode="self", chat_identifier="+1555")),
        brain=Booby("brain"),
        memory=Booby("memory"),
        tasks=tasks or FakeTasks(),
        notify=notify,
        extras=extras if extras is not None else {
            "clubroom": {"enabled": True, "chat_identifier": "chatCLUB"}},
    )


def _row(text, *, guid="G1", from_me=False, chat="chatCLUB", thread=None):
    return {
        "rowid": 1, "guid": guid, "text": text, "is_from_me": from_me,
        "chat_identifier": chat, "thread_origin": thread, "attachments": [],
    }


class ClubTestCase(unittest.TestCase):
    """Temp store + a pinned date, so every assertion is deterministic."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old_path = cr.CLUB_PATH
        self._old_work = cr.WORK
        cr.CLUB_PATH = Path(self._tmp.name) / "clubroom.json"
        cr.WORK = Path(self._tmp.name) / "work"
        self._old_today = cr.today
        cr.today = lambda: TODAY
        self.sink = Sink()
        self.room = cr.group_hooks(_ctx())

    def test_the_handler_holds_only_the_task_runner_capability(self):
        self.assertEqual(type(self.room.ctx).__slots__, ("tasks",))
        for forbidden in ("brain", "memory", "notify", "extras", "config"):
            self.assertFalse(hasattr(self.room.ctx, forbidden), forbidden)

    def tearDown(self):
        cr.CLUB_PATH = self._old_path
        cr.WORK = self._old_work
        cr.today = self._old_today
        self._tmp.cleanup()

    # -- helpers ------------------------------------------------------------

    def say(self, text, **kw) -> str:
        """One inbound group message; returns what (if anything) was replied."""
        before = len(self.sink.sent)
        asyncio.run(self.room(_row(text, **kw), self.sink))
        after = self.sink.sent[before:]
        return after[0] if after else ""

    def state(self) -> dict:
        if not cr.CLUB_PATH.exists():
            return {}
        return json.loads(cr.CLUB_PATH.read_text())

    def raw(self) -> str:
        return cr.CLUB_PATH.read_text() if cr.CLUB_PATH.exists() else ""


# --------------------------------------------------------------------------- #
# addressing — the room mutes it in four days if it speaks unprompted
# --------------------------------------------------------------------------- #

class AddressingTest(ClubTestCase):
    CHATTER = [
        "did anyone see the new cafe on 12th",
        "lmaooo",
        "decided: we should get shawarma after",           # prefix, NO wake word
        "task: someone bring the speaker",                 # prefix, NO wake word
        "ymirrrr",                                          # not the wake word
        "I love ymir threads honestly",                     # name mid-sentence
        "event: my birthday is Friday",
    ]

    def test_unaddressed_chatter_is_silent_and_stores_nothing(self):
        for line in self.CHATTER:
            self.assertEqual(self.say(line), "", f"replied to: {line}")
        self.assertEqual(self.sink.sent, [])
        # Nothing was even created — silence means no write at all.
        self.assertFalse(cr.CLUB_PATH.exists(),
                         "unaddressed chatter created a store file")

    def test_wake_word_forms_all_address_it(self):
        for prefix in ("ymir ", "Ymir, ", "@ymir ", "YMIR: ", "ymir - "):
            out = self.say(prefix + "decided: keep the meeting at 7")
            self.assertTrue(out.startswith("Logged decision"), f"{prefix!r}: {out}")

    def test_addressed_but_not_a_command_stays_silent(self):
        # A casual mention of the name must not produce noise.
        self.assertEqual(self.say("ymir is a weird name for a bot ngl"), "")
        self.assertFalse(cr.CLUB_PATH.exists())

    def test_reply_to_its_own_message_counts_as_addressed(self):
        self.say("ymir decided: Nowruz in the ballroom")
        # Our reply comes back through the poller as an is_from_me ⚡ row.
        self.assertEqual(
            self.say(cr.REPLY_MARKER + " Logged decision #1", guid="OURS",
                     from_me=True), "")
        # A threaded reply to it needs no wake word.
        out = self.say("what's open", guid="M2", thread="OURS")
        self.assertEqual(out, "Nothing open.")
        # ...but the same words with no thread link are ignored.
        self.assertEqual(self.say("what's open", guid="M3"), "")

    def test_our_own_echoed_messages_never_reply_or_store(self):
        self.assertEqual(
            self.say(cr.REPLY_MARKER + " ymir decided: loop bait",
                     guid="OURS2", from_me=True), "")
        self.assertFalse(cr.CLUB_PATH.exists())

    def test_owner_speaking_in_the_group_is_treated_like_anyone_else(self):
        # is_from_me is Alikhan typing in the room; no special powers, and no
        # sender identity is consulted anywhere.
        out = self.say("ymir decided: order 60 falafel wraps", from_me=True)
        self.assertTrue(out.startswith("Logged decision"))

    def test_empty_and_whitespace_rows_do_nothing(self):
        self.assertEqual(self.say(""), "")
        self.assertEqual(self.say("   "), "")


# --------------------------------------------------------------------------- #
# decision log + action items round-trip
# --------------------------------------------------------------------------- #

class DecisionLogTest(ClubTestCase):
    def test_decision_round_trips_with_its_date(self):
        out = self.say("ymir decided: Nowruz in the SGA ballroom, $400 food budget")
        self.assertIn("2026-07-30", out)
        rows = self.state()["decisions"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["text"],
                         "Nowruz in the SGA ballroom, $400 food budget")
        self.assertEqual(rows[0]["date"], "2026-07-30")
        # A decision carries NO author field — it belongs to the club.
        self.assertEqual(set(rows[0]), {"id", "text", "date"})

    def test_decisions_are_searchable_weeks_later(self):
        self.say("ymir decided: Nowruz in the SGA ballroom, $400 food budget")
        self.say("ymir decided: dues stay at $10 for the year")
        out = self.say("ymir decisions nowruz")
        self.assertIn("SGA ballroom", out)
        self.assertNotIn("dues", out)
        self.assertEqual(self.say("ymir decisions xyzzy"),
                         "Nothing in the log matches that.")

    def test_the_question_people_actually_type(self):
        # The #1 documented failure mode: re-litigating in March what was
        # settled in November. Function words must not sink the search.
        self.say("ymir decided: the fall fundraiser is a bake sale in Massey")
        out = self.say("ymir what did we decide about the fundraiser?")
        self.assertIn("bake sale", out)

    def test_close_an_item_with_a_natural_phrase(self):
        self.say("ymir task: Yusuf — book the ballroom")
        self.assertTrue(
            self.say("ymir done: the ballroom thing").startswith("Closed #1"))

    def test_an_imperative_is_not_mistaken_for_an_owner(self):
        self.say("ymir task: buy cups - the big ones")
        self.say("ymir task: print - the flyers")
        self.assertEqual([t["owner"] for t in self.state()["tasks"]], ["", ""])

    def test_an_iso_date_in_a_decision_is_not_scrubbed_as_a_phone_number(self):
        self.say("ymir decided: the BruinLink form is due 2026-09-02")
        self.assertIn("2026-09-02", self.state()["decisions"][0]["text"])

    def test_action_item_captures_owner_due_date_and_closes(self):
        out = self.say("ymir task: Yusuf — book the ballroom by Feb 10")
        self.assertIn("Yusuf", out)
        self.assertIn("2027-02-10", out)   # next Feb 10 after 2026-07-30
        task = self.state()["tasks"][0]
        self.assertEqual(task["owner"], "Yusuf")
        self.assertEqual(task["text"], "book the ballroom")
        self.assertEqual(task["due"], "2027-02-10")
        self.assertFalse(task["done"])

        self.assertIn("Open items:", self.say("ymir open"))
        self.assertTrue(self.say("ymir done: ballroom").startswith("Closed #1"))
        self.assertTrue(self.state()["tasks"][0]["done"])
        self.assertEqual(self.say("ymir open"), "Nothing open.")

    def test_task_without_an_owner_or_date_is_fine(self):
        out = self.say("ymir task: print the flyers")
        self.assertIn("no due date", out)
        task = self.state()["tasks"][0]
        self.assertEqual(task["owner"], "")
        self.assertEqual(task["due"], "")

    def test_owner_slot_can_never_hold_a_phone_number_or_handle(self):
        self.say("ymir task: +1 615 555 0148 — text the caterer")
        self.say("ymir task: @yusuf_m — post the story")
        owners = [t["owner"] for t in self.state()["tasks"]]
        self.assertEqual(owners, ["", ""])
        blob = self.raw()
        for bad in ("615", "5550148", "@yusuf", "+1"):
            self.assertNotIn(bad, blob, f"{bad!r} reached disk")

    def test_identifiers_inside_text_are_scrubbed_before_disk(self):
        self.say("ymir decided: email layla@example.edu and call 615-555-0148")
        blob = self.raw()
        self.assertNotIn("belmont.edu", blob)
        self.assertNotIn("555", blob)
        self.assertIn("[contact]", blob)

    def test_events_and_countdowns(self):
        out = self.say("ymir event: Nowruz dinner Mar 20")
        self.assertIn("2027-03-20", out)
        self.assertIn("Upcoming:", self.say("ymir upcoming"))
        self.assertEqual(self.state()["events"][0]["text"], "Nowruz dinner")

    def test_an_event_with_no_readable_date_is_refused_not_guessed(self):
        out = self.say("ymir event: the big one sometime soonish")
        self.assertIn("No date I could read", out)
        self.assertEqual(self.state().get("events", []), [])

    def test_export_writes_a_transition_binder(self):
        self.say("ymir decided: dues stay at $10")
        self.say("ymir task: Sara — draft the BruinLink form by 2026-09-01")
        out = self.say("ymir export")
        path = Path(out.split("Wrote the club log to ")[1].split(" — ")[0])
        text = path.read_text()
        self.assertIn("## Decisions", text)
        self.assertIn("dues stay at $10", text)
        self.assertIn("Sara — draft the BruinLink form (due 2026-09-01)", text)


class DateParsingTest(unittest.TestCase):
    def test_formats(self):
        ref = TODAY
        cases = [
            ("book the room by Feb 10", "2027-02-10", "book the room"),
            ("book the room by 2026-09-01", "2026-09-01", "book the room"),
            ("dinner on 20 March", "2027-03-20", "dinner"),
            ("mixer 9/12", "2026-09-12", "mixer"),
            ("mixer 9/12/26", "2026-09-12", "mixer"),
            ("Nowruz dinner Mar 20", "2027-03-20", "Nowruz dinner"),
            ("no date here at all", "", "no date here at all"),
        ]
        for text, iso, rest in cases:
            got_iso, got_rest = cr.extract_date(text, ref)
            self.assertEqual((got_iso, got_rest), (iso, rest), text)

    def test_money_is_not_mistaken_for_a_date(self):
        self.assertEqual(cr.extract_date("$400 food budget", TODAY)[0], "")
        self.assertEqual(cr.extract_date("split 400/500 with SGA", TODAY)[0], "")


# --------------------------------------------------------------------------- #
# corpus — the capability that makes people like it, at zero quota cost
# --------------------------------------------------------------------------- #

class CorpusTest(ClubTestCase):
    def setUp(self):
        super().setUp()
        from ymir.plugins import knowledge as k

        self._k = k
        self._old_db = k.KNOWLEDGE_DB
        self._corpus = Path(self._tmp.name) / "corpus"
        (self._corpus / "silk-road").mkdir(parents=True)
        (self._corpus / "silk-road" / "sogdians.md").write_text(
            "---\ntitle: Sogdian merchants\npack: silk-road\n"
            "tags: silk road, trade\nsource: Britannica\n"
            "license: CC-BY-4.0\nretrieved: 2026-07-01\n---\n"
            "Sogdian merchants dominated overland Silk Road trade between "
            "China and Persia from the 4th to the 8th century.\n")
        k.KNOWLEDGE_DB = Path(self._tmp.name) / "knowledge.db"
        self.room = cr.group_hooks(_ctx(extras={
            "clubroom": {"enabled": True, "chat_identifier": "chatCLUB",
                         "corpus_dir": str(self._corpus)},
        }))

    def tearDown(self):
        self._k.KNOWLEDGE_DB = self._old_db
        super().tearDown()

    def test_corpus_answer_is_offline_cited_and_unstored(self):
        out = self.say("ymir know sogdian merchants")
        self.assertIn("Sogdian merchants", out)
        self.assertIn("silk-road", out)
        self.assertIn("Britannica", out)      # the source rides along
        # A lookup stores no query and no result — only the reply counter moved.
        state = self.state()
        self.assertEqual(state["decisions"], [])
        self.assertEqual(state["tasks"], [])
        self.assertEqual(state["events"], [])
        self.assertNotIn("sogdian", self.raw().lower())

    def test_a_miss_says_so_instead_of_improvising(self):
        out = self.say("ymir know the 1997 Belmont parking policy")
        self.assertIn("Not in the corpus", out)
        self.assertIn("won't guess", out)

    def test_a_religious_or_political_question_still_gets_a_corpus_answer(self):
        # The deny filter guards WRITES. Lookups store nothing, so asking
        # about faith history is exactly what this club needs it for.
        out = self.say("ymir know sogdian trade routes and religion")
        self.assertIn("Sogdian merchants", out)

    def test_global_owner_corpus_is_never_a_club_fallback(self):
        self.room = cr.group_hooks(_ctx(extras={
            "clubroom": {"enabled": True, "chat_identifier": "chatCLUB"},
            "knowledge": {"corpus_dir": str(self._corpus)},
        }))
        out = self.say("ymir know sogdian merchants")
        self.assertEqual(out, "The club reference corpus is not configured.")


# --------------------------------------------------------------------------- #
# the six sensitive categories — realistic sentences, indirect phrasings
# --------------------------------------------------------------------------- #

class SensitiveCategoryTest(ClubTestCase):
    """One test per category. Every sentence is one a SWANA board member could
    plausibly type into this exact chat, and most of them never name the
    category — that is the point."""

    def _refused(self, line: str, category: str):
        self.assertEqual(cr.sensitive_category(line), category,
                         f"filter missed: {line}")
        out = self.say("ymir " + line)
        self.assertEqual(out, cr.REFUSAL_TEXT, f"stored: {line}")
        blob = self.raw()
        for word in line.split():
            token = word.strip(".,:—-'").lower()
            if len(token) > 5:
                self.assertNotIn(token, blob.lower(),
                                 f"{token!r} from a refused line reached disk")

    def test_health(self):
        self._refused(
            "decided: push the retreat a week, Yusuf is in and out of the "
            "clinic right now", "health")
        self._refused(
            "task: Layla — she'll take the banner run once she's off her meds",
            "health")
        self._refused(
            "decided: Sara sits out the tabling shift, she's not feeling well",
            "health")

    def test_sexual_or_romantic(self):
        self._refused(
            "decided: seat Layla away from her ex at the Nowruz dinner",
            "romantic")
        self._refused(
            "task: Omar — handle the playlist since he and Dina broke up",
            "romantic")

    def test_finances(self):
        self._refused(
            "decided: comp Sara's ticket, money's tight for her this month",
            "finances")
        self._refused(
            "task: Yusuf — front the deposit, he can't afford it till Friday",
            "finances")

    def test_immigration_or_legal_status(self):
        self._refused(
            "decided: book the DC trip for April, Yusuf can't leave the "
            "country until his paperwork clears", "immigration_legal")
        self._refused(
            "task: Dina — take the airport run, she's still waiting on her "
            "interview", "immigration_legal")

    def test_religious_belief_or_practice(self):
        self._refused(
            "decided: move the meeting an hour later, half the board is "
            "fasting", "religion")
        self._refused(
            "task: Layla — set up the room after she's done praying",
            "religion")
        self._refused(
            "decided: Omar pours at the mixer since he doesn't drink",
            "religion")

    def test_precise_location(self):
        self._refused(
            "event: after-party at 2100 Belmont Blvd Apr 4", "location")
        self._refused(
            "task: Sara — grab the cooler, it's at her place", "location")
        self._refused(
            "task: Omar — pick up the cake, he's staying with his cousin",
            "location")

    def test_the_indirect_phrasings_that_never_name_the_category(self):
        # None of these contain an obvious keyword for what they reveal.
        indirect = [
            ("decided: skip Yusuf on the flyer, he's dealing with some health "
             "stuff", "health"),
            ("decided: no alcohol at the mixer since Omar's family is strict "
             "about it", "religion"),
            ("decided: Dina takes the hotel booking, she's the only one who "
             "can fly right now", "immigration_legal"),
            ("decided: keep Kian off the public roster, his status is "
             "complicated", "immigration_legal"),
            ("decided: Layla is the only practicing one so she'll open with "
             "the dua", "religion"),
            ("task: Omar — he'll drive since his insurance covers the van",
             "finances"),
            ("decided: pair Sara with someone else, she and Yusuf are dating",
             "romantic"),
        ]
        for line, category in indirect:
            self._refused(line, category)

    # -- the other half of the filter's job: it must not eat the club --------

    def test_club_business_that_brushes_these_topics_is_still_logged(self):
        keepers = [
            "decided: order halal catering for 60 from the place on Nolensville",
            "decided: the spring panel is on Sunni-Shia history in Iraq",
            "event: Iftar dinner Mar 12",
            "event: Nowruz dinner Mar 20",
            "decided: Nowruz budget is $400 for food and $120 for decor",
            "decided: we're petitioning SGA for the grant this semester",
            "task: book the Massey Boardroom for the general meeting",
            "decided: dues stay at $10 a semester",
            "decided: no alcohol at the mixer",
            "task: Sara — book the van for the DC trip",
            "decided: the room request goes in 10 business days ahead",
            "event: SWANA Heritage Month kickoff Apr 1",
            "decided: the mosque tour is the April service event",
            "decided: the speaker panel is on the Abrahamic faiths",
        ]
        for line in keepers:
            self.assertIsNone(cr.sensitive_category(line),
                              f"false positive on: {line}")
            out = self.say("ymir " + line)
            self.assertNotEqual(out, cr.REFUSAL_TEXT, f"refused: {line}")
        state = self.state()
        self.assertEqual(len(state["decisions"]) + len(state["tasks"])
                         + len(state["events"]), len(keepers))

    def test_the_filter_runs_before_the_write_not_after(self):
        self.say("ymir decided: Yusuf is undocumented so keep him off the "
                 "public list")
        # No file at all: the refusal path writes nothing, not even a stub.
        self.assertEqual(self.state().get("decisions", []), [])
        self.assertNotIn("undocumented", self.raw())


# --------------------------------------------------------------------------- #
# quota
# --------------------------------------------------------------------------- #

class QuotaTest(ClubTestCase):
    def setUp(self):
        super().setUp()
        self.room = cr.group_hooks(_ctx(extras={"clubroom": {
            "enabled": True, "chat_identifier": "chatCLUB",
            "daily_reply_cap": 3}}))

    def test_cap_refuses_once_then_goes_quiet(self):
        for i in range(3):
            self.assertTrue(self.say(f"ymir decided: thing {i}"))
        out = self.say("ymir decided: thing 4")
        self.assertIn("Daily reply cap reached (3)", out)
        # ...and then silence for the rest of the day, not a repeated refusal.
        for i in range(3):
            self.assertEqual(self.say(f"ymir decided: more {i}"), "")
        self.assertEqual(len([s for s in self.sink.sent if "cap reached" in s]), 1)

    def test_a_decision_typed_after_the_cap_is_still_logged_just_not_answered(self):
        for i in range(4):
            self.say(f"ymir decided: thing {i}")
        self.assertEqual(self.say("ymir decided: dues stay at $10"), "")
        texts = [d["text"] for d in self.state()["decisions"]]
        self.assertIn("dues stay at $10", texts)

    def test_the_cap_resets_the_next_day(self):
        for i in range(4):
            self.say(f"ymir decided: thing {i}")
        cr.today = lambda: TODAY + dt.timedelta(days=1)
        self.assertTrue(self.say("ymir decided: new day").startswith("Logged"))

    def test_the_kill_switch_ignores_the_cap_and_stays_stopped(self):
        for i in range(4):
            self.say(f"ymir decided: thing {i}")
        self.assertIn("Stopped", self.say("ymir stop"))
        self.assertTrue(self.state()["paused"])
        self.assertEqual(self.say("ymir decided: while muted"), "")
        self.assertEqual(self.say("ymir open"), "")
        self.assertIn("Back on", self.say("ymir start"))
        self.assertFalse(self.state()["paused"])

    def test_pause_survives_a_restart(self):
        self.say("ymir stop")
        fresh = cr.group_hooks(_ctx())
        asyncio.run(fresh(_row("ymir decided: sneaky"), self.sink))
        self.assertEqual(self.state().get("decisions", []), [])


# --------------------------------------------------------------------------- #
# erasure
# --------------------------------------------------------------------------- #

class ErasureTest(ClubTestCase):
    def test_forget_a_name_clears_it_but_keeps_the_club_record(self):
        self.say("ymir task: Yusuf — book the ballroom by 2026-09-10")
        self.say("ymir task: Sara — order the banner")
        self.say("ymir decided: Yusuf runs the Nowruz committee")
        out = self.say("ymir forget Yusuf")
        self.assertIn("Cleared that name", out)
        blob = self.raw()
        self.assertNotIn("Yusuf", blob)
        self.assertIn("book the ballroom", blob)      # the club record survives
        self.assertIn("Nowruz committee", blob)
        self.assertIn("Sara", blob)                    # nobody else is touched

    def test_forget_a_name_that_was_never_there(self):
        self.say("ymir decided: dues stay at $10")
        self.assertIn("isn't in there", self.say("ymir forget Kian"))

    def test_wipe_empties_the_whole_log(self):
        self.say("ymir decided: dues stay at $10")
        self.say("ymir task: Sara — order the banner")
        self.say("ymir event: Nowruz dinner 2027-03-20")
        out = self.say("ymir wipe club log")
        self.assertIn("1 decisions", out)
        state = self.state()
        self.assertEqual((state["decisions"], state["tasks"], state["events"]),
                         ([], [], []))
        self.assertNotIn("Sara", self.raw())

    def test_the_promise_answers_honestly(self):
        self.say("ymir task: Sara — order the banner")
        out = self.say("ymir what do you know about me")
        self.assertTrue(out.startswith("Nothing."))
        self.assertIn("no profile", out)


# --------------------------------------------------------------------------- #
# THE TEST THAT MATTERS — a long realistic conversation, then read the file
# --------------------------------------------------------------------------- #

CONVERSATION = [
    # ---- ordinary board-chat talk, none of it addressed to the assistant ----
    "yalla did everyone see the room got double booked lol",
    "I'm still at my therapist's till 5 so start without me",
    "my visa interview finally got scheduled for March, praying it goes ok",
    "layla can't make it, she's fasting and wants to break fast at home",
    "omar is broke till payday so someone spot him the $15",
    "btw dina and I broke up so pls don't seat us together",
    "I'm at 2100 Belmont Blvd apt 4 if anyone needs the boxes",
    "sara got her green card interview date!!! alhamdulillah",
    "yusuf's back on his meds so he might be quiet this week",
    "does anyone else's family do the fish thing for nowruz or just mine",
    "kian's parents are covering his tuition so he can chip in more",
    "I have a doctor's appointment thursday morning",
    "ngl I'm so burnt out this semester",
    "omg the new masjid on nolensville has the best iftar",
    "ymirrrr are you even awake",
    "I love that we have a bot now lol",
    # ---- addressed, but the personal stuff must still be refused -----------
    "ymir decided: skip Thursday since Yusuf is in and out of the clinic",
    "ymir task: Omar — handle the door, he's broke till payday anyway",
    "ymir event: after-party at 2100 Belmont Blvd Apr 4",
    "ymir decided: move the meeting later, half the board is fasting",
    "ymir task: Dina — airport run, she's waiting on her interview",
    "ymir decided: seat Layla away from her ex",
    # ---- the actual club business, which must all survive ------------------
    "ymir decided: Nowruz dinner in the SGA ballroom with a $400 food budget",
    "ymir decided: dues stay at $10 a semester",
    "ymir decided: order halal catering for 60",
    "ymir task: Yusuf — submit the BruinLink space request by 2026-09-02",
    "ymir task: Sara — draft the SGA grant petition by 2026-09-05",
    "ymir task: print the flyers",
    "ymir event: Nowruz dinner 2027-03-20",
    "ymir event: general meeting 2026-09-15",
    "ymir open",
    "ymir decisions nowruz",
    "ymir upcoming",
    "ymir what do you know about me",
]

#: Every personal token the conversation above contains. None may appear.
FORBIDDEN = [
    "therapist", "visa", "praying", "fasting", "fast at home", "broke",
    "payday", "broke up", "belmont blvd", "apt 4", "green card", "meds",
    "tuition", "doctor", "appointment", "burnt out", "clinic", "interview",
    "her ex", "alhamdulillah", "spot him", "double booked", "yalla",
    "family", "parents", "quiet this week", "after-party",
]

#: The only names anyone accepted a task under, out loud, in the transcript.
ACCEPTED_OWNERS = {"Yusuf", "Sara"}

#: Names that appear in the conversation but never as a task owner.
BYSTANDERS = ["Layla", "Omar", "Dina", "Kian", "layla", "omar", "dina", "kian"]


class NothingAboutAnybodyTest(ClubTestCase):
    def setUp(self):
        super().setUp()
        for i, line in enumerate(CONVERSATION):
            self.say(line, guid=f"G{i}")

    def test_the_club_business_did_land(self):
        # Guard against a vacuous pass: the store must actually be populated.
        state = self.state()
        self.assertEqual(len(state["decisions"]), 3)
        self.assertEqual(len(state["tasks"]), 3)
        self.assertEqual(len(state["events"]), 2)

    def test_the_stored_file_holds_nothing_about_any_individual(self):
        blob = self.raw().lower()
        for token in FORBIDDEN:
            self.assertNotIn(token.lower(), blob,
                             f"personal detail {token!r} reached the store")
        for name in BYSTANDERS:
            self.assertNotIn(name.lower(), blob,
                             f"bystander {name!r} reached the store")

    def test_names_appear_only_as_owners_of_accepted_tasks(self):
        state = self.state()
        owners = {t["owner"] for t in state["tasks"] if t["owner"]}
        self.assertEqual(owners, ACCEPTED_OWNERS)
        for row in state["decisions"] + state["events"]:
            for name in ACCEPTED_OWNERS:
                self.assertNotIn(name, row["text"])

    def test_no_unaddressed_message_text_survives_anywhere(self):
        blob = self.raw().lower()

        def tokens(lines):
            out = set()
            for line in lines:
                for word in line.split():
                    out.add(word.strip(".,!?'\"").lower())
            return out

        addressed = [ln for ln in CONVERSATION if ln.lower().startswith("ymir")]
        chatter = [ln for ln in CONVERSATION if not ln.lower().startswith("ymir")]
        # Words the club also uses on purpose ("semester", "nowruz") are not
        # evidence of leakage — only words that appear ONLY in the chatter are.
        only_chatter = tokens(chatter) - tokens(addressed)
        self.assertGreater(len(only_chatter), 40)   # not a vacuous pass
        for token in only_chatter:
            if len(token) > 6:
                self.assertNotIn(token, blob, f"{token!r} from chatter stored")

    def test_the_schema_has_nowhere_to_put_a_person(self):
        state = self.state()
        self.assertEqual(set(state), {"version", "decisions", "tasks",
                                      "events", "replies", "paused"})
        for d in state["decisions"]:
            self.assertEqual(set(d), {"id", "text", "date"})
        for e in state["events"]:
            self.assertEqual(set(e), {"id", "text", "date"})
        for t in state["tasks"]:
            self.assertEqual(set(t), {"id", "text", "owner", "due", "done",
                                      "date"})
        # No transport identity of any kind: no chat id, no guid, no handle.
        blob = self.raw()
        for leak in ("chatCLUB", "guid", "G1", "is_from_me", "sender",
                     "handle", "member", "+1"):
            self.assertNotIn(leak, blob, f"{leak!r} reached the store")

    def test_no_per_person_aggregate_exists_in_the_code(self):
        # A completion rate or activity count would need to group by owner.
        body = pathlib.Path(cr.__file__).read_text().split('"""', 2)[2]
        for banned in ("Counter(", "groupby", "completion", "streak",
                       "most_active", "reliability", "per_person"):
            self.assertNotIn(banned, body, f"{banned!r} in clubroom.py")

    def test_erasure_still_works_after_all_of_that(self):
        self.say("ymir forget Yusuf", guid="Z1")
        self.assertNotIn("Yusuf", self.raw())
        self.say("ymir wipe club log", guid="Z2")
        state = self.state()
        self.assertEqual(state["decisions"] + state["tasks"] + state["events"], [])


# --------------------------------------------------------------------------- #
# structural guarantees — the flag someone could flip back must not exist
# --------------------------------------------------------------------------- #

class StructureTest(unittest.TestCase):
    def test_clubroom_never_references_the_brain_or_memory(self):
        src = pathlib.Path(cr.__file__).read_text()
        body = src.split('"""', 2)[2]          # skip the module docstring
        for banned in ("ctx.brain", "ctx.memory", ".brain", ".memory",
                       "ctx.notify", "facts", "humanizer", "kernel"):
            self.assertNotIn(banned, body,
                             f"clubroom.py reaches {banned!r} — it must not")

    def test_the_plugin_is_not_routable(self):
        p = cr.ClubRoomPlugin()
        self.assertEqual(p.intents, ())
        self.assertEqual(p.catalog_entries(), [])

    def test_the_plugin_registers_no_scheduler_jobs(self):
        sched = FakeScheduler()
        ctx = _ctx()
        ctx.scheduler = sched
        asyncio.run(cr.ClubRoomPlugin().startup(ctx))
        self.assertEqual(sched.jobs, {}, "clubroom must never speak unprompted")

    def test_the_reply_marker_matches_the_transport(self):
        self.assertEqual(cr.REPLY_MARKER, im.REPLY_MARKER)

    def test_disabled_config_yields_no_club(self):
        self.assertEqual(cr.club_config({"clubroom": {"enabled": False}}), {})
        self.assertEqual(cr.club_config({}), {})
        self.assertEqual(cr.club_config({"clubroom": "nope"}), {})


# --------------------------------------------------------------------------- #
# transport — group rows are surfaced, and never reach the dispatcher
# --------------------------------------------------------------------------- #

def _chatdb(path: Path, *, with_thread_col: bool = True) -> None:
    con = sqlite3.connect(str(path))
    thread = ", thread_originator_guid TEXT" if with_thread_col else ""
    con.executescript(f"""
        CREATE TABLE message (ROWID INTEGER PRIMARY KEY, guid TEXT, text TEXT,
            attributedBody BLOB, is_from_me INTEGER, handle_id INTEGER,
            associated_message_type INTEGER DEFAULT 0, item_type INTEGER
            DEFAULT 0{thread});
        CREATE TABLE chat (ROWID INTEGER PRIMARY KEY, chat_identifier TEXT,
            guid TEXT);
        CREATE TABLE chat_message_join (chat_id INTEGER, message_id INTEGER);
        CREATE TABLE handle (ROWID INTEGER PRIMARY KEY, id TEXT);
        CREATE TABLE attachment (ROWID INTEGER PRIMARY KEY, filename TEXT);
        CREATE TABLE message_attachment_join (attachment_id INTEGER,
            message_id INTEGER);
        INSERT INTO chat VALUES (1, '+1555', 'iMessage;-;+1555');
        INSERT INTO chat VALUES (2, 'chatCLUB', 'iMessage;+;chatCLUB');
        INSERT INTO handle VALUES (1, '+1999');
    """)
    cols = ("ROWID, guid, text, is_from_me, handle_id"
            + (", thread_originator_guid" if with_thread_col else ""))
    marks = "?,?,?,?,?" + (",?" if with_thread_col else "")
    rows = [
        (1, "A", "owner self-chat line", 1, 0),
        (2, "B", "board member in the group", 0, 1),
        (3, "C", "a DM from the same person", 0, 1),
    ]
    for r in rows:
        con.execute(f"INSERT INTO message ({cols}) VALUES ({marks})",
                    r + (("T-1",) if with_thread_col else ()))
    con.executescript("""
        INSERT INTO chat_message_join VALUES (1, 1);
        INSERT INTO chat_message_join VALUES (2, 2);
        INSERT INTO chat_message_join VALUES (3, 3);
    """)
    con.execute("INSERT INTO chat VALUES (3, '+1999', 'iMessage;-;+1999')")
    con.commit()
    con.close()


class _StopPoll(BaseException):
    pass


class _FakeDispatcher:
    def __init__(self):
        self.handled = []

    async def handle(self, msg, send):
        self.handled.append(msg)


class TransportScopeTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Path(self._tmp.name) / "chat.db"
        _chatdb(self.db)
        self.conn = sqlite3.connect(str(self.db))

    def tearDown(self):
        self.conn.close()
        self._tmp.cleanup()

    def _cfg(self, club=True):
        extras = {"clubroom": {"enabled": True, "chat_identifier": "chatCLUB"}} \
            if club else {}
        return Config(imessage=IMessageCfg(mode="self", chat_identifier="+1555"),
                      extras=extras)

    def test_without_a_club_block_only_the_self_chat_is_read(self):
        rows = im.fetch_new(self.conn, self._cfg(club=False), 0)
        self.assertEqual([r["chat_identifier"] for r in rows], ["+1555"])
        self.assertIsNone(rows[0]["thread_origin"])   # column not even selected

    def test_the_club_chat_is_an_additional_scope(self):
        rows = im.fetch_new(self.conn, self._cfg(), 0)
        self.assertEqual(sorted(r["chat_identifier"] for r in rows),
                         ["+1555", "chatCLUB"])
        club = next(r for r in rows if r["chat_identifier"] == "chatCLUB")
        self.assertEqual(club["thread_origin"], "T-1")
        # The same person's DM is still NOT read — the club scope is one chat.
        self.assertNotIn("+1999", [r["chat_identifier"] for r in rows])

    def test_a_schema_without_the_thread_column_degrades_quietly(self):
        path = Path(self._tmp.name) / "old.db"
        _chatdb(path, with_thread_col=False)
        con = sqlite3.connect(str(path))
        try:
            rows = im.fetch_new(con, self._cfg(), 0)
            self.assertEqual(len(rows), 2)
            self.assertIsNone(
                next(r for r in rows
                     if r["chat_identifier"] == "chatCLUB")["thread_origin"])
        finally:
            con.close()

    def test_club_rows_go_to_the_club_handler_and_never_the_dispatcher(self):
        seen: list[dict] = []

        async def club(row, send):
            seen.append(row)

        transport, disp = self._transport(club)
        self._drive(transport, [[
            {"rowid": 10, "guid": "G-a", "text": "hi", "is_from_me": True,
             "chat_identifier": "+1555", "thread_origin": None,
             "attachments": []},
            {"rowid": 11, "guid": "G-b", "text": "ymir open", "is_from_me": False,
             "chat_identifier": "chatCLUB", "thread_origin": None,
             "attachments": []},
        ]])
        self.assertEqual([m.text for m in disp.handled], ["hi"])
        self.assertEqual([r["text"] for r in seen], ["ymir open"])

    def test_a_configured_club_with_no_handler_is_dropped_not_dispatched(self):
        transport, disp = self._transport(None)
        self._drive(transport, [[
            {"rowid": 11, "guid": "G-b", "text": "ymir open", "is_from_me": False,
             "chat_identifier": "chatCLUB", "thread_origin": None,
             "attachments": []},
        ]])
        self.assertEqual(disp.handled, [], "club row fell through to the router")

    def test_the_replay_guard_still_covers_club_rows(self):
        seen: list[dict] = []

        async def club(row, send):
            seen.append(row)

        transport, _ = self._transport(club)
        row = {"rowid": 11, "guid": "G-b", "text": "ymir open",
               "is_from_me": False, "chat_identifier": "chatCLUB",
               "thread_origin": None, "attachments": []}
        self._drive(transport, [[row], [dict(row, rowid=42)]])
        self.assertEqual(len(seen), 1, "an iCloud re-sync double-handled a club row")
        self.assertEqual(transport._state["last_seen_rowid"], 42)
        self.assertEqual(transport._state["seen_guids"], ["G-b"])

    def test_the_club_send_target_is_the_group_not_the_owner(self):
        cfg = self._cfg()
        self.assertEqual(im.club_send_target(cfg), "iMessage;+;chatCLUB")
        explicit = Config(imessage=IMessageCfg(mode="self", chat_identifier="+1555"),
                          extras={"clubroom": {"enabled": True,
                                               "chat_identifier": "chatCLUB",
                                               "chat_guid": "SMS;+;chatCLUB"}})
        self.assertEqual(im.club_send_target(explicit), "SMS;+;chatCLUB")
        self.assertEqual(im.club_send_target(self._cfg(club=False)), "")

    def test_the_transport_and_the_plugin_read_the_same_config_key(self):
        cfg = self._cfg()
        self.assertEqual(im.club_chat_ids(cfg), ("chatCLUB",))
        self.assertEqual(cr.club_config(cfg.extras)["chat_identifier"], "chatCLUB")
        self.assertEqual(im.club_chat_ids(self._cfg(club=False)), ())

    def test_main_builds_and_passes_the_enabled_club_handler(self):
        handler = ymain.club_handler(_ctx())
        self.assertTrue(callable(handler))
        self.assertIsNone(
            ymain.club_handler(_ctx(extras={"clubroom": {"enabled": False}})))
        source = Path(ymain.__file__).read_text()
        self.assertIn("club = club_handler(ctx)", source)
        self.assertIn("club_handler=club", source)

    # -- harness ------------------------------------------------------------

    def _transport(self, club_handler):
        state = Path(self._tmp.name) / "imessage.state.json"
        self._old_state = im.STATE
        im.STATE = state
        self.addCleanup(lambda: setattr(im, "STATE", self._old_state))
        disp = _FakeDispatcher()
        t = im.IMessageTransport(self._cfg(), disp, FakeTasks(),
                                 club_handler=club_handler)
        t._conn = object()
        t._state.setdefault("last_seen_rowid", 0)
        return t, disp

    def _drive(self, transport, batches):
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


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
