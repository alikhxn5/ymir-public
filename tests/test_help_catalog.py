"""The generated capability menu, and the capability summary chat carries.

Two failures are pinned here, and both were measured on the running system:
68% of routed messages landed on the `chat` plugin, 54 of the discovered
plugins had never been routed to once, and the only thing that ever told the
owner what existed was a frozen paragraph naming 7 of 134 intents.

  PART A — `ymir/catalog_help.py` builds the menu from the LIVE catalog
  (`Dispatcher.catalog`), grouped by the partition in `ymir/families.py`.
  The test that matters is `NewPluginShowsUpTest`: drop a plugin in and the
  help output changes by itself, because there is no second copy of the list.
  Bare help stays a menu (families plus a couple of examples), never the 134
  line dump; `help <word>` reaches the long tail.

  PART B — `plugins/chat.py` injects a COMPACT, hard-bounded, generated
  summary of that same catalog into its system prompt, so the catch-all can
  point at the handler that already exists. Bounded like
  `skills.index_block`: a catalog of 500 intents injects no more text than
  today's, asserted here rather than assumed.

Everything is offline. No `claude -p`, no network, no live DATA directory: the
brain is a fake that records the system prompt it was handed, and the catalogs
are lists of dicts built in the test.

Run:  cd ~/ymir && bash scripts/test.sh -q -k help_catalog
"""

from __future__ import annotations

import asyncio
import dataclasses
import unittest

from ymir import catalog_help, families
from ymir.events import Message, Reply
from ymir.plugins import chat as chat_mod
from ymir.plugins import meta as meta_mod
from ymir.plugins.base import Context, Plugin, discover
from ymir.router import Dispatcher

# A small synthetic catalog: two live families plus the root fallback.
CATALOG = [
    {"intent": "markets", "description": "Live markets news ('how are markets')."},
    {"intent": "money", "description": "Personal cash guardrail: 'money status'."},
    {"intent": "movie", "description": "Find where to watch a movie."},
    {"intent": "chat", "description": "General chat and anything else."},
]


def live_aliases() -> dict:
    """The routable-but-unadvertised synonyms, built exactly as the dispatcher
    builds them so the fixture cannot drift from production."""
    from ymir.plugins.base import discover
    out: dict[str, str] = {}
    for p in discover():
        advertised = [e["intent"] for e in p.catalog_entries()]
        if not advertised:
            continue
        for intent in p.intents:
            if intent not in advertised:
                out[intent] = advertised[0]
    return out


def live_catalog() -> list[dict]:
    """What the dispatcher would show the router on this checkout."""
    return [e for p in discover() for e in p.catalog_entries()]


# --------------------------------------------------------------------------- #
# doubles
# --------------------------------------------------------------------------- #

class FakeTasks:
    async def run_sync(self, fn, *args, **kwargs):
        return fn(*args, **kwargs)


class FakeMemory:
    def history(self, chat_id, limit=None):
        return []


class RecordingBrain:
    """A brain that answers nothing and remembers the system prompt it got."""

    cc = True
    usage = None

    def __init__(self):
        self.calls: list[dict] = []

    async def agent(self, prompt, system="", **kw):
        self.calls.append({"prompt": prompt, "system": system, **kw})
        return "sure"


class DogPlugin(Plugin):
    """A plugin that does not exist anywhere else, so its appearance in a
    rendering can only have come from the catalog it was put in."""

    name = "dogwalker"
    intents = ("dogwalk",)
    description = "Walk the dog: 'walk the dog' books a lap around the block."

    async def handle(self, msg, params, ctx):
        return Reply(text="woof")


def ctx_with(catalog, brain=None) -> Context:
    async def notify(chat_id, reply):
        return None

    return Context(config=None, brain=brain, memory=FakeMemory(),
                   tasks=FakeTasks(), notify=notify, catalog=list(catalog))


# --------------------------------------------------------------------------- #
# PART A — the menu is generated
# --------------------------------------------------------------------------- #

class GeneratedHelpTest(unittest.TestCase):
    """Bare help, rendered against the catalog this checkout really has."""

    @classmethod
    def setUpClass(cls):
        cls.catalog = live_catalog()
        cls.text = catalog_help.help_text(cls.catalog)

    def test_every_family_with_live_members_is_shown(self):
        for name in families.FAMILIES:
            self.assertIn(catalog_help._title(name), self.text,
                          f"family {name} is missing from the help menu")

    def test_the_counts_are_the_live_counts(self):
        # The number beside a family is what discovery actually produced, so a
        # plugin landing in that family moves it with nothing to edit.
        intents = {c["intent"] for c in self.catalog}
        live = [i for i in families.FAMILIES["school"].intents if i in intents]
        self.assertIn(f"({len(live)} things)", self.text)

    def test_it_is_a_menu_not_a_dump_of_every_intent(self):
        # The old help failed by being stale; the obvious overcorrection is to
        # print all 134 intents, which is a wall of text nobody reads.
        named = [c["intent"] for c in self.catalog
                 if f'"{c["intent"]}"' in self.text]
        self.assertGreater(len(self.catalog), 100, "expected the full catalog")
        self.assertLessEqual(len(named), 2 * len(families.FAMILIES))
        self.assertLess(len(self.text.splitlines()), 30)

    def test_examples_are_phrases_the_descriptions_themselves_quote(self):
        # canvas.py's description carries ("what's due"). The menu shows that
        # phrasing rather than anything written by hand here.
        self.assertIn('"what\'s due"', self.text)

    def test_the_chat_fallback_is_not_a_menu_item(self):
        self.assertNotIn('"chat"', self.text)

    def test_it_tells_the_user_how_to_search(self):
        self.assertIn('help <word>', self.text)


class ExamplePhraseTest(unittest.TestCase):
    """Examples are lifted from live descriptions, so the lifting has to be
    conservative about prose."""

    def test_a_quoted_phrase_wins(self):
        self.assertEqual(
            catalog_help._quoted_phrase("Watch alerts: 'watch Dune' adds one."),
            "watch Dune")

    def test_a_double_quoted_phrase_may_hold_an_apostrophe(self):
        self.assertEqual(
            catalog_help._quoted_phrase('Deadlines ("what\'s due").'),
            "what's due")

    def test_an_apostrophe_in_prose_is_not_a_quote(self):
        # "Do something on the user's Mac … open and drive apps, don't guess"
        # must not render as an example of something to text.
        self.assertEqual(
            catalog_help._quoted_phrase(
                "Do something on the user's Mac, but don't guess."),
            "")

    def test_a_description_that_quotes_nothing_falls_back_to_the_intent(self):
        out = catalog_help.help_text(
            [{"intent": "widget", "description": "Does widget things."}])
        self.assertIn('"widget"', out)


class NewPluginShowsUpTest(unittest.TestCase):
    """THE point of the change: shipping a plugin changes the help output,
    with no second list to remember to edit."""

    def setUp(self):
        self.base = live_catalog()
        self.plus = self.base + DogPlugin().catalog_entries()

    def test_the_menu_changes_when_a_plugin_is_added(self):
        self.assertNotEqual(catalog_help.help_text(self.base),
                            catalog_help.help_text(self.plus))

    def test_an_unfiled_plugin_is_still_visible(self):
        # A brand new intent has no family until someone edits families.py.
        # Until then it shows under the "just added" bucket rather than being
        # silently invisible, which is the failure this whole change is about.
        out = catalog_help.help_text(self.plus)
        self.assertIn(catalog_help._MISC_TITLE, out)
        self.assertIn("walk the dog", out)

    def test_a_filed_plugin_moves_its_family_count(self):
        table = dict(families.FAMILIES)
        table["life_admin"] = families.Family(
            description=table["life_admin"].description,
            intents=table["life_admin"].intents + ("dogwalk",))
        before = catalog_help.help_text(self.base, table=families.FAMILIES)
        after = catalog_help.help_text(self.plus, table=table)
        self.assertNotEqual(before, after)
        self.assertNotIn(catalog_help._MISC_TITLE, after)  # it is filed now
        self.assertIn("dogwalk", catalog_help.search(self.plus, "dog", table))

    def test_the_search_finds_it_by_description_too(self):
        self.assertIn("dogwalk", catalog_help.search(self.plus, "block"))

    def test_the_plugin_reaches_the_owner_through_meta(self):
        # End to end through the real plugin: the help intent, a Context
        # carrying the catalog, the fake capability in the reply.
        reply = asyncio.run(meta_mod.MetaPlugin().handle(
            Message(chat_id="c", text="help", source="imessage"),
            {"intent": "help"}, ctx_with(self.plus)))
        self.assertIn("walk the dog", reply.text)
        self.assertNotIn("Say \"help\" anytime to see this again.", reply.text)


class HelpSearchTest(unittest.TestCase):
    """"help <word>" is a substring filter over intent names and descriptions."""

    @classmethod
    def setUpClass(cls):
        cls.catalog = live_catalog()
        cls.aliases = live_aliases()

    def test_it_matches_an_intent_name(self):
        out = catalog_help.search(self.catalog, "canvas")
        self.assertIn("canvas:", out)
        self.assertIn(catalog_help._title("school"), out)

    def test_it_matches_a_description(self):
        out = catalog_help.search(self.catalog, "insider")
        self.assertIn("insiders", out)

    def test_it_returns_a_handful_not_the_whole_menu(self):
        out = catalog_help.search(self.catalog, "money")
        self.assertLess(len(out.splitlines()), 15)
        self.assertNotIn(catalog_help._INTRO, out)

    def test_a_word_that_matches_nothing_says_so_and_points_at_help(self):
        out = catalog_help.search(self.catalog, "zzzznope")
        self.assertIn("Nothing I have matches", out)
        self.assertIn('Say "help"', out)

    def test_a_flood_of_matches_is_capped(self):
        many = [{"intent": f"thing{n}", "description": f"a widget number {n}"}
                for n in range(60)]
        out = catalog_help.search(many, "widget")
        self.assertLessEqual(len(out.splitlines()),
                             catalog_help.MAX_MATCHES + 8)
        self.assertIn("more", out)

    def test_an_empty_query_is_the_whole_menu(self):
        self.assertEqual(catalog_help.search(CATALOG, "  "),
                         catalog_help.help_text(CATALOG))

    def test_aliases_of_one_handler_are_named_on_one_line(self):
        # assignment / coursework / homework are the same plugin off one
        # description. Printing it three times is the wall of text in
        # miniature. Since the catalog now advertises only the canonical
        # intent, the synonyms arrive via the alias map the dispatcher builds.
        out = catalog_help.search(self.catalog, "researches them",
                                  aliases=self.aliases)
        self.assertIn("assignment / coursework / homework", out)

    def test_an_unadvertised_synonym_is_still_findable(self):
        """The dedupe keeps synonyms ROUTABLE. If help cannot find them they
        become invisible capabilities: they answer when typed and deny existing
        when asked about, which is worse than a long list."""
        for word in ("coursework", "igstats", "learnings"):
            with self.subTest(word=word):
                out = catalog_help.search(self.catalog, word,
                                          aliases=self.aliases)
                self.assertNotIn("Nothing I have matches", out)

    def test_without_the_map_a_synonym_is_invisible(self):
        """Pins WHY the map has to be threaded through: this is the regression
        that combining the help and dedupe changes produced."""
        out = catalog_help.search(self.catalog, "coursework")
        self.assertIn("Nothing I have matches", out)


class HelpQueryParsingTest(unittest.TestCase):
    def test_bare_help_has_no_query(self):
        for text in ("help", "  Help ", "help!"):
            self.assertEqual(meta_mod._help_query(text), "", text)

    def test_help_word(self):
        self.assertEqual(meta_mod._help_query("help canvas"), "canvas")
        self.assertEqual(meta_mod._help_query("Help Money"), "money")

    def test_filler_words_are_skipped(self):
        self.assertEqual(meta_mod._help_query("help me with money"), "money")

    def test_a_sentence_is_not_a_search(self):
        # "help me draft an email to my landlord" is a request for work, not a
        # request to grep the catalog for "draft".
        self.assertEqual(
            meta_mod._help_query("help me draft an email to my landlord"), "")

    def test_a_message_that_does_not_start_with_help_has_no_query(self):
        self.assertEqual(meta_mod._help_query("what can you do"), "")


class MetaFallbackTest(unittest.TestCase):
    """A Context with no catalog (a surface built without a Dispatcher) still
    answers, with the old frozen text."""

    def test_no_catalog_falls_back_to_the_frozen_menu(self):
        reply = asyncio.run(meta_mod.MetaPlugin().handle(
            Message(chat_id="c", text="help", source="imessage"),
            {"intent": "help"}, ctx_with([])))
        self.assertEqual(reply.text, meta_mod._HELP_TEXT)

    def test_the_generated_menu_replaces_it_when_a_catalog_is_there(self):
        reply = asyncio.run(meta_mod.MetaPlugin().handle(
            Message(chat_id="c", text="help", source="imessage"),
            {"intent": "help"}, ctx_with(live_catalog())))
        self.assertNotEqual(reply.text, meta_mod._HELP_TEXT)
        self.assertIn(catalog_help._INTRO, reply.text)


# --------------------------------------------------------------------------- #
# the seam: the dispatcher publishes its own catalog
# --------------------------------------------------------------------------- #

class CatalogOnContextTest(unittest.TestCase):
    def _ctx(self) -> Context:
        async def notify(chat_id, reply):
            return None

        return Context(config=None, brain=None, memory=FakeMemory(),
                       tasks=FakeTasks(), notify=notify,
                       extras={"skills": {"enabled": False}})

    def test_the_dispatcher_hands_plugins_the_list_the_router_sees(self):
        ctx = self._ctx()
        d = Dispatcher(ctx, [DogPlugin()])
        self.assertEqual(ctx.catalog, d.catalog)
        self.assertEqual([c["intent"] for c in ctx.catalog], ["dogwalk"])

    def test_the_field_has_a_default_so_old_constructions_still_work(self):
        # Context is built in main.py, in the transports and in a lot of
        # tests; a new required field would have broken every one of them.
        self.assertEqual(self._ctx().catalog, [])

    def test_the_skill_swap_carries_the_catalog(self):
        # _ctx_for replaces the brain with a skill-aware proxy via
        # dataclasses.replace, which must not drop the catalog on the floor.
        ctx = self._ctx()
        Dispatcher(ctx, [DogPlugin()])
        self.assertTrue(ctx.catalog)
        self.assertEqual(dataclasses.replace(ctx, brain=object()).catalog,
                         ctx.catalog)


# --------------------------------------------------------------------------- #
# PART B — chat knows the product exists
# --------------------------------------------------------------------------- #

class ChatCapabilitySummaryTest(unittest.TestCase):
    """The catch-all's system prompt carries a compact, generated, bounded
    summary of everything else."""

    def _run(self, catalog):
        brain = RecordingBrain()
        ctx = ctx_with(catalog, brain=brain)
        reply = asyncio.run(chat_mod.ChatPlugin().handle(
            Message(chat_id="c", text="can you check what's due?",
                    source="imessage"), {}, ctx))
        self.assertTrue(reply.text)
        return brain.calls[0]["system"]

    def test_the_summary_is_injected(self):
        system = self._run(live_catalog())
        self.assertIn(catalog_help._SUMMARY_HEAD, system)
        self.assertTrue(system.startswith(chat_mod._SYSTEM),
                        "the hard limits must stay in front of the summary")

    def test_it_is_derived_from_the_live_catalog_not_written_here(self):
        # A capability that exists only in the catalog handed in shows up; the
        # same rendering with it removed does not mention it. That is the
        # difference between generated and hardcoded.
        with_dog = self._run(live_catalog() + DogPlugin().catalog_entries())
        self.assertIn("dogwalk", with_dog)
        self.assertNotIn("dogwalk", self._run(live_catalog()))

    def test_it_names_the_catalog_and_counts_the_rest(self):
        # On a table and a catalog with no punctuation of their own, the line
        # can be read exactly: the intents it names are real, and the ones it
        # had no room for are counted rather than dropped or invented.
        table = {"fam": families.Family(description="an area",
                                        intents=("alpha", "beta", "gamma",
                                                 "delta", "epsilon"))}
        catalog = [{"intent": i, "description": f"does {i}"}
                   for i in table["fam"].intents]
        summary = catalog_help.capability_summary(catalog, table=table)
        self.assertEqual(
            summary.splitlines()[1],
            f"- fam (an area): alpha, beta, gamma +{5 - catalog_help.SUMMARY_INTENTS} more")

    def test_it_only_names_intents_that_are_really_in_the_catalog(self):
        # The prompt tells the model to offer nothing outside this list, so
        # the list itself may not carry anything the system cannot do.
        catalog = live_catalog()
        summary = catalog_help.capability_summary(catalog)
        live = {c["intent"] for c in catalog}
        for line in summary.splitlines()[1:]:
            named = line.rsplit("): ", 1)[-1] if "): " in line else ""
            self.assertTrue(named, f"unreadable summary line: {line}")
            for word in named.split(" +")[0].split(", "):
                word = word.strip().rstrip("…")
                if not word:
                    continue
                self.assertIn(word, live, f"summary names a dead intent: {word}")

    def test_it_is_family_level_not_a_line_per_intent(self):
        summary = catalog_help.capability_summary(live_catalog())
        self.assertLessEqual(len(summary.splitlines()),
                             len(families.FAMILIES) + 2)

    def test_a_growing_catalog_cannot_grow_the_prompt(self):
        # The whole reason to summarize at family level: this block rides on
        # EVERY chat message, so 500 intents must cost what 134 cost. Both
        # growth directions are checked, because they fail differently: more
        # intents lengthens a line, more families adds lines.
        flood = [{"intent": f"thing{n}", "description": f"does thing {n}"}
                 for n in range(500)]
        wide = dict(families.FAMILIES)
        for f in range(40):
            wide[f"fam{f}"] = families.Family(
                description=f"synthetic area {f}",
                intents=tuple(f"thing{f * 10 + n}" for n in range(10)))
        for summary in (catalog_help.capability_summary(live_catalog()),
                        catalog_help.capability_summary(live_catalog() + flood),
                        catalog_help.capability_summary(live_catalog() + flood,
                                                        table=wide)):
            self.assertLessEqual(len(summary), catalog_help.SUMMARY_MAX_CHARS)

    def test_a_tiny_budget_drops_lines_rather_than_overflowing(self):
        out = catalog_help.capability_summary(live_catalog(), max_chars=400)
        self.assertLessEqual(len(out), 400)

    def test_no_catalog_leaves_the_prompt_exactly_as_it_was(self):
        self.assertEqual(self._run([]), chat_mod._SYSTEM)


# --------------------------------------------------------------------------- #
# totality — help is never an error card
# --------------------------------------------------------------------------- #

class TotalityTest(unittest.TestCase):
    def test_an_empty_catalog_renders_nothing_rather_than_a_lie(self):
        self.assertEqual(catalog_help.help_text([]), "")
        self.assertEqual(catalog_help.capability_summary([]), "")

    def test_malformed_entries_are_skipped_not_raised_over(self):
        junk = [None, 42, {"description": "no intent"}, {"intent": ""},
                {"intent": "real", "description": "a real one"}]
        out = catalog_help.help_text(junk)
        self.assertIn("real", out)

    def test_a_rotted_family_table_still_lists_the_catalog(self):
        out = catalog_help.help_text(CATALOG, table={"broken": ("no", "family")})
        self.assertIn(catalog_help._MISC_TITLE, out)
        self.assertIn("markets", out)

    def test_a_rotted_family_table_still_summarizes(self):
        out = catalog_help.capability_summary(
            CATALOG, table={"broken": ("no", "family")})
        self.assertIn(families.MISC_FAMILY, out)

    def test_search_survives_junk(self):
        self.assertIsInstance(catalog_help.search([None, {}], "x"), str)


if __name__ == "__main__":
    unittest.main()
