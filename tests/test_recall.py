"""Relevance-gated recall (roadmap Pillar 3) — the memory that scales.

The bug this replaces: render_learnings() took the 40 most recent lessons,
joined them and cut the STRING at 900 chars. Lessons past the budget silently
stopped applying, ordering was recency (never relevance), and every lesson
competed for one fixed budget on every message regardless of topic.

These tests pin the replacement: cheap deterministic scoring (no LLM call),
whole-lesson overflow with an index instead of a "…(more)" stub, structured
lessons, tight external-signal correction capture, and — security-critical —
the same WebFetch suppression the private facts block already had.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_recall -v
"""

from __future__ import annotations

import asyncio
import shutil
import tempfile
import time
import unittest
from pathlib import Path

from ymir.brain import Brain
from ymir.config import Config
from ymir.memory import (
    Memory,
    derive_tags,
    detect_correction,
    is_corrections_phrase,
    tokenize,
)


class _MemTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="recall_test_")
        self.m = Memory(Path(self.dir) / "memory.db")

    def tearDown(self):
        self.m.close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def _age(self, lesson: str, days: float) -> None:
        """Backdate a lesson so recency-vs-relevance can be tested."""
        self.m._db.execute(
            "UPDATE learnings SET updated_ts=?, created_ts=? WHERE lesson=?",
            (time.time() - days * 86400, time.time() - days * 86400, lesson),
        )
        self.m._db.commit()

    def _applied(self, block: str) -> list[str]:
        """The lessons injected in FULL (the 'apply these' section)."""
        if "apply these" not in block:
            return []
        head, _, rest = block.partition("apply these):\n")
        section = rest.split("\n\n", 1)[0]
        return [ln[2:] for ln in section.splitlines() if ln.startswith("- ")]

    def _indexed(self, block: str) -> list[str]:
        if "index —" not in block:
            return []
        section = block.split("index —", 1)[1].split("\n", 1)[1]
        return [ln[2:] for ln in section.splitlines() if ln.startswith("- ")]


# --------------------------------------------------------------- tokenizing


class TokenizeTest(unittest.TestCase):
    def test_drops_stopwords_and_short_words(self):
        toks = tokenize("Keep the market briefs to 5 lines")
        self.assertIn("market", toks)
        self.assertIn("line", toks)      # crude singular
        self.assertNotIn("the", toks)
        self.assertNotIn("to", toks)

    def test_plural_and_singular_match_each_other(self):
        self.assertTrue(tokenize("market briefs") & tokenize("a brief about markets"))

    def test_derive_tags_is_deterministic(self):
        a = derive_tags("keep market briefs to 5 lines")
        b = derive_tags("keep market briefs to 5 lines")
        self.assertEqual(a, b)
        self.assertIn("market", a.split())


# ------------------------------------------------------------------ scoring


class ScoringTest(_MemTest):
    def test_relevant_lesson_is_selected_over_irrelevant_ones(self):
        self.m.add_learning("keep market briefs to 5 lines")
        for i in range(20):
            self.m.add_learning(f"unrelated lesson number {i} about cooking pasta")
        block = self.m.render_learnings(query="give me a market brief")
        self.assertIn("keep market briefs to 5 lines", self._applied(block))
        self.assertEqual(len(self._applied(block)), 1)

    def test_old_relevant_beats_new_irrelevant(self):
        """The headline failure of the old renderer: recency-only ordering."""
        self.m.add_learning("default beats to 140 BPM")
        self._age("default beats to 140 BPM", days=400)
        for i in range(30):
            self.m.add_learning(f"fresh unrelated lesson {i} about email triage")
        block = self.m.render_learnings(query="make me a beat")
        self.assertIn("default beats to 140 BPM", self._applied(block))

    def test_recency_cannot_outrank_a_keyword_hit(self):
        self.m.add_learning("keep market briefs to 5 lines")
        self._age("keep market briefs to 5 lines", days=365)
        self.m.add_learning("brand new lesson about gardening")
        rows = self.m.select_learnings(query="market brief please")
        self.assertEqual(rows[0]["lesson"], "keep market briefs to 5 lines")
        self.assertGreater(rows[0]["score"], rows[1]["score"])

    def test_routed_intent_boosts_the_linked_plugin(self):
        self.m.add_learning("lead with the number, then the why", plugin="markets")
        self.m.add_learning("something else entirely about laundry")
        rows = self.m.select_learnings(query="what's going on", intent="markets")
        self.assertEqual(rows[0]["plugin"], "markets")
        self.assertGreater(rows[0]["hits"], 0)

    def test_explicit_tags_are_targetable(self):
        self.m.add_learning("ship it terse", tags="linkedin post copy")
        rows = self.m.select_learnings(query="draft a linkedin post")
        self.assertGreater(rows[0]["hits"], 0)
        self.assertEqual(rows[0]["lesson"], "ship it terse")

    def test_reinforcement_weight_breaks_ties(self):
        self.m.add_learning("cite your sources when researching")
        self.m.add_learning("name your sources when researching")
        for _ in range(4):
            self.m.add_learning("cite your sources when researching")  # reinforced
        rows = self.m.select_learnings(query="researching something")
        self.assertEqual(rows[0]["lesson"], "cite your sources when researching")

    def test_irrelevant_lessons_are_not_injected_in_full(self):
        self.m.add_learning("when I say the S14 I mean my 1996 Nissan 240SX")
        block = self.m.render_learnings(query="what's the weather like")
        self.assertNotIn("when I say the S14 I mean my 1996 Nissan 240SX",
                         self._applied(block))
        # …but it is still visible as an index line — never silently gone.
        self.assertTrue(any("S14" in ln for ln in self._indexed(block)))

    def test_scoring_makes_no_model_call(self):
        """Selection is pure Python — a Memory has no brain/network handle."""
        self.m.add_learning("keep it short")
        self.assertFalse(hasattr(self.m, "brain"))
        rows = self.m.select_learnings(query="anything")
        self.assertEqual(len(rows), 1)


# ---------------------------------------------------------- budget/overflow


class BudgetTest(_MemTest):
    def _fill(self, n=40, word="brief"):
        for i in range(n):
            self.m.add_learning(
                f"lesson {i}: when writing a {word} keep every paragraph "
                f"tight and never pad it with filler sentences number {i}"
            )

    def test_no_string_truncation_marker_anywhere(self):
        self._fill()
        block = self.m.render_learnings(query="write me a brief")
        self.assertNotIn("…(more)", block)

    def test_injected_lessons_are_always_whole(self):
        self._fill()
        stored = {r["lesson"] for r in self.m.learnings(limit=100)}
        block = self.m.render_learnings(query="write me a brief")
        applied = self._applied(block)
        self.assertTrue(applied)
        for line in applied:
            self.assertIn(line, stored)     # complete lesson, not a fragment

    def test_budget_drops_by_relevance_not_by_position(self):
        self.m.add_learning("exact match: keep the market brief to 5 lines")
        self._fill(n=30, word="essay")
        block = self.m.render_learnings(query="market brief", max_chars=200)
        self.assertEqual(self._applied(block)[0],
                         "exact match: keep the market brief to 5 lines")

    def test_overflow_is_visible_in_the_index_and_counted(self):
        self._fill(n=80)
        block = self.m.render_learnings(query="write me a brief", index_limit=5)
        self.assertLessEqual(len(self._indexed(block)), 6)  # 5 + the "+N" line
        self.assertIn("older lessons not listed", block)

    def test_max_lessons_cap_respected(self):
        self._fill(n=40)
        block = self.m.render_learnings(query="write me a brief",
                                        max_chars=100000, max_lessons=6)
        self.assertEqual(len(self._applied(block)), 6)

    def test_pinned_lesson_survives_a_topic_mismatch(self):
        self.m.add_learning("never open a reply with a preamble")
        self.m.pin_learning("preamble")
        self._fill(n=20)
        block = self.m.render_learnings(query="write me a brief")
        self.assertIn("never open a reply with a preamble", self._applied(block))

    def test_facts_overflow_drops_whole_facts(self):
        for i in range(60):
            self.m.upsert_fact("c", f"subject{i}", "prefers",
                               "a fairly long value string to eat the budget")
        block = self.m.render_facts("c", max_chars=400)
        self.assertNotIn("…(more)", block)
        # Overflow is INDEXED (one line each), not collapsed to a bare count.
        self.assertIn("Other facts on file", block)
        for line in block.splitlines():
            self.assertTrue(line.startswith("- ") or not line
                            or line.startswith("Known facts about")
                            or line.startswith("Other facts on file"))


# ------------------------------------------------- facts: pinned + index parity


class FactsPinnedGuarantee(_MemTest):
    """Pinning is the GUARANTEE: a pinned fact is injected in full no matter
    how small the budget is. Only unpinned facts compete for `max_chars`."""

    def _fill(self, n: int, chat: str = "c1") -> None:
        for i in range(n):
            self.m.upsert_fact(chat, f"subject{i}", "is",
                               "x" * 60 + f" filler value number {i}")

    def test_pinned_fact_survives_a_tiny_budget(self):
        self.m.upsert_fact("c1", "alikhan", "lives in", "Nashville TN",
                           source="explicit", pinned=True)
        self._fill(40)
        out = self.m.render_facts("c1", max_chars=120)
        self.assertIn("Nashville TN", out)

    def test_pinned_facts_are_never_the_ones_dropped(self):
        for i in range(6):
            self.m.upsert_fact("c1", f"pinned{i}", "is", "important " * 8,
                               source="explicit", pinned=True)
        self._fill(40)
        out = self.m.render_facts("c1", max_chars=200)
        for i in range(6):
            self.assertIn(f"pinned{i}", out)

    def test_unpinned_facts_still_respect_the_budget(self):
        """The exemption is for pinned rows only — unpinned facts (~98 chars a
        line here) must still be cut off by a 300-char budget."""
        self._fill(40)
        out = self.m.render_facts("c1", max_chars=300)
        injected = [ln for ln in out.split("\n\n", 1)[0].splitlines()
                    if ln.startswith("- subject")]
        self.assertLessEqual(len(injected), 4)


class FactsIndexFallback(_MemTest):
    """Overflow facts become one-line INDEX entries (mirroring the learnings
    index) instead of collapsing to a bare count — so the model always knows
    the fact exists and can ask for its full value."""

    def _fill(self, n: int, chat: str = "c1") -> None:
        for i in range(n):
            self.m.upsert_fact(chat, f"subject{i}", "is",
                               "x" * 60 + f" filler value number {i}")

    def _real(self, n: int, chat: str = "c1") -> None:
        """Facts sized like the LIVE DB, measured 2026-07-28: 151 chars of
        subject+predicate+value on average, 272 at the longest. An earlier
        ~60-char fixture flattered the budget and hid the fact that the index
        could not hold a real overflow."""
        # Real values are prose, so they must be WORDS — a single unbroken
        # padding token is dropped whole by _summarize and flatters the index.
        for i in range(n):
            self.m.upsert_fact(chat, f"subj{i}", "is",
                               f"value {i} " + "word " * 28)

    def test_overflow_facts_are_indexed_not_merely_counted(self):
        self._fill(45)
        out = self.m.render_facts("c1", max_chars=300)
        self.assertIn("subject44", out)      # newest is injected in full
        self.assertIn("subject41", out)      # older ones are at least indexed
        self.assertIn("index —", out)        # ... under the index header
        self.assertNotIn("more facts on file, not shown here", out)

    def test_index_entries_are_one_line_each(self):
        self._fill(45)
        out = self.m.render_facts("c1", max_chars=300)
        for line in out.splitlines():
            self.assertLess(len(line), 200)
        self.assertNotIn("…(more)", out)

    def test_default_budget_is_generous_enough_for_a_real_db(self):
        self._fill(45)
        out = self.m.render_facts("c1")
        self.assertGreaterEqual(out.count("\n- "), 25)

    def test_no_fact_is_invisible_on_a_realistic_db(self):
        """The success criterion: on a live-sized 45-fact DB every fact is
        either injected in full or listed in the index."""
        self.m.upsert_fact("c1", "alikhan", "lives in", "Nashville TN",
                           source="explicit", pinned=True)
        self._real(44)
        out = self.m.render_facts("c1", query="where does alikhan live")
        self.assertIn("Nashville TN", out)
        for i in range(44):
            self.assertIn(f"subj{i} is", out)


class PinnedLessonGuarantee(_MemTest):
    """`pin_learning` promises "always injected in full" — the budget and the
    `max_lessons` cap apply to unpinned lessons only."""

    def test_pinned_lessons_survive_a_tiny_budget(self):
        self.m.add_learning("always confirm before spending money",
                            domain="general", pinned=True)
        self.m.add_learning("never open a reply with a preamble",
                            domain="general", pinned=True)
        for i in range(30):
            self.m.add_learning(f"unrelated filler lesson number {i} " + "y" * 40)
        out = self.m.render_learnings(max_chars=30, query="beat", intent="studio")
        applied = self._applied(out)
        self.assertIn("always confirm before spending money", applied)
        self.assertIn("never open a reply with a preamble", applied)

    def test_many_pinned_lessons_all_appear_in_full(self):
        for i in range(8):
            self.m.add_learning(f"pinned lesson {i} " + "z" * 30, pinned=True)
        out = self.m.render_learnings(max_chars=100, max_lessons=2)
        applied = self._applied(out)
        for i in range(8):
            self.assertIn(f"pinned lesson {i} " + "z" * 30, applied)

    def test_unpinned_lessons_still_respect_the_budget(self):
        for i in range(20):
            self.m.add_learning(f"filler lesson {i} " + "w" * 40)
        out = self.m.render_learnings(max_chars=120)
        self.assertLessEqual(len(self._applied(out)), 4)


# ------------------------------------------------------- backward compatible


class BackwardCompatTest(_MemTest):
    def test_signature_and_return_shape_unchanged(self):
        self.m.add_learning("keep market briefs to 5 lines")
        out = self.m.render_learnings()           # no args, as brain used to call
        self.assertIsInstance(out, str)
        self.assertIn("keep market briefs to 5 lines", out)
        self.assertIn("learned", out.lower())
        self.assertEqual(self.m.render_learnings(900), out)   # positional max_chars

    def test_empty_store_returns_empty_string(self):
        self.assertEqual(self.m.render_learnings(), "")
        self.assertEqual(self.m.render_learnings(query="anything"), "")

    def test_ungated_falls_back_to_recency_full_text(self):
        for i in range(5):
            self.m.add_learning(f"lesson {i} about a completely separate topic")
        applied = self._applied(self.m.render_learnings())
        self.assertEqual(len(applied), 5)

    def test_learnings_rows_keep_their_old_keys(self):
        self.m.add_learning("keep it short")
        r = self.m.learnings()[0]
        for key in ("domain", "lesson", "weight", "updated_ts"):
            self.assertIn(key, r)
        for key in ("id", "tags", "plugin", "pinned", "source"):
            self.assertIn(key, r)


# ------------------------------------------------------- correction capture


class CorrectionDetectorTest(unittest.TestCase):
    """The rule must be TIGHT: a false positive writes a wrong rule into every
    future prompt, which is worse than missing a real correction."""

    def test_fires_on_rejection_plus_directive(self):
        self.assertEqual(detect_correction("no, use metric units instead"),
                         "use metric units instead")
        self.assertEqual(detect_correction("nope — keep it to 5 lines next time"),
                         "keep it to 5 lines next time")
        self.assertEqual(detect_correction("wrong, always lead with the number"),
                         "always lead with the number")

    def test_never_inverts_a_negative_instruction(self):
        """"don't" is the instruction — stripping it would reverse the lesson."""
        for t in ("don't use markdown tables in replies",
                  "do not use markdown tables in replies",
                  "never use markdown tables in replies"):
            self.assertEqual(detect_correction(t), t)

    def test_ignores_bare_rejections(self):
        for t in ("no", "nope", "nah", "no thanks", "wrong", "that's not it",
                  "nope, that's not it"):
            self.assertIsNone(detect_correction(t), t)

    def test_ignores_questions(self):
        self.assertIsNone(detect_correction("no, why did you use tables?"))
        self.assertIsNone(detect_correction("wrong — should I use metric instead?"))

    def test_ignores_plain_instructions_without_a_rejection(self):
        for t in ("use metric units instead", "keep it to 5 lines next time",
                  "make me a beat at 140 bpm"):
            self.assertIsNone(detect_correction(t), t)

    def test_ignores_long_messages(self):
        long = "no, " + ("use metric units instead and also " * 12)
        self.assertGreater(len(long), 240)
        self.assertIsNone(detect_correction(long))

    def test_ignores_rejection_without_a_directive(self):
        self.assertIsNone(detect_correction("no, that whole thing was garbage"))

    def test_corrections_phrase(self):
        for t in ("corrections", "all corrections", "auto-captured corrections"):
            self.assertTrue(is_corrections_phrase(t), t)
        self.assertFalse(is_corrections_phrase("the 140 BPM correction thing"))


class CorrectionCaptureTest(_MemTest):
    def _reply(self, chat="c", text="here is your brief"):
        self.m.add(chat, "assistant", text)

    def test_captures_after_an_assistant_reply(self):
        self._reply()
        self.m.add("c", "user", "no, use metric units instead")
        rows = self.m.learnings()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["lesson"], "use metric units instead")
        self.assertEqual(rows[0]["source"], "correction")
        self.assertTrue(rows[0]["tags"])          # scoreable immediately

    def test_ignores_a_correction_with_nothing_to_correct(self):
        self.m.add("c", "user", "no, use metric units instead")   # cold open
        self.assertEqual(self.m.learnings(), [])

    def test_ignores_a_correction_of_the_users_own_message(self):
        self.m.add("c", "user", "give me a brief")
        self.m.add("c", "user", "no, use metric units instead")
        self.assertEqual(self.m.learnings(), [])

    def test_ignores_a_stale_reply(self):
        self._reply()
        self.m._db.execute("UPDATE messages SET ts=? WHERE role='assistant'",
                           (time.time() - 3600,))
        self.m._db.commit()
        self.m.add("c", "user", "no, use metric units instead")
        self.assertEqual(self.m.learnings(), [])

    def test_never_captures_from_the_assistants_own_words(self):
        """Intrinsic self-correction degrades reasoning — only the USER's
        rejection is an external signal."""
        self.m.add("c", "assistant", "no, I should have used metric units instead")
        self.m.add("c", "assistant", "no, I should have used metric units instead")
        self.assertEqual(self.m.learnings(), [])

    def test_normal_conversation_captures_nothing(self):
        for t in ("thanks", "cool", "what's the weather", "make me a beat",
                  "no", "nope", "ok do that", "hmm not sure about that"):
            self._reply()
            self.m.add("c", "user", t)
        self.assertEqual(self.m.learnings(), [])

    def test_repeat_correction_reinforces_instead_of_duplicating(self):
        for _ in range(3):
            self._reply()
            self.m.add("c", "user", "no, use metric units instead")
        rows = self.m.learnings()
        self.assertEqual(len(rows), 1)
        self.assertGreater(rows[0]["weight"], 1.0)

    def test_capture_can_be_disabled(self):
        d = tempfile.mkdtemp(prefix="recall_off_")
        try:
            m = Memory(Path(d) / "memory.db", capture_corrections=False)
            m.add("c", "assistant", "here is your brief")
            m.add("c", "user", "no, use metric units instead")
            self.assertEqual(m.learnings(), [])
            m.close()
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_captured_lessons_are_listable_and_removable(self):
        self._reply()
        self.m.add("c", "user", "no, use metric units instead")
        self.assertEqual(len(self.m.learnings(source="correction")), 1)
        self.m.add_learning("a lesson I taught on purpose")
        self.assertEqual(self.m.forget_learning(source="correction"), 1)
        self.assertEqual([r["lesson"] for r in self.m.learnings()],
                         ["a lesson I taught on purpose"])

    def test_message_is_still_recorded_when_captured(self):
        self._reply()
        self.m.add("c", "user", "no, use metric units instead")
        hist = self.m.history("c")
        self.assertEqual(hist[-1]["content"], "no, use metric units instead")


# --------------------------------------------- brain prompt assembly / locks


def _brain_with(mem) -> Brain:
    return Brain(Config(), memory=mem)


def _capture(brain: Brain) -> dict:
    captured: dict = {}

    async def fake_cc(prompt, **kw):
        captured["prompt"] = prompt
        captured.update(kw)
        return "ok"

    brain._cc = fake_cc  # type: ignore[method-assign]
    return captured


class BrainRecallTest(_MemTest):
    """Prompt assembly: recall reaches the model, the caller's system text
    survives (the seam other branches rely on), and private memory NEVER
    rides along with a WebFetch-capable loop."""

    def setUp(self):
        super().setUp()
        self.m.add_learning("keep market briefs to 5 lines")
        self.m.add_learning("SECRETLESSON about my 1996 Nissan 240SX build")
        self.m.upsert_fact("c", "user", "lives in", "Belmont California",
                           source="explicit", pinned=True)
        self.b = _brain_with(self.m)

    def test_chat_injects_the_relevant_lesson_only(self):
        cap = _capture(self.b)
        asyncio.run(self.b.chat("give me a market brief", chat_id="c"))
        sys_text = cap.get("system", "")
        applied = self._applied(sys_text)
        self.assertIn("keep market briefs to 5 lines", applied)
        self.assertNotIn("SECRETLESSON about my 1996 Nissan 240SX build", applied)

    def test_caller_system_text_is_preserved(self):
        cap = _capture(self.b)
        asyncio.run(self.b.chat("market brief", system="CALLER SYSTEM TEXT",
                                chat_id="c"))
        self.assertIn("CALLER SYSTEM TEXT", cap.get("system", ""))
        self.assertIn("keep market briefs to 5 lines", cap.get("system", ""))

    def test_agent_without_webfetch_gets_memory(self):
        cap = _capture(self.b)
        asyncio.run(self.b.agent("market brief", tools=["Read", "WebSearch"],
                                 chat_id="c"))
        self.assertIn("keep market briefs to 5 lines", cap.get("system", ""))

    def test_agent_with_webfetch_gets_no_private_memory(self):
        """Lethal-trifecta invariant: an agent-chosen outbound GET is an exfil
        channel, so facts AND recalled lessons AND the index are suppressed."""
        cap = _capture(self.b)
        asyncio.run(self.b.agent("market brief",
                                 tools=["WebFetch", "WebSearch"], chat_id="c"))
        sys_text = cap.get("system", "")
        for private in ("keep market briefs to 5 lines", "SECRETLESSON",
                        "Belmont California", "Known facts about the user",
                        "Things you've learned", "Other lessons on file"):
            self.assertNotIn(private, sys_text)

    def test_webfetch_suppression_covers_the_index_line(self):
        """The index summarizes private lessons — it is private data too."""
        cap = _capture(self.b)
        asyncio.run(self.b.agent("unrelated topic entirely",
                                 tools=["WebFetch"], chat_id="c"))
        self.assertNotIn("240SX", cap.get("system", ""))
        self.assertNotIn("#", cap.get("system", ""))

    def test_intent_is_used_when_the_caller_knows_it(self):
        self.m.add_learning("lead with the number", plugin="markets")
        cap = _capture(self.b)
        asyncio.run(self.b.chat("what's going on", chat_id="c", intent="markets"))
        self.assertIn("lead with the number", self._applied(cap.get("system", "")))

    def test_memory_failure_never_breaks_a_call(self):
        class Broken:
            def render_facts(self, *a, **k):
                raise RuntimeError("boom")

            def render_learnings(self, *a, **k):
                raise RuntimeError("boom")

        b = _brain_with(Broken())
        self.assertEqual(b._with_facts("BASE", "c", query="x"), "BASE")

    def test_legacy_memory_without_new_kwargs_still_works(self):
        class Legacy:
            def render_facts(self, chat_id, max_chars=1500):
                return "FACTS BLOCK"

            def render_learnings(self, max_chars=900):
                return "LEARNINGS BLOCK"

        out = _brain_with(Legacy())._with_facts("BASE", "c", query="x", intent="y")
        self.assertIn("FACTS BLOCK", out)
        self.assertIn("LEARNINGS BLOCK", out)
        self.assertIn("BASE", out)


if __name__ == "__main__":
    unittest.main()
