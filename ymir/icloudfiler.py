"""icloudfiler — auto-file everything Ymir produces into organized iCloud Drive.

Ymir builds sites, writes briefs, summarizes papers, tracks spend. This layer
copies each artifact into a tidy tree under iCloud Drive so the user sees it in
Files on every device, without any plugin having to know where iCloud lives.

Layout (folders are created on demand):

    ~/Library/Mobile Documents/com~apple~CloudDocs/Ymir/
        Sites/      built websites (per-slug dirs)
        Finance/    spend snapshots
        Research/   paper summaries
        Briefs/     morning briefs (YYYY-MM-DD.txt)
        Music/      (reserved)

Design contract:
  - Resilient by default: if iCloud Drive isn't present (not signed in, or a
    Linux box), every call no-ops with a warning and NEVER raises. Plugins can
    call it blindly inside a best-effort try/except and trust it won't break
    their normal reply.
  - Every function here is plain blocking IO — call it from a plugin via
    ``ctx.tasks.run_sync`` so the event loop stays free.
  - Enable/disable is the caller's job: check
    ``cfg.extras.get("icloud_filer", {}).get("enabled", True)`` before filing.
    ``enabled()`` is provided as a convenience for that check.
"""

from __future__ import annotations

import shutil
from pathlib import Path

from . import log

_log = log.get("icloudfiler")

# iCloud Drive's on-disk mount and the Ymir subtree within it.
ICLOUD_BASE = Path.home() / "Library" / "Mobile Documents" / "com~apple~CloudDocs"
YMIR_DIRNAME = "Ymir"


# --------------------------------------------------------------------------- #
# categories
# --------------------------------------------------------------------------- #

class Category:
    """Canonical subfolder names under <iCloud>/Ymir/."""

    SITES = "Sites"
    FINANCE = "Finance"
    RESEARCH = "Research"
    BRIEFS = "Briefs"
    MUSIC = "Music"


ALL_CATEGORIES = (
    Category.SITES,
    Category.FINANCE,
    Category.RESEARCH,
    Category.BRIEFS,
    Category.MUSIC,
)


# --------------------------------------------------------------------------- #
# config helper
# --------------------------------------------------------------------------- #

def enabled(extras: dict | None) -> bool:
    """Whether auto-filing is on. Defaults to True when unconfigured."""
    block = (extras or {}).get("icloud_filer", {})
    if not isinstance(block, dict):
        return True
    return bool(block.get("enabled", True))


# --------------------------------------------------------------------------- #
# base resolution
# --------------------------------------------------------------------------- #

def _base(create: bool = True) -> Path | None:
    """Resolve <iCloud>/Ymir, creating it if asked. None if iCloud is absent.

    We require ICLOUD_BASE itself to already exist (it's created by macOS when
    the user signs into iCloud Drive); we only ever create the Ymir subtree.
    """
    if not ICLOUD_BASE.is_dir():
        _log.warning("iCloud Drive not found at %s — skipping file-out", ICLOUD_BASE)
        return None
    root = ICLOUD_BASE / YMIR_DIRNAME
    if create:
        try:
            root.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            _log.warning("could not create %s: %s", root, e)
            return None
    return root


def _category_dir(category: str) -> Path | None:
    """<iCloud>/Ymir/<Category>, created on demand. None if iCloud is absent."""
    root = _base()
    if root is None:
        return None
    dest = root / category
    try:
        dest.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        _log.warning("could not create category dir %s: %s", dest, e)
        return None
    return dest


def _unique(dest: Path) -> Path:
    """Avoid clobbering: if dest exists, append -1, -2, … before the suffix."""
    if not dest.exists():
        return dest
    stem, suffix = dest.stem, dest.suffix
    parent = dest.parent
    for i in range(1, 1000):
        cand = parent / f"{stem}-{i}{suffix}"
        if not cand.exists():
            return cand
    return dest  # pathological; let the copy overwrite rather than loop forever


# --------------------------------------------------------------------------- #
# core
# --------------------------------------------------------------------------- #

def file_out(category: str, src_path_or_text: str | Path, name: str | None = None
             ) -> Path | None:
    """File one artifact into <iCloud>/Ymir/<category>/.

    - If ``src_path_or_text`` is an existing path (file or directory), it is
      copied in. ``name`` overrides the destination basename.
    - Otherwise ``src_path_or_text`` is treated as text and written to a file;
      ``name`` is then required (the filename to write).

    Returns the destination Path, or None if filing was skipped (iCloud
    missing, bad input) — this function NEVER raises.
    """
    try:
        dest_dir = _category_dir(category)
        if dest_dir is None:
            return None

        # Path branch: copy a real file or directory in.
        src = Path(src_path_or_text) if not isinstance(src_path_or_text, Path) \
            else src_path_or_text
        is_existing_path = False
        try:
            is_existing_path = src.exists()
        except OSError:
            is_existing_path = False

        if is_existing_path:
            basename = name or src.name
            dest = _unique(dest_dir / basename)
            if src.is_dir():
                shutil.copytree(src, dest)
            else:
                shutil.copy2(src, dest)
            _log.info("filed %s -> %s", src, dest)
            return dest

        # Text branch: write the string out. name is required.
        if not name:
            _log.warning("file_out(%s): text given without a name — skipped",
                         category)
            return None
        dest = dest_dir / name  # text writes are idempotent overwrites by design
        dest.write_text(str(src_path_or_text), encoding="utf-8")
        _log.info("wrote %d chars -> %s", len(str(src_path_or_text)), dest)
        return dest
    except OSError as e:
        _log.warning("file_out(%s) failed: %s", category, e)
        return None
    except Exception as e:  # noqa: BLE001 — filing must never break a caller
        _log.warning("file_out(%s) unexpected error: %s", category, e)
        return None


# --------------------------------------------------------------------------- #
# convenience wrappers
# --------------------------------------------------------------------------- #

def file_site(site_dir: str | Path) -> Path | None:
    """Copy a built site directory into Sites/."""
    return file_out(Category.SITES, site_dir)


def file_brief(text: str, date: str) -> Path | None:
    """Write a morning brief to Briefs/<date>.txt."""
    return file_out(Category.BRIEFS, text, name=f"{date}.txt")


def file_research(text_or_path: str | Path, title: str) -> Path | None:
    """File a paper summary into Research/.

    A path is copied in under a title-based name; text is written to
    ``<title>.txt``.
    """
    safe = _safe_name(title) or "paper"
    try:
        is_path = Path(text_or_path).exists() if not isinstance(text_or_path, str) \
            else Path(text_or_path).exists()
    except OSError:
        is_path = False
    if is_path:
        src = Path(text_or_path)
        return file_out(Category.RESEARCH, src, name=f"{safe}{src.suffix}")
    return file_out(Category.RESEARCH, text_or_path, name=f"{safe}.txt")


def file_expense_snapshot(text: str, month: str) -> Path | None:
    """Write a monthly spend snapshot to Finance/<month>.txt (e.g. 2026-07)."""
    return file_out(Category.FINANCE, text, name=f"{_safe_name(month) or 'snapshot'}.txt")


# --------------------------------------------------------------------------- #
# misc
# --------------------------------------------------------------------------- #

def _safe_name(s: str) -> str:
    """A filesystem-safe basename fragment (no path separators / control chars)."""
    import re
    s = (s or "").strip()
    s = re.sub(r"[^\w.\- ]+", "", s).strip()
    s = re.sub(r"\s+", "-", s)
    return s[:80]
