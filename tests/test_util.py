"""ymir.util.write_json_atomic — the shared mandated state-write helper.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_util -v
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from ymir.util import write_json_atomic


class WriteJsonAtomicTest(unittest.TestCase):
    def test_roundtrip_and_no_temp_left(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "state.json"
            write_json_atomic(p, {"a": 1, "b": [2, 3]})
            self.assertEqual(json.loads(p.read_text()), {"a": 1, "b": [2, 3]})
            # the temp file must be gone (atomic replace + cleanup)
            self.assertEqual(list(Path(d).glob(".state.json.*")), [])

    def test_creates_parent_dirs(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "nested" / "deeper" / "state.json"
            write_json_atomic(p, {"ok": True})
            self.assertTrue(p.exists())

    def test_overwrite_replaces_prior_content(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "state.json"
            write_json_atomic(p, {"v": 1})
            write_json_atomic(p, {"v": 2})
            self.assertEqual(json.loads(p.read_text()), {"v": 2})

    def test_kwargs_passed_through(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "state.json"
            write_json_atomic(p, {"b": 1, "a": 2}, sort_keys=True)
            # sort_keys means 'a' appears before 'b' in the serialized text
            self.assertLess(p.read_text().index('"a"'), p.read_text().index('"b"'))


if __name__ == "__main__":
    unittest.main()
