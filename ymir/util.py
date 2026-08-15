"""Small shared helpers (stdlib-only; import nothing from ymir to stay cycle-free)."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any


def write_json_atomic(path: Path | str, obj: Any, **dumps_kw: Any) -> None:
    """Atomically write ``obj`` as JSON to ``path`` (temp file in the same dir +
    os.replace), so a crash or disk-full mid-write can never leave a torn file
    that resets debounce state or drops data. Parent dirs are created. This is
    the mandated state-write pattern for every proactive/scheduled plugin.

    Data-at-rest permissions: state files can hold personal data, so the file
    lands owner-only (0600). mkstemp already creates the temp file 0600 and
    os.replace preserves that, but we fchmod explicitly so the guarantee is
    stated in code, not inherited by accident. A newly created leaf parent dir
    is made 0700 (pre-existing dirs are left untouched).
    """
    path = Path(path)
    if not path.parent.exists():
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        os.fchmod(fd, 0o600)  # explicit owner-only, independent of umask
        with os.fdopen(fd, "w") as f:
            json.dump(obj, f, **dumps_kw)
        os.replace(tmp, str(path))
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


def harden_private_dir(path: Path | str) -> Path:
    """Create ``path`` (parents included) and force it owner-only (0700).

    For Ymir's private state directories (``data/``): unlike a bare mkdir this
    also tightens a PRE-EXISTING directory, so a fresh install is safe by
    default and an old install converges the first time state is touched.
    chmod is best-effort (never raises) — permissions may only get narrower.
    """
    p = Path(path)
    p.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        os.chmod(p, 0o700)
    except OSError:
        pass
    return p


def harden_private_file(path: Path | str) -> None:
    """Force an existing state/DB file owner-only (0600). Best-effort; missing
    files and permission errors are ignored (never raises)."""
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
