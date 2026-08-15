"""The Max-plan hard-lock: whatever config.json says, config.load() must force
models.backend to "claude-code" (never the paid API). Guards the invariant in
config.load() so it can't silently regress.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_config_lock -v
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from ymir import config as config_mod


class BackendHardLockTest(unittest.TestCase):
    def _load_with(self, raw: dict):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "config.json"
            p.write_text(json.dumps(raw))
            return config_mod.load(p)

    def test_backend_forced_even_when_config_asks_for_api(self):
        cfg = self._load_with({"models": {"backend": "anthropic"}})
        self.assertEqual(cfg.models.backend, "claude-code")

    def test_backend_forced_on_empty_config(self):
        cfg = self._load_with({})
        self.assertEqual(cfg.models.backend, "claude-code")

    def test_backend_forced_for_arbitrary_value(self):
        cfg = self._load_with({"models": {"backend": "openai-gpt"}})
        self.assertEqual(cfg.models.backend, "claude-code")


if __name__ == "__main__":
    unittest.main()
