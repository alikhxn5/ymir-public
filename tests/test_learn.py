"""Tests for the learning loop (roadmap Pillar 3): the learnings store and its
integration into the brain's system prompt.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_learn -v
"""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

from ymir.brain import Brain
from ymir.config import Config
from ymir.memory import Memory
from ymir.plugins.learn import _FORGET, _TEACH


class MemoryLearningTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="learn_test_")
        self.m = Memory(Path(self.dir) / "memory.db")

    def tearDown(self):
        self.m.close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_add_and_render(self):
        self.assertTrue(self.m.add_learning("keep market briefs to 5 lines"))
        rows = self.m.learnings()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["lesson"], "keep market briefs to 5 lines")
        block = self.m.render_learnings()
        self.assertIn("keep market briefs to 5 lines", block)
        self.assertIn("learned", block.lower())

    def test_incremental_dedup_bumps_weight(self):
        self.m.add_learning("default beats to 140 BPM")
        self.m.add_learning("default beats to 140 BPM")
        rows = self.m.learnings()
        self.assertEqual(len(rows), 1)              # one row, not a rewrite
        self.assertGreater(rows[0]["weight"], 1.0)  # reinforced

    def test_forget(self):
        self.m.add_learning("default beats to 140 BPM")
        self.m.add_learning("always cite sources")
        self.assertEqual(self.m.forget_learning("140 BPM"), 1)
        remaining = [r["lesson"] for r in self.m.learnings()]
        self.assertEqual(remaining, ["always cite sources"])

    def test_empty_render(self):
        self.assertEqual(self.m.render_learnings(), "")

    def test_stats_exposes_bounded_learning_loop_counts(self):
        self.m.add_learning("keep market briefs to 5 lines", pinned=True)
        stats = self.m.stats()
        self.assertEqual(stats["learnings"], 1)
        self.assertEqual(stats["pinned_learnings"], 1)
        self.assertEqual(stats["facts"], 0)


class BrainIntegrationTest(unittest.TestCase):
    def test_with_facts_includes_global_learnings(self):
        d = tempfile.mkdtemp(prefix="learn_brain_")
        try:
            m = Memory(Path(d) / "memory.db")
            m.add_learning("always cite your sources")
            b = Brain(Config(), memory=m)
            # learnings are global — apply even with no chat_id / facts
            out = b._with_facts("BASE SYSTEM", chat_id=None)
            self.assertIn("always cite your sources", out)
            self.assertIn("BASE SYSTEM", out)
            m.close()
        finally:
            shutil.rmtree(d, ignore_errors=True)


class TeachRegexTest(unittest.TestCase):
    def test_strips_teaching_framing(self):
        for phrasing in [
            "learn: keep briefs short",
            "remember to keep briefs short",
            "next time, keep briefs short",
            "from now on keep briefs short",
        ]:
            self.assertEqual(_TEACH.sub("", phrasing).strip(), "keep briefs short")

    def test_forget_regex(self):
        self.assertEqual(_FORGET.sub("", "forget the 140 BPM thing").strip(), "140 BPM thing")


if __name__ == "__main__":
    unittest.main()
