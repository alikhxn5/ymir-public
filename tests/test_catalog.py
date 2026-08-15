"""The routing catalog: every advertised line has to discriminate.

WHY THIS FILE EXISTS
--------------------
`Brain.route` picks ONE intent from a list of `intent: description` lines, and
that one line is all the model gets. When two entries carry the same
description the choice between them is a coin flip: the model cannot see a
difference because there is none. Measured on 2026-08-10, 21 groups covering
74 of 134 entries shared a byte-identical description, most of them siblings of
one plugin (instagram/igstats/iginsights, learn/learnings, carreels/reelideas
and so on). Every one of those extra lines lengthened the routing prompt while
discriminating nothing, and the routing evaluation scored a sibling pick as an
error even though the dispatcher had sent the message to the same plugin.

The cure was per-plugin: `catalog_entries()` either rewrites the siblings so a
reader can tell them apart, or advertises one canonical intent and stops
offering the rest as separate choices. This suite is what stops the collision
coming back. It reads the catalog through `catalog_entries()`, the same call
`Dispatcher.__init__` makes, so it can never pass on a catalog the router does
not actually see.

COLLAPSED IS NOT DELETED
------------------------
An intent dropped from the catalog stays in the plugin's `intents` tuple and
stays in `Dispatcher._by_intent`, so anything that still names it (the
deterministic gate in `brain._ALIASES`, an older saved eval label, a plugin
that hands one back) still dispatches. `test_every_intent_including_the
_unadvertised_aliases_still_dispatches` is the pin for that.

Everything here is offline: plugin discovery only, no brain call, no sockets.
Run:  cd ~/ymir && bash scripts/test.sh -q -k catalog
"""

from __future__ import annotations

import difflib
import re
import unittest

from ymir.plugins.base import Context, Plugin, discover
from ymir.router import Dispatcher

#: How similar two descriptions may be before they stop discriminating. Exact
#: duplicates are the failure this file was written for; this second, softer
#: bound catches the near miss, a line copied and edited by one word. Measured
#: on the live catalog after the 2026-08-10 cleanup the most similar pair sits
#: at 0.53 (`stocks` vs `forex`, which share a sentence shape and nothing
#: else), so 0.85 leaves a wide margin and only fires on a real copy-paste.
NEAR_DUPLICATE_RATIO = 0.85


def _norm(description: str) -> str:
    """The comparison form of a description.

    Case-folded, whitespace-collapsed and stripped of trailing punctuation, so
    re-wrapping a line across source lines, capitalising a word or adding a
    full stop cannot smuggle a duplicate past this suite. Any two entries that
    a reader would call "the same sentence" normalise to the same string.
    """
    return re.sub(r"\s+", " ", str(description or "")).strip().lower().rstrip(".!?")


def _live_catalog() -> list[dict]:
    """The catalog exactly as the dispatcher builds it."""
    return [e for p in discover() for e in p.catalog_entries()]


class NormaliserTest(unittest.TestCase):
    """The guard is only as strong as what it treats as "the same line"."""

    def test_whitespace_case_and_a_trailing_period_do_not_hide_a_duplicate(self):
        base = _norm("Read the Shopify store: orders, revenue.")
        self.assertEqual(base, _norm("read   the shopify\n store: orders, revenue"))
        self.assertEqual(base, _norm("  Read the Shopify store: orders, revenue!  "))

    def test_two_genuinely_different_lines_stay_different(self):
        self.assertNotEqual(_norm("Log a workout."), _norm("Show the streak."))


class CatalogTest(unittest.TestCase):
    """Read through `catalog_entries()`, the dispatcher's own code path."""

    @classmethod
    def setUpClass(cls):
        cls.plugins = discover()
        cls.catalog = [(p, e) for p in cls.plugins for e in p.catalog_entries()]

    # ------------------------------------------------------ THE deliverable

    def test_no_two_catalog_entries_share_a_description(self):
        groups: dict[str, list[str]] = {}
        for plugin, entry in self.catalog:
            groups.setdefault(_norm(entry.get("description")), []).append(
                f"{entry.get('intent')} (from {plugin.name})")
        collisions = {d: owners for d, owners in groups.items() if len(owners) > 1}
        self.assertEqual(
            collisions, {},
            "Catalog entries sharing one description are indistinguishable to"
            " the router. Give each one a line that discriminates, or advertise"
            " a single canonical intent from the plugin's catalog_entries() and"
            " leave the rest routable but unadvertised: "
            + "; ".join(f"[{', '.join(o)}]" for o in collisions.values()))

    def test_no_two_descriptions_are_near_duplicates(self):
        norms = [(e.get("intent"), _norm(e.get("description")))
                 for _, e in self.catalog]
        worst = []
        for a in range(len(norms)):
            for b in range(a + 1, len(norms)):
                # quick_ratio and real_quick_ratio are upper bounds on ratio,
                # so skipping on them can never miss a pair over the threshold.
                m = difflib.SequenceMatcher(None, norms[a][1], norms[b][1])
                if m.real_quick_ratio() < NEAR_DUPLICATE_RATIO:
                    continue
                if m.quick_ratio() < NEAR_DUPLICATE_RATIO:
                    continue
                r = m.ratio()
                if r >= NEAR_DUPLICATE_RATIO:
                    worst.append(f"{norms[a][0]}/{norms[b][0]} at {r:.2f}")
        self.assertEqual(
            worst, [],
            "These catalog lines are near-copies of each other, so the router"
            f" has almost nothing to choose on: {', '.join(worst)}")

    # ------------------------------------------------ shape of every entry

    def test_every_entry_has_an_intent_and_a_one_line_description(self):
        for plugin, entry in self.catalog:
            intent = entry.get("intent")
            self.assertTrue(intent, f"{plugin.name}: catalog entry with no intent")
            desc = str(entry.get("description") or "")
            self.assertTrue(desc.strip(),
                            f"{intent} ({plugin.name}): empty description")
            # One LINE, because the prompt renders one entry per line and an
            # embedded newline would fake a second catalog row.
            self.assertNotIn("\n", desc,
                             f"{intent} ({plugin.name}): description spans lines")
            self.assertGreaterEqual(
                len(desc.strip()), 30,
                f"{intent} ({plugin.name}): description too short to"
                " discriminate")

    def test_no_intent_is_advertised_twice(self):
        seen: dict[str, str] = {}
        for plugin, entry in self.catalog:
            intent = entry.get("intent")
            self.assertNotIn(
                intent, seen,
                f"{intent} is advertised by both {seen.get(intent)} and"
                f" {plugin.name}. One catalog line per intent.")
            seen[intent] = plugin.name

    def test_every_advertised_intent_is_one_the_plugin_owns(self):
        # Advertising an intent outside `intents` would offer the router a
        # choice the dispatcher has no handler for, and `_by_intent` would send
        # it to the chat fallback.
        for plugin, entry in self.catalog:
            self.assertIn(
                entry.get("intent"), plugin.intents,
                f"{plugin.name} advertises {entry.get('intent')!r}, which is"
                " not in its intents tuple.")

    # ------------------------------------------- collapsed, not deleted

    def test_every_intent_including_the_unadvertised_aliases_still_dispatches(self):
        # An intent dropped from the catalog is still a live routing target:
        # `brain.gate` answers with `selfcheck` and `ps` deterministically, and
        # older phrasings and saved labels still name the aliases. Build the
        # real dispatcher and prove every one of them resolves to its plugin.
        ctx = Context(config=None, brain=None, memory=None, tasks=None,
                      notify=None, extras={"skills": {"enabled": False}})
        dispatcher = Dispatcher(ctx, self.plugins)
        for plugin in self.plugins:
            for intent in plugin.intents:
                self.assertIs(
                    dispatcher._by_intent.get(intent), plugin,
                    f"{intent} ({plugin.name}) is no longer dispatchable.")

    def test_the_collapsed_aliases_reach_the_same_plugin_as_their_canonical(self):
        # A spot check with real names, so the pin reads as an example and not
        # only as a loop. Each pair is an alias that no longer has its own
        # catalog line and the intent that replaced it.
        pairs = [
            ("igstats", "instagram"), ("iginsights", "instagram"),
            ("learnings", "learn"), ("carreels", "igrowth"),
            ("diagnostics", "selfcheck"), ("swarm", "orchestrate"),
            ("skills", "skillctl"), ("homework", "assignment"),
        ]
        ctx = Context(config=None, brain=None, memory=None, tasks=None,
                      notify=None, extras={"skills": {"enabled": False}})
        dispatcher = Dispatcher(ctx, self.plugins)
        for alias, canonical in pairs:
            owner = dispatcher._by_intent.get(alias)
            self.assertIsNotNone(owner, f"{alias} stopped dispatching entirely")
            self.assertIs(owner, dispatcher._by_intent.get(canonical),
                          f"{alias} no longer reaches the same plugin as"
                          f" {canonical}")

    # ------------------------------------- the dispatcher's own view of it

    def test_the_dispatcher_builds_the_catalog_this_suite_checked(self):
        ctx = Context(config=None, brain=None, memory=None, tasks=None,
                      notify=None, extras={"skills": {"enabled": False}})
        dispatcher = Dispatcher(ctx, self.plugins)
        self.assertEqual(dispatcher.catalog, [e for _, e in self.catalog])


class DefaultCatalogEntriesTest(unittest.TestCase):
    """The base implementation is what most plugins still use."""

    def test_a_plugin_that_does_not_override_publishes_one_line_per_intent(self):
        class OnePerIntent(Plugin):
            name = "probe"
            intents = ("alpha", "beta")
            description = "a probe plugin with two intents"

            async def handle(self, msg, params, ctx):
                return None

        self.assertEqual(
            OnePerIntent().catalog_entries(),
            [{"intent": "alpha", "description": "a probe plugin with two intents"},
             {"intent": "beta", "description": "a probe plugin with two intents"}])

    def test_the_guard_would_catch_that_default_on_a_multi_intent_plugin(self):
        # The regression this suite exists for, in miniature: two intents, one
        # description, and the check that names it.
        class OnePerIntent(Plugin):
            name = "probe"
            intents = ("alpha", "beta")
            description = "a probe plugin with two intents"

            async def handle(self, msg, params, ctx):
                return None

        norms = [_norm(e["description"]) for e in OnePerIntent().catalog_entries()]
        self.assertEqual(len(set(norms)), 1,
                         "the fixture is meant to collide")


if __name__ == "__main__":
    unittest.main()
