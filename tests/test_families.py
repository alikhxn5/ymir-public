"""Fractal catalog routing — family table, grouped prompt, golden answer key.

Spec: docs/superpowers/specs/2026-07-28-fractal-routing-design.md.

What is pinned here, in order of importance:

  1. THE PARTITION RULE — every intent plugin discovery returns lives in
     exactly one family in `ymir/families.py`. Add a plugin without assigning
     its intents and this suite fails loudly, telling you where to add them.
     Same failure mode and cure as `tests/test_capabilities.py`.
  2. THE ONE-CALL INVARIANT — the fractal prompt is a re-typing of the ONE
     Claude routing call, never a second call.
  3. Prompt construction at both levels (family header + nested intent), the
     flat-list fallback when the table is malformed or matches nothing, and
     the same grouped rendering on the local shadow tier (apples-to-apples).
  4. The golden answer key: the tracked fixture is valid against the LIVE
     catalog, the loader rejects a broken key instead of half-scoring it, and
     the eval math (exact-match accuracy + per-family confusion) is correct
     on a hand-computed fixture.

Everything is offline: `Brain._cc` is stubbed, no Ollama, no `claude -p`,
no sockets. Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_families -v
"""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ymir import families
from ymir.brain import Brain
from ymir.config import Config, LocalCfg
from ymir.local import LocalBrain
from ymir.plugins.base import discover


# A small synthetic catalog spanning two families plus the root fallback.
# markets/finance -> "finances", beatedit/movie -> "media", chat -> root.
CATALOG = [
    {"intent": "markets", "description": "market brief"},
    {"intent": "finance", "description": "personal finance"},
    {"intent": "beatedit", "description": "cut video on the beat"},
    {"intent": "chat", "description": "general conversation"},
]


def _load_route_eval():
    """Import scripts/route_eval.py by path — it is a CLI, not a package."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "route_eval",
        Path(__file__).resolve().parent.parent / "scripts" / "route_eval.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ------------------------------------------------------------- the partition


class PartitionTest(unittest.TestCase):
    """Every discovered intent lives in exactly one family. This is THE test
    that makes the family table maintainable: it fails loudly the day a new
    plugin ships unassigned, and names the file to fix."""

    @classmethod
    def setUpClass(cls):
        cls.plugins = discover()
        cls.owner = {i: type(p).__module__
                     for p in cls.plugins for i in p.intents}

    def test_every_discovered_intent_is_in_exactly_one_family(self):
        probs = families.partition_problems(self.owner.keys())
        self.assertFalse(
            probs["unassigned"],
            "Intents in NO family: "
            + ", ".join(f"{i} (from {self.owner[i]})"
                        for i in probs["unassigned"])
            + " — add them to FAMILIES in ymir/families.py.")
        self.assertFalse(
            probs["duplicates"],
            f"Intents claimed by MORE THAN ONE family: {probs['duplicates']}"
            " — an intent must live in exactly one family in ymir/families.py.")

    def test_no_stale_intents_linger_in_the_table(self):
        probs = families.partition_problems(self.owner.keys())
        self.assertFalse(
            probs["stale"],
            f"FAMILIES lists intents discovery no longer produces: "
            f"{probs['stale']} — remove them from ymir/families.py.")

    def test_chat_stays_outside_the_tree(self):
        # chat is the root fallback; nesting it under a family would be a lie.
        self.assertIsNone(families.family_of(families.CHAT_INTENT))
        for name, fam in families.FAMILIES.items():
            self.assertNotIn(families.CHAT_INTENT, fam.intents,
                             f"chat may not be a member of {name}")

    def test_no_family_name_shadows_a_live_intent(self):
        # The router answers with a leaf intent. If a family name were also a
        # leaf (the spec's draft `money` vs the ledger plugin's `money`), a
        # family-name answer would silently route instead of falling back.
        shadowed = set(families.FAMILIES) & set(self.owner)
        self.assertFalse(
            shadowed, f"family name(s) shadow live intents: {shadowed}")

    def test_the_menu_is_eight_families(self):
        # The spec's two-level menu is ~8 x ~15. Changing the family count is
        # allowed — but it is a routing-prompt change, so do it on purpose.
        self.assertEqual(len(families.FAMILIES), 8)

    def test_every_family_is_well_formed(self):
        for name, fam in families.FAMILIES.items():
            self.assertTrue(fam.description.strip(), f"{name}: empty description")
            self.assertTrue(fam.intents, f"{name}: no members")

    def test_a_malformed_table_fails_the_partition_not_passes_it(self):
        # If FAMILIES rots into garbage, the partition check must report every
        # intent as unassigned (loud) rather than vacuously succeed (silent).
        probs = families.partition_problems(
            ["markets", "chat"], table={"broken": ("not", "a", "family")})
        self.assertEqual(probs["unassigned"], ["markets"])


class LookupTest(unittest.TestCase):
    def test_family_of_finds_the_owner(self):
        self.assertEqual(families.family_of("markets"), "finances")
        self.assertEqual(families.family_of("beatedit"), "media")

    def test_family_of_unknown_is_none(self):
        self.assertIsNone(families.family_of("no_such_intent"))

    def test_family_of_is_total_on_a_malformed_table(self):
        self.assertIsNone(families.family_of("markets", table={"x": None}))


# ------------------------------------------------------- rendering: 2 levels


class RenderTest(unittest.TestCase):
    def test_grouped_rendering_has_both_levels(self):
        out = families.render_catalog(CATALOG)
        # Level 1: the family line, in the same name-dash-description shape
        # as an intent line.
        self.assertIn("■ finances — markets, trading signals, personal finance",
                      out)
        self.assertIn("■ media — music, beats, video, movies, files", out)
        # Level 2: the member intents, nested, with their live descriptions.
        self.assertIn("  - markets: market brief", out)
        self.assertIn("  - finance: personal finance", out)
        self.assertIn("  - beatedit: cut video on the beat", out)

    def test_chat_renders_at_the_root_not_inside_a_family(self):
        out = families.render_catalog(CATALOG)
        self.assertIn("- chat: general conversation", out)
        chat_line = next(ln for ln in out.splitlines() if ln.startswith("- chat"))
        self.assertFalse(chat_line.startswith(" "))  # root level, not nested

    def test_families_with_no_live_member_render_nothing(self):
        out = families.render_catalog(CATALOG)
        self.assertNotIn("■ school", out)   # no school intent in CATALOG
        self.assertNotIn("■ builder", out)

    def test_an_orphan_intent_lands_visibly_under_misc(self):
        cat = CATALOG + [{"intent": "brand_new", "description": "just shipped"}]
        out = families.render_catalog(cat)
        self.assertIn(f"■ {families.MISC_FAMILY}", out)
        self.assertIn("  - brand_new: just shipped", out)  # routable, not dropped

    def test_malformed_table_falls_back_to_the_flat_list(self):
        out = families.render_catalog(
            CATALOG, table={"broken": ("not", "a", "family")})
        self.assertEqual(out, families.render_flat(CATALOG))
        self.assertNotIn("■", out)

    def test_table_matching_nothing_falls_back_to_the_flat_list(self):
        ghost = {"ghost": families.Family(description="d", intents=("nope",))}
        out = families.render_catalog(CATALOG, table=ghost)
        self.assertEqual(out, families.render_flat(CATALOG))

    def test_flat_rendering_is_the_pre_fractal_prompt_shape(self):
        self.assertEqual(
            families.render_flat(CATALOG).splitlines()[0],
            "- markets: market brief")

    def test_hint_rides_only_with_a_grouped_rendering(self):
        grouped = families.render_catalog(CATALOG)
        self.assertEqual(families.catalog_hint(grouped), families.GROUPED_HINT)
        self.assertEqual(families.catalog_hint(families.render_flat(CATALOG)), "")
        self.assertEqual(families.catalog_hint(""), "")


# ----------------------------------------------- the routing call, end to end


class RoutePromptTest(unittest.TestCase):
    """`Brain._route_cc` and the local shadow tier build the SAME grouped
    prompt, still as exactly ONE call, still with the same fallback."""

    def _brain(self) -> tuple[Brain, dict]:
        brain = Brain(Config())
        captured: dict = {"calls": 0}

        async def fake_cc(prompt, **kw):
            captured["calls"] += 1
            captured["prompt"] = prompt
            captured.update(kw)
            return '{"intent": "markets", "params": {}}'

        brain._cc = fake_cc  # type: ignore[method-assign]
        return brain, captured

    def test_route_prompt_is_grouped_at_both_levels_with_the_hint(self):
        brain, cap = self._brain()
        out = asyncio.run(brain.route("how are markets", [], CATALOG, None))
        self.assertEqual(out["intent"], "markets")
        prompt = cap["prompt"]
        self.assertIn(families.render_catalog(CATALOG), prompt)
        self.assertIn("■ finances", prompt)          # level 1
        self.assertIn("  - markets: market brief", prompt)  # level 2
        self.assertIn(families.GROUPED_HINT, prompt)

    def test_exactly_one_claude_call_per_message(self):
        brain, cap = self._brain()
        asyncio.run(brain.route("how are markets", [], CATALOG, None))
        self.assertEqual(cap["calls"], 1)

    def test_a_family_name_answer_falls_back_to_chat(self):
        # The model must answer a LEAF. If it answers a family name, the
        # existing unknown-intent guard catches it — never a KeyError, never
        # a dispatch to a nonexistent plugin.
        brain, cap = self._brain()

        async def family_answer(prompt, **kw):
            return '{"intent": "finances", "params": {}}'

        brain._cc = family_answer  # type: ignore[method-assign]
        out = asyncio.run(brain.route("how are markets", [], CATALOG, None))
        self.assertEqual(out["intent"], "chat")

    def test_family_miss_falls_back_to_the_flat_prompt(self):
        # A table that matches nothing in the catalog must yield the
        # pre-fractal flat prompt with NO two-step hint: telling the model
        # about families it cannot see is worse than saying nothing.
        brain, cap = self._brain()
        ghost = {"ghost": families.Family(description="d", intents=("nope",))}
        with mock.patch.object(families, "FAMILIES", ghost):
            asyncio.run(brain.route("how are markets", [], CATALOG, None))
        prompt = cap["prompt"]
        self.assertIn("- markets: market brief", prompt)
        self.assertNotIn("■", prompt)
        self.assertNotIn(families.GROUPED_HINT, prompt)

    def test_malformed_table_also_falls_back_to_the_flat_prompt(self):
        brain, cap = self._brain()
        with mock.patch.object(families, "FAMILIES", {"broken": None}):
            asyncio.run(brain.route("how are markets", [], CATALOG, None))
        self.assertIn("- markets: market brief", cap["prompt"])
        self.assertNotIn("■", cap["prompt"])

    def test_local_shadow_tier_sees_the_same_grouped_catalog(self):
        # Apples-to-apples: if the tiers saw different prompts, a shadow
        # disagreement would be about the prompts, not the models.
        lb = LocalBrain(LocalCfg(enabled=True, mode="shadow", model="m:1b"))
        prompt = lb._prompt("how are markets", [], CATALOG, None)
        self.assertIn(families.render_catalog(CATALOG), prompt)
        self.assertIn(families.GROUPED_HINT, prompt)


# ------------------------------------------------------------ the answer key


class GoldenFixtureTest(unittest.TestCase):
    """The TRACKED golden set must stay valid against the LIVE catalog."""

    @classmethod
    def setUpClass(cls):
        cls.mod = _load_route_eval()
        cls.rows = cls.mod.load_golden(cls.mod.GOLDEN_DEFAULT)
        cls.catalog = [e for p in discover() for e in p.catalog_entries()]

    def test_fixture_is_the_agreed_size(self):
        # The spec asks for a ~100-message hand-labeled set (80-120).
        self.assertGreaterEqual(len(self.rows), 80)
        self.assertLessEqual(len(self.rows), 130)

    def test_every_label_is_live_and_family_assigned(self):
        problems = self.mod.validate_golden(self.rows, self.catalog)
        self.assertEqual(problems, [],
                         "golden labels drifted from the live catalog/table")

    def test_every_family_is_represented(self):
        # A family with zero golden coverage can silently regress.
        covered = {self.mod.family_label(r["intent"]) for r in self.rows}
        self.assertTrue(set(families.FAMILIES) <= covered,
                        f"families with no golden rows: "
                        f"{set(families.FAMILIES) - covered}")

    def test_the_chat_fallback_is_represented(self):
        chats = [r for r in self.rows if r["intent"] == families.CHAT_INTENT]
        self.assertGreaterEqual(len(chats), 5,
                                "the golden set must test the root fallback too")


class GoldenLoaderTest(unittest.TestCase):
    """A broken answer key must be rejected loudly, never half-scored."""

    @classmethod
    def setUpClass(cls):
        cls.mod = _load_route_eval()

    def _file(self, content: str) -> Path:
        d = Path(tempfile.mkdtemp(prefix="golden_"))
        self.addCleanup(__import__("shutil").rmtree, d, True)
        p = d / "g.jsonl"
        p.write_text(content, encoding="utf-8")
        return p

    def test_a_valid_file_loads(self):
        p = self._file('{"text": "hi there", "intent": "chat"}\n'
                       '{"text": "how are markets", "intent": "markets"}\n')
        rows = self.mod.load_golden(p)
        self.assertEqual([r["intent"] for r in rows], ["chat", "markets"])

    def test_blank_lines_are_tolerated(self):
        p = self._file('\n{"text": "hi", "intent": "chat"}\n\n')
        self.assertEqual(len(self.mod.load_golden(p)), 1)

    def test_a_missing_file_is_a_clear_error(self):
        with self.assertRaises(self.mod.GoldenError):
            self.mod.load_golden("/nonexistent/golden.jsonl")

    def test_non_json_names_the_line(self):
        p = self._file('{"text": "ok", "intent": "chat"}\nnot json\n')
        with self.assertRaisesRegex(self.mod.GoldenError, ":2:"):
            self.mod.load_golden(p)

    def test_a_non_object_line_is_rejected(self):
        p = self._file('[1, 2, 3]\n')
        with self.assertRaises(self.mod.GoldenError):
            self.mod.load_golden(p)

    def test_missing_or_empty_fields_are_rejected(self):
        for bad in ('{"intent": "chat"}', '{"text": "  ", "intent": "chat"}',
                    '{"text": "x"}', '{"text": "x", "intent": ""}'):
            with self.assertRaises(self.mod.GoldenError, msg=bad):
                self.mod.load_golden(self._file(bad + "\n"))

    def test_duplicate_texts_are_rejected(self):
        p = self._file('{"text": "same", "intent": "chat"}\n'
                       '{"text": "same", "intent": "markets"}\n')
        with self.assertRaisesRegex(self.mod.GoldenError, "duplicate"):
            self.mod.load_golden(p)

    def test_an_empty_key_is_rejected(self):
        with self.assertRaisesRegex(self.mod.GoldenError, "empty"):
            self.mod.load_golden(self._file("\n"))

    def test_validate_flags_a_label_that_is_not_a_live_intent(self):
        rows = [{"text": "x", "intent": "no_such_intent"}]
        problems = self.mod.validate_golden(rows, CATALOG)
        self.assertEqual(len(problems), 1)
        self.assertIn("no_such_intent", problems[0])

    def test_validate_flags_a_label_in_no_family(self):
        cat = CATALOG + [{"intent": "orphan_intent", "description": "d"}]
        problems = self.mod.validate_golden(
            [{"text": "x", "intent": "orphan_intent"}], cat)
        self.assertEqual(len(problems), 1)
        self.assertIn("ymir/families.py", problems[0])

    def test_validate_accepts_chat_without_a_family(self):
        self.assertEqual(
            self.mod.validate_golden([{"text": "x", "intent": "chat"}], CATALOG),
            [])

    def test_golden_flag_defaults_off_and_bare_flag_uses_the_fixture(self):
        parser = self.mod.build_parser()
        self.assertIsNone(parser.parse_args([]).golden)
        self.assertEqual(parser.parse_args(["--golden"]).golden,
                         str(self.mod.GOLDEN_DEFAULT))
        self.assertEqual(parser.parse_args(["--golden", "x.jsonl"]).golden,
                         "x.jsonl")


class EvalMathTest(unittest.TestCase):
    """Exact-match accuracy + per-family confusion, on a hand-computed fixture."""

    @classmethod
    def setUpClass(cls):
        cls.mod = _load_route_eval()
        # 5 rows: 2 correct, 1 wrong-within-family, 1 wrong-cross-family,
        # 1 unanswered. Families: markets/finance=finances, beatedit=media.
        cls.triples = [
            ("a", "markets", "markets"),    # correct
            ("b", "finance", "markets"),    # miss, same family
            ("c", "beatedit", "markets"),   # miss, media -> finances
            ("d", "chat", "chat"),          # correct (root bucket)
            ("e", "movie", None),           # no answer
        ]
        cls.score = cls.mod.score_golden(cls.triples)

    def test_headline_numbers(self):
        s = self.score
        self.assertEqual((s["n"], s["scored"], s["missing"], s["correct"]),
                         (5, 4, 1, 2))
        self.assertAlmostEqual(s["accuracy"], 0.5, places=6)

    def test_per_family_breakdown(self):
        self.assertEqual(self.score["per_family"],
                         [("chat", 1, 1), ("finances", 2, 1), ("media", 1, 0)])

    def test_cross_family_confusion_excludes_within_family_misses(self):
        # finance->markets is a miss but NOT a family confusion; only the
        # media->finances jump shows up here.
        self.assertEqual(self.score["family_confusions"],
                         [(("media", "finances"), 1)])

    def test_intent_pairs_name_both_misses(self):
        self.assertEqual(dict(self.score["intent_confusions"]),
                         {("finance", "markets"): 1, ("beatedit", "markets"): 1})

    def test_perfect_run(self):
        s = self.mod.score_golden([("a", "markets", "markets"),
                                   ("b", "chat", "chat")])
        self.assertEqual(s["accuracy"], 1.0)
        self.assertEqual(s["family_confusions"], [])
        self.assertEqual(s["intent_confusions"], [])

    def test_all_unanswered_scores_zero_without_dividing_by_zero(self):
        s = self.mod.score_golden([("a", "markets", None), ("b", "chat", "")])
        self.assertEqual((s["scored"], s["missing"], s["accuracy"]), (0, 2, 0.0))

    def test_family_label_buckets(self):
        self.assertEqual(self.mod.family_label("markets"), "finances")
        self.assertEqual(self.mod.family_label("chat"), "chat")
        self.assertEqual(self.mod.family_label("never_assigned"),
                         families.MISC_FAMILY)

    def test_predictions_loader_maps_text_to_intent(self):
        d = Path(tempfile.mkdtemp(prefix="preds_"))
        self.addCleanup(__import__("shutil").rmtree, d, True)
        p = d / "p.jsonl"
        p.write_text('{"text": "hi", "intent": "chat"}\n', encoding="utf-8")
        self.assertEqual(self.mod.load_predictions(p), {"hi": "chat"})
        with self.assertRaises(self.mod.GoldenError):
            self.mod.load_predictions(d / "nope.jsonl")


if __name__ == "__main__":
    unittest.main()
