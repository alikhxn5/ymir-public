"""The suite must never run against the live state tree.

This is the enforcement half of the isolation added alongside scripts/test.sh.
Before it existed, a plain `python -m unittest discover -s tests` wrote the
production checkout and said nothing about it: data/provider_health.json (via
the real Brain._cc in test_tool_lock), data/route_shadow.jsonl (test_localroute),
data/dealership/cache.json, work/ (test_web_routes), plus rows appended to the
hash-chained data/audit.sqlite3 from every kernel test that spawns an
AgentProcess. scripts/selfupdate.sh runs the suite inside the production tree
during self-update, so the blast radius was live state at the exact moment the
service was being replaced.

Import-order tricks cannot fix this: `discover -s tests` (no -t) puts tests/ on
sys.path and imports the modules as top-level names, so tests/__init__.py never
executes. The state root therefore has to come from the environment, and this
test is what makes forgetting it loud.
"""

from __future__ import annotations

import os
import unittest

from ymir.config import DATA, ROOT, WORK


class DataRootIsolationTest(unittest.TestCase):
    def test_state_root_is_not_the_live_checkout(self):
        for name, path in (("DATA", DATA), ("WORK", WORK)):
            with self.subTest(path=name):
                self.assertFalse(
                    str(path).startswith(str(ROOT) + os.sep),
                    f"{name} resolves to {path}, inside the live checkout at {ROOT}. "
                    "Run the suite with `bash scripts/test.sh` (or export "
                    "YMIR_DATA_DIR to a throwaway directory) so it cannot write "
                    "production state.",
                )

    def test_override_is_actually_set(self):
        self.assertTrue(
            os.environ.get("YMIR_DATA_DIR", "").strip(),
            "YMIR_DATA_DIR is unset. Run `bash scripts/test.sh`.",
        )

    def test_root_still_points_at_the_checkout(self):
        # The override must move state only. ROOT locates config.json and
        # anchors source confinement (capabilities.read_confinement), so
        # redirecting it would quietly change what the security tests assert.
        self.assertTrue(
            (ROOT / "ymir" / "config.py").is_file(),
            f"ROOT ({ROOT}) no longer points at the source checkout.",
        )


if __name__ == "__main__":
    unittest.main()
