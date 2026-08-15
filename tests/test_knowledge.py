"""Tests for the knowledge plugin — offline search over the iCloud corpus.

Deterministic and offline: no network, no brain, no LLM. The index db is
redirected to a temp dir and a throwaway corpus is written in setUp (valid
pack files plus one broken-frontmatter file that must be skipped with a
warning, never a crash).

The contract these tests pin: the index builds from frontmattered markdown
in subdirectory packs; search returns at most 5 hits formatted
"title (pack) — snippet — source" with the most relevant doc first; a corpus
edit triggers a transparent rebuild on the next query; a missing/empty
corpus dir degrades to a "no corpus yet" reply; the LIKE fallback answers
the same queries when FTS5 is unavailable; "knowledge reindex" forces a
rebuild and "knowledge stats" reports file/pack counts; the refresh job
registers at reindex_hours and survives a vanished corpus.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_knowledge -v
"""

from __future__ import annotations

import asyncio
import os
import pathlib
import tempfile
import time
import unittest
from unittest import mock

from ymir.events import Message
from ymir.plugins import knowledge as k_mod
from ymir.plugins.base import Context
from ymir.plugins.knowledge import KnowledgePlugin


def _doc(title, pack, tags, source, body):
    return (
        "---\n"
        f"title: {title}\n"
        f"pack: {pack}\n"
        f"tags: {tags}\n"
        f"source: {source}\n"
        "license: CC-BY-4.0\n"
        "retrieved: 2026-07-01\n"
        "---\n"
        f"{body}\n"
    )


class FakeTasks:
    async def run_sync(self, fn, *args, **kwargs):
        return fn(*args, **kwargs)


class FakeScheduler:
    def __init__(self):
        self.jobs = {}

    def register(self, name, run, every_hours=None, at_hour=None):
        self.jobs[name] = {"run": run, "every_hours": every_hours, "at_hour": at_hour}


class FakeIMessage:
    def __init__(self, chat_identifier="owner-chat"):
        self.chat_identifier = chat_identifier


class FakeConfig:
    def __init__(self, chat_identifier="owner-chat"):
        self.imessage = FakeIMessage(chat_identifier)


class NotifySink:
    def __init__(self):
        self.sent = []

    async def __call__(self, chat_id, reply):
        self.sent.append((chat_id, reply))


def make_ctx(extras=None):
    sink = NotifySink()
    ctx = Context(
        config=FakeConfig(),
        brain=None,
        memory=None,
        tasks=FakeTasks(),
        notify=sink,
        scheduler=FakeScheduler(),
        extras=extras or {},
    )
    return ctx, sink


class KnowledgeBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        # Redirect the index db out of the repo's DATA/.
        self._orig_db = k_mod.KNOWLEDGE_DB
        k_mod.KNOWLEDGE_DB = pathlib.Path(self.tmp.name) / "knowledge.db"
        self.addCleanup(setattr, k_mod, "KNOWLEDGE_DB", self._orig_db)
        # Re-probe FTS5 per test so forced-fallback tests don't leak.
        k_mod._fts5_cache = None
        self.addCleanup(setattr, k_mod, "_fts5_cache", None)
        # Throwaway corpus: two packs, three valid docs, one broken file.
        self.corpus = pathlib.Path(self.tmp.name) / "corpus"
        (self.corpus / "python").mkdir(parents=True)
        (self.corpus / "sqlite").mkdir(parents=True)
        (self.corpus / "python" / "gil.md").write_text(_doc(
            "Python GIL", "python", "python, concurrency, threads",
            "https://example.org/gil",
            "The global interpreter lock serializes bytecode execution so "
            "only one thread runs Python at a time; IO releases it."))
        (self.corpus / "python" / "asyncio.md").write_text(_doc(
            "Asyncio event loop", "python", "python, async, coroutines",
            "https://example.org/asyncio",
            "Coroutines are scheduled on a single-threaded event loop; "
            "await yields control back to the loop."))
        (self.corpus / "sqlite" / "fts.md").write_text(_doc(
            "SQLite full-text search", "sqlite", "sqlite, fts5, search",
            "https://example.org/fts5",
            "The FTS5 extension provides full-text search with bm25 "
            "relevance ranking over indexed columns."))
        # Broken frontmatter: the fence never closes.
        (self.corpus / "sqlite" / "broken.md").write_text(
            "---\ntitle: Torn file\npack: sqlite\nno closing fence here\n")
        self.plugin = KnowledgePlugin()
        self.extras = {"knowledge": {"enabled": True,
                                     "corpus_dir": str(self.corpus)}}

    def _handle(self, text, extras=None):
        ctx, _ = make_ctx(extras=extras if extras is not None else self.extras)
        msg = Message(chat_id="owner-chat", text=text, source="imessage")
        return asyncio.run(self.plugin.handle(msg, {}, ctx))


class IndexBuildTest(KnowledgeBase):
    def test_broken_frontmatter_is_skipped_with_a_warning(self):
        with self.assertLogs("ymir.plugins.knowledge", level="WARNING") as logs:
            meta = k_mod._ensure_index(self.corpus)
        self.assertEqual(meta["docs"], "3")
        self.assertEqual(meta["skipped"], "1")
        self.assertTrue(any("broken.md" in line for line in logs.output))

    def test_stats_reports_file_and_pack_counts(self):
        reply = self._handle("knowledge stats")
        self.assertIn("3 docs", reply.text)
        self.assertIn("2 packs", reply.text)

    def test_missing_title_is_broken_too(self):
        (self.corpus / "python" / "untitled.md").write_text(
            "---\npack: python\ntags: x\n---\nbody without a title\n")
        with self.assertLogs("ymir.plugins.knowledge", level="WARNING"):
            meta = k_mod._ensure_index(self.corpus, force=True)
        self.assertEqual(meta["docs"], "3")
        self.assertEqual(meta["skipped"], "2")

    def test_pack_falls_back_to_subdirectory_name(self):
        (self.corpus / "python" / "nopack.md").write_text(
            "---\ntitle: Descriptor protocol\ntags: python\n"
            "source: https://example.org/desc\n---\n"
            "Descriptors power attribute access via dunder get and set.\n")
        k_mod._ensure_index(self.corpus, force=True)
        hits = k_mod._search(self.corpus, "descriptor protocol")
        self.assertTrue(hits)
        self.assertEqual(hits[0]["pack"], "python")


class SearchTest(KnowledgeBase):
    def test_relevance_top_hit_and_formatting(self):
        reply = self._handle("lookup sqlite full-text search")
        lines = reply.text.splitlines()
        self.assertIn("Top hits", lines[0])
        first = lines[1]
        self.assertIn("SQLite full-text search (sqlite)", first)
        self.assertIn(" — ", first)
        self.assertIn("https://example.org/fts5", first)

    def test_intent_prefixes_are_stripped_from_the_query(self):
        for prompt in ("know global interpreter lock",
                       "fact global interpreter lock",
                       "lookup global interpreter lock"):
            reply = self._handle(prompt)
            self.assertIn("Python GIL", reply.text, prompt)

    def test_no_match_says_so(self):
        reply = self._handle("lookup zebra migration patterns")
        self.assertIn("No matches", reply.text)

    def test_bare_intent_gives_usage_hint(self):
        reply = self._handle("lookup")
        self.assertIn("knowledge stats", reply.text)
        self.assertIn("knowledge reindex", reply.text)

    def test_results_capped_at_five(self):
        for i in range(7):
            (self.corpus / "python" / f"extra{i}.md").write_text(_doc(
                f"Widget note {i}", "python", "widget",
                f"https://example.org/w{i}",
                "Everything about the widget gadget appears here."))
        reply = self._handle("lookup widget gadget")
        numbered = [ln for ln in reply.text.splitlines()
                    if ln[:2] in {f"{n}." for n in range(1, 10)}]
        self.assertEqual(len(numbered), 5)

    def test_snippet_is_bounded_and_elided(self):
        (self.corpus / "python" / "long.md").write_text(_doc(
            "Long treatise", "python", "long", "https://example.org/long",
            "prelude " * 40 + "xylophone tuning theory " + "coda " * 200))
        hits = k_mod._search(self.corpus, "xylophone tuning")
        self.assertTrue(hits)
        snippet = hits[0]["snippet"]
        self.assertLessEqual(len(snippet), k_mod.SNIPPET_LEN + 2)  # + ellipses
        self.assertIn("xylophone", snippet)
        self.assertIn("…", snippet)


class ReindexTest(KnowledgeBase):
    def test_search_reindexes_when_corpus_changes(self):
        self._handle("lookup event loop")  # builds the index
        target = self.corpus / "python" / "asyncio.md"
        target.write_text(_doc(
            "Trio structured concurrency", "python", "python, async",
            "https://example.org/trio",
            "Nurseries scope child task lifetimes to a block."))
        future = time.time() + 60
        os.utime(target, (future, future))
        reply = self._handle("lookup nurseries structured concurrency")
        self.assertIn("Trio structured concurrency", reply.text)

    def test_fresh_index_is_not_rebuilt(self):
        k_mod._ensure_index(self.corpus)
        with mock.patch.object(k_mod, "_build_index") as build:
            k_mod._ensure_index(self.corpus)
        build.assert_not_called()

    def test_reindex_subcommand_forces_a_rebuild(self):
        k_mod._ensure_index(self.corpus)
        with mock.patch.object(
                k_mod, "_build_index", wraps=k_mod._build_index) as build:
            reply = self._handle("knowledge reindex")
        build.assert_called_once()
        self.assertIn("Reindexed", reply.text)
        self.assertIn("3 docs", reply.text)

    def test_mode_flip_triggers_a_rebuild(self):
        meta = k_mod._ensure_index(self.corpus)
        if meta["mode"] != "fts5":
            self.skipTest("runtime sqlite has no FTS5")
        with mock.patch.object(k_mod, "_fts5_available", return_value=False):
            meta = k_mod._ensure_index(self.corpus)
        self.assertEqual(meta["mode"], "like")


class MissingCorpusTest(KnowledgeBase):
    def test_missing_dir_replies_no_corpus(self):
        extras = {"knowledge": {"corpus_dir": str(
            pathlib.Path(self.tmp.name) / "nowhere")}}
        for prompt in ("lookup anything", "knowledge stats", "knowledge reindex"):
            reply = self._handle(prompt, extras=extras)
            self.assertIn("no corpus yet", reply.text.lower(), prompt)

    def test_empty_dir_replies_no_corpus(self):
        empty = pathlib.Path(self.tmp.name) / "empty"
        empty.mkdir()
        reply = self._handle(
            "lookup anything", extras={"knowledge": {"corpus_dir": str(empty)}})
        self.assertIn("no corpus yet", reply.text.lower())

    def test_missing_config_block_still_replies(self):
        # Default corpus dir won't exist in CI — graceful text, never a crash.
        with mock.patch.object(k_mod, "DEFAULT_CORPUS_DIR",
                               str(pathlib.Path(self.tmp.name) / "absent")):
            reply = self._handle("lookup anything", extras={})
        self.assertIn("no corpus yet", reply.text.lower())


class FallbackTest(KnowledgeBase):
    def test_like_fallback_answers_the_same_query(self):
        with mock.patch.object(k_mod, "_fts5_available", return_value=False):
            reply = self._handle("lookup bm25 relevance ranking")
            self.assertIn("SQLite full-text search", reply.text)
            stats = self._handle("knowledge stats")
        self.assertIn("like index", stats.text)

    def test_like_fallback_ranks_title_matches_first(self):
        with mock.patch.object(k_mod, "_fts5_available", return_value=False):
            hits = k_mod._search(self.corpus, "event loop")
        self.assertTrue(hits)
        self.assertEqual(hits[0]["title"], "Asyncio event loop")

    def test_fts_path_used_when_available(self):
        meta = k_mod._ensure_index(self.corpus)
        if meta["mode"] != "fts5":
            self.skipTest("runtime sqlite has no FTS5")
        reply = self._handle("knowledge stats")
        self.assertIn("fts5 index", reply.text)


class StartupTest(KnowledgeBase):
    def test_missing_block_registers_no_job(self):
        ctx, _ = make_ctx(extras={})
        asyncio.run(self.plugin.startup(ctx))
        self.assertEqual(ctx.scheduler.jobs, {})

    def test_disabled_registers_no_job(self):
        ctx, _ = make_ctx(extras={"knowledge": {"enabled": False}})
        asyncio.run(self.plugin.startup(ctx))
        self.assertEqual(ctx.scheduler.jobs, {})

    def test_enabled_registers_interval_job(self):
        ctx, _ = make_ctx(extras={"knowledge": {
            "enabled": True, "corpus_dir": str(self.corpus),
            "reindex_hours": 6}})
        asyncio.run(self.plugin.startup(ctx))
        self.assertIn("knowledge_reindex", ctx.scheduler.jobs)
        self.assertEqual(
            ctx.scheduler.jobs["knowledge_reindex"]["every_hours"], 6.0)

    def test_bad_reindex_hours_falls_back_to_default(self):
        ctx, _ = make_ctx(extras={"knowledge": {
            "enabled": True, "corpus_dir": str(self.corpus),
            "reindex_hours": "soon"}})
        asyncio.run(self.plugin.startup(ctx))
        self.assertEqual(
            ctx.scheduler.jobs["knowledge_reindex"]["every_hours"],
            k_mod.DEFAULT_REINDEX_HOURS)

    def test_refresh_job_builds_and_survives_missing_corpus(self):
        ctx, _ = make_ctx(extras={"knowledge": {
            "enabled": True, "corpus_dir": str(self.corpus)}})
        asyncio.run(self.plugin.startup(ctx))
        job = ctx.scheduler.jobs["knowledge_reindex"]["run"]
        asyncio.run(job())
        self.assertEqual(k_mod._index_meta().get("docs"), "3")
        gone_ctx, _ = make_ctx(extras={"knowledge": {
            "enabled": True,
            "corpus_dir": str(pathlib.Path(self.tmp.name) / "gone")}})
        asyncio.run(self.plugin.startup(gone_ctx))
        asyncio.run(gone_ctx.scheduler.jobs["knowledge_reindex"]["run"]())  # no raise


if __name__ == "__main__":
    unittest.main()
