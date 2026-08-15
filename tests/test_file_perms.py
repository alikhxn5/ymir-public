"""Data-at-rest permission tests — a FRESH install must be safe by default.

memory.db holds the complete two-way message archive plus extracted personal
facts; JSON state files can hold personal data too. The code (not a manual
chmod on the live box) must create the state directory 0700 and every DB/state
file 0600.
"""

from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ymir.memory import Memory
from ymir.util import harden_private_dir, harden_private_file, write_json_atomic


def _mode(p: Path) -> int:
    return stat.S_IMODE(os.stat(p).st_mode)


class MemoryPermsTests(unittest.TestCase):
    def test_fresh_db_dir_0700_file_0600(self):
        with tempfile.TemporaryDirectory() as d:
            db = Path(d) / "data" / "memory.db"
            m = Memory(db)
            try:
                self.assertEqual(_mode(db.parent), 0o700)
                self.assertEqual(_mode(db), 0o600)
            finally:
                m._db.close()

    def test_preexisting_loose_db_is_tightened_on_open(self):
        with tempfile.TemporaryDirectory() as d:
            db = Path(d) / "memory.db"
            db.touch()
            os.chmod(db, 0o644)  # simulate an old world-readable install
            m = Memory(db)
            try:
                self.assertEqual(_mode(db), 0o600)
            finally:
                m._db.close()

    def test_wal_sidecar_inherits_owner_only(self):
        with tempfile.TemporaryDirectory() as d:
            db = Path(d) / "memory.db"
            m = Memory(db)
            try:
                m.add("chat", "user", "hello")  # force a write so -wal exists
                wal = Path(str(db) + "-wal")
                if wal.exists():  # sqlite may checkpoint immediately
                    self.assertEqual(_mode(wal), 0o600)
            finally:
                m._db.close()


class WriteJsonAtomicPermsTests(unittest.TestCase):
    def test_state_file_created_0600(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "state.json"
            write_json_atomic(p, {"k": 1})
            self.assertEqual(_mode(p), 0o600)
            self.assertEqual(json.loads(p.read_text()), {"k": 1})

    def test_overwrite_keeps_0600(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "state.json"
            write_json_atomic(p, {"k": 1})
            write_json_atomic(p, {"k": 2})
            self.assertEqual(_mode(p), 0o600)
            self.assertEqual(json.loads(p.read_text()), {"k": 2})

    def test_new_parent_dir_created_0700(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "fresh" / "state.json"
            write_json_atomic(p, [1, 2])
            self.assertEqual(_mode(p.parent), 0o700)


class HardenHelpersTests(unittest.TestCase):
    def test_harden_private_dir_tightens_existing(self):
        with tempfile.TemporaryDirectory() as d:
            target = Path(d) / "data"
            target.mkdir()
            os.chmod(target, 0o755)  # simulate an old loose install
            harden_private_dir(target)
            self.assertEqual(_mode(target), 0o700)

    def test_harden_private_dir_creates_0700(self):
        with tempfile.TemporaryDirectory() as d:
            target = Path(d) / "a" / "b"
            harden_private_dir(target)
            self.assertEqual(_mode(target), 0o700)

    def test_harden_private_file_best_effort(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "x.db"
            f.touch()
            os.chmod(f, 0o644)
            harden_private_file(f)
            self.assertEqual(_mode(f), 0o600)
        # Missing file must not raise.
        harden_private_file(Path(d) / "gone.db")


class PluginStateWriterPermsTests(unittest.TestCase):
    def test_soundcloud_state_writer_0600(self):
        from ymir.plugins import soundcloud_watch as sw

        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "soundcloud_seen.json"
            sw._write_json(p, ["https://soundcloud.com/a/b"])
            self.assertEqual(_mode(p), 0o600)

    def test_watchlist_save_0600(self):
        from ymir.plugins import watchlist

        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "watchlist.json"
            with mock.patch.object(watchlist, "WATCHLIST_PATH", p):
                watchlist._save([{"type": "movie", "query": "Dune"}])
            self.assertEqual(_mode(p), 0o600)


if __name__ == "__main__":
    unittest.main()
