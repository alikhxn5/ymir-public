"""Test-suite isolation. This module exists to run BEFORE anything else.

``unittest discover -s tests`` imports this package before it imports any test
module, so this is the one place that executes before ``ymir.config`` resolves
``DATA`` and ``WORK``. Point both at a throwaway directory.

Why this is load-bearing rather than tidy: the suite used to write the live
checkout. ``tests/test_tool_lock.py`` runs the real ``Brain._cc`` with only the
subprocess stubbed, so it wrote ``data/provider_health.json``;
``tests/test_localroute.py`` appended to ``data/route_shadow.jsonl``;
``tests/test_web_routes.py`` wrote into ``work/``; kernel tests appended rows to
the hash-chained ``data/audit.sqlite3``. ``scripts/selfupdate.sh`` runs this
suite inside the production tree during every self-update, which is the worst
possible moment to mutate live state.

``YMIR_AUDIT_DB`` and ``YMIR_KERNEL_CHECKPOINTS`` default to paths under
``DATA``, so they follow this redirect without needing their own override here.
"""

from __future__ import annotations

import atexit
import os
import shutil
import sys
import tempfile

if "ymir.config" in sys.modules:  # pragma: no cover - import-order guard
    raise RuntimeError(
        "ymir.config was imported before tests/__init__.py, so DATA/WORK still "
        "point at the live checkout. Run the suite from the repo root with "
        "`python -m unittest discover -s tests`."
    )

#: Throwaway state root for this process. ``scripts/test.sh`` normally sets
#: YMIR_DATA_DIR before the interpreter starts and owns the cleanup; only mint
#: one here when the suite was started some other way (and only then register
#: an atexit removal, so we never delete a directory we did not create).
SANDBOX = os.environ.get("YMIR_DATA_DIR", "").strip()
if not SANDBOX:
    SANDBOX = tempfile.mkdtemp(prefix="ymir-tests-")
    os.environ["YMIR_DATA_DIR"] = SANDBOX
    atexit.register(shutil.rmtree, SANDBOX, ignore_errors=True)

os.makedirs(os.path.join(SANDBOX, "data"), exist_ok=True)
os.makedirs(os.path.join(SANDBOX, "work"), exist_ok=True)
