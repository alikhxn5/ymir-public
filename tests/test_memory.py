"""Memory.upsert_fact precedence: an extracted upsert must never clobber a
stronger (explicit or pinned) fact, but explicit/extracted-unpinned facts
update normally. Plus the learnings schema migration, which has to be safe to
run against the live WAL database: additive, idempotent, non-destructive.

Uses temp DBs built to the OLD schema — never the live memory.db.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_memory -v
"""

from __future__ import annotations

import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from ymir.memory import Memory


class UpsertFactPrecedenceTest(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.mem = Memory(Path(self._dir.name) / "memory.db")

    def tearDown(self):
        self.mem.close()
        self._dir.cleanup()

    def _value(self, chat="c", subject="user", predicate="city"):
        for f in self.mem.facts(chat):
            if f["subject"] == subject and f["predicate"] == predicate:
                return f["value"]
        return None

    def test_explicit_fact_is_written(self):
        self.assertTrue(self.mem.upsert_fact("c", "user", "city", "Belmont", source="explicit"))
        self.assertEqual(self._value(), "Belmont")

    def test_extracted_cannot_clobber_explicit(self):
        self.mem.upsert_fact("c", "user", "city", "Belmont", source="explicit")
        # an extracted upsert on the same key is refused
        self.assertFalse(self.mem.upsert_fact("c", "user", "city", "Reno", source="extracted"))
        self.assertEqual(self._value(), "Belmont")

    def test_extracted_cannot_clobber_pinned(self):
        self.mem.upsert_fact("c", "user", "city", "Belmont", source="extracted", pinned=True)
        self.assertFalse(self.mem.upsert_fact("c", "user", "city", "Reno", source="extracted"))
        self.assertEqual(self._value(), "Belmont")

    def test_explicit_overwrites_extracted(self):
        self.mem.upsert_fact("c", "user", "city", "Belmont", source="extracted")
        self.assertTrue(self.mem.upsert_fact("c", "user", "city", "Reno", source="explicit"))
        self.assertEqual(self._value(), "Reno")

    def test_extracted_updates_extracted_unpinned(self):
        self.mem.upsert_fact("c", "user", "city", "Belmont", source="extracted")
        self.assertTrue(self.mem.upsert_fact("c", "user", "city", "Reno", source="extracted"))
        self.assertEqual(self._value(), "Reno")

    def test_blank_fields_rejected(self):
        self.assertFalse(self.mem.upsert_fact("c", "", "city", "x"))
        self.assertFalse(self.mem.upsert_fact("c", "user", "", "x"))
        self.assertFalse(self.mem.upsert_fact("c", "user", "city", ""))


# --------------------------------------------------------------- migration

# The learnings table exactly as it shipped before relevance-gated recall.
_OLD_SCHEMA = """
CREATE TABLE IF NOT EXISTS learnings (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    domain     TEXT NOT NULL DEFAULT 'general',
    lesson     TEXT NOT NULL,
    source     TEXT NOT NULL DEFAULT 'user',
    weight     REAL NOT NULL DEFAULT 1.0,
    created_ts REAL NOT NULL,
    updated_ts REAL NOT NULL,
    UNIQUE (domain, lesson)
);
CREATE INDEX IF NOT EXISTS idx_learnings_updated ON learnings (updated_ts);
"""

_LEGACY_LESSONS = [
    ("general", "keep market briefs to 5 lines", "user", 2.5),
    ("general", "default beats to 140 BPM", "user", 1.0),
    ("studio", "no elevator music — program real trap patterns", "user", 3.0),
]


class LearningsMigrationTest(unittest.TestCase):
    """His real lessons live in data/memory.db. The migration must add columns
    and backfill tags without rewriting or dropping a single row."""

    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.path = Path(self._dir.name) / "memory.db"
        db = sqlite3.connect(self.path)
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript(_OLD_SCHEMA)
        now = time.time()
        for i, (domain, lesson, source, weight) in enumerate(_LEGACY_LESSONS):
            db.execute(
                "INSERT INTO learnings (domain, lesson, source, weight,"
                " created_ts, updated_ts) VALUES (?, ?, ?, ?, ?, ?)",
                (domain, lesson, source, weight, now - 1000 * (i + 1), now - 100 * (i + 1)),
            )
        db.commit()
        self.before = db.execute(
            "SELECT id, domain, lesson, source, weight, created_ts, updated_ts"
            " FROM learnings ORDER BY id").fetchall()
        db.close()

    def tearDown(self):
        self._dir.cleanup()

    def _columns(self) -> set:
        db = sqlite3.connect(self.path)
        cols = {r[1] for r in db.execute("PRAGMA table_info(learnings)")}
        db.close()
        return cols

    def test_old_db_gains_the_new_columns(self):
        self.assertNotIn("tags", self._columns())
        m = Memory(self.path)
        m.close()
        self.assertLessEqual({"tags", "plugin", "pinned"}, self._columns())

    def test_no_row_is_lost_or_rewritten(self):
        m = Memory(self.path)
        after = m._db.execute(
            "SELECT id, domain, lesson, source, weight, created_ts, updated_ts"
            " FROM learnings ORDER BY id").fetchall()
        m.close()
        self.assertEqual(self.before, after)   # byte-identical legacy columns

    def test_tags_are_backfilled_so_old_lessons_are_recallable(self):
        m = Memory(self.path)
        rows = {r["lesson"]: r for r in m.learnings(limit=50)}
        self.assertTrue(all(r["tags"] for r in rows.values()))
        block = m.render_learnings(query="give me a market brief")
        self.assertIn("keep market briefs to 5 lines", block)
        applied = block.split("apply these):\n", 1)[1].split("\n\n", 1)[0]
        self.assertIn("keep market briefs to 5 lines", applied)
        m.close()

    def test_migration_is_idempotent(self):
        for _ in range(3):
            m = Memory(self.path)
            m.close()
        m = Memory(self.path)
        rows = m._db.execute("SELECT COUNT(*) FROM learnings").fetchone()[0]
        after = m._db.execute(
            "SELECT id, domain, lesson, source, weight, created_ts, updated_ts"
            " FROM learnings ORDER BY id").fetchall()
        m.close()
        self.assertEqual(rows, len(_LEGACY_LESSONS))
        self.assertEqual(self.before, after)

    def test_migration_preserves_values_set_after_it(self):
        m = Memory(self.path)
        m.pin_learning("140 BPM")
        m.close()
        m = Memory(self.path)          # second boot must not undo the pin/tags
        row = [r for r in m.learnings() if "140 BPM" in r["lesson"]][0]
        m.close()
        self.assertTrue(row["pinned"])

    def test_fresh_db_has_the_new_columns_too(self):
        d = tempfile.TemporaryDirectory()
        try:
            m = Memory(Path(d.name) / "fresh.db")
            m.add_learning("x lesson about pasta", plugin="kitchen", pinned=True)
            row = m.learnings()[0]
            m.close()
            self.assertEqual(row["plugin"], "kitchen")
            self.assertTrue(row["pinned"])
        finally:
            d.cleanup()

    def test_other_tables_are_untouched(self):
        m = Memory(self.path)
        m.add("c", "user", "hello")
        m.upsert_fact("c", "user", "city", "Belmont")
        m.close()
        m = Memory(self.path)
        self.assertEqual(len(m.history("c")), 1)
        self.assertEqual(len(m.facts("c")), 1)
        m.close()


if __name__ == "__main__":
    unittest.main()
