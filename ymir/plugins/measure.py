"""measure — code-quality profile (SATD, complexity, smells) of a repo.

Intent "measure". The target is a local repository PATH or a git URL (from
params path/target/url/repo, falling back to the message text). A URL is
shallow-cloned into a temp dir — ``git clone --depth 1`` is the ONLY external
command this module ever runs; a local path is read in place.

Computed over source files (language-agnostic via `lizard`):
  1. SATD  — comment markers TODO/FIXME/HACK/XXX/BUG/SMELL: count + density/KLOC.
  2. Complexity + size via lizard — average + max cyclomatic complexity (CCN),
     function length, NLOC, counts of functions past thresholds.
  3. Simple smells — large files (> 400 LOC), long functions, high TODO density.

A markdown + JSON report is written under the Ymir work sandbox. The whole
scan (clone + walk + lizard) is blocking and runs via ctx.tasks.run_sync.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from .. import log
from ..config import WORK
from ..events import Message, Reply
from .base import Context, Plugin

_log = log.get("measure")

# --------------------------------------------------------------------------- #
# Configuration / limits
# --------------------------------------------------------------------------- #

MAX_FILES = 4000          # hard cap on number of source files scanned
MAX_TIME_SECONDS = 90     # wall-clock budget for the whole scan
MAX_FILE_BYTES = 2_000_000  # skip individual files larger than ~2 MB
CLONE_TIMEOUT = 120       # seconds allowed for a shallow git clone

# Thresholds for "smells".
LARGE_FILE_LOC = 400
LONG_FUNC_LEN = 60
HIGH_CCN = 10

# Source extensions lizard understands (plus a few common text/code ones).
SOURCE_EXTS = {
    ".py", ".pyx", ".pyi",
    ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx",
    ".java", ".kt", ".kts", ".scala",
    ".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".hh", ".hxx",
    ".cs", ".go", ".rs", ".rb", ".php", ".swift", ".m", ".mm",
    ".lua", ".pl", ".pm", ".r", ".dart", ".groovy", ".gd",
}

# Directories we never descend into.
SKIP_DIRS = {
    ".git", ".hg", ".svn", "node_modules", ".venv", "venv", "env",
    "__pycache__", "dist", "build", "out", "target", ".tox", ".mypy_cache",
    ".pytest_cache", ".idea", ".vscode", "vendor", "third_party",
    "site-packages", ".next", ".nuxt", "coverage", ".gradle", "bower_components",
}

# SATD markers: whole-word, case-insensitive.
SATD_MARKERS = ("TODO", "FIXME", "HACK", "XXX", "BUG", "SMELL")
_SATD_RE = re.compile(r"\b(" + "|".join(SATD_MARKERS) + r")\b", re.IGNORECASE)

# Heuristic for "is this line a comment" — biases SATD toward real comments.
_COMMENT_HINT_RE = re.compile(r"(#|//|/\*|\*|<!--|--|;)")

# Strip a leading "measure"/"analyze ... of" verb so the bare path/URL is left.
_LEAD_VERB_RE = re.compile(
    r"^\s*(?:please\s+)?(?:measure|analyze|analyse|scan|check)\b\s*"
    r"(?:the\s+)?(?:code(?:\s+quality)?|complexity|smells?|repo(?:sitory)?)?\s*"
    r"(?:\bof\b\s*)?",
    re.IGNORECASE,
)


def _is_url(target: str) -> bool:
    """Does this LOOK like a remote repo reference (vs a local path)?

    Deliberately broad — git@/ssh:// etc. must be recognized as URLs so they
    are refused by _is_cloneable_url below rather than misread as local paths.
    """
    t = target.strip().lower()
    return (
        t.startswith("http://")
        or t.startswith("https://")
        or t.startswith("git@")
        or t.startswith("ssh://")
        or t.startswith("git://")
        or t.endswith(".git")
    )


def _is_cloneable_url(target: str) -> bool:
    """Only https:// public clone URLs may be fetched. git@/ssh:///git://
    (and plain http://) are refused: an attacker-supplied ssh-style URL in
    message text would let git authenticate to an arbitrary host with the
    user's SSH keys (GIT_ASKPASS blocks password prompts, not key auth)."""
    return target.strip().lower().startswith("https://")


def _safe_name(target: str) -> str:
    """Build a filesystem-safe slug for the report filename."""
    base = target.rstrip("/")
    base = base.split("/")[-1] or base.split("/")[-2] if "/" in base else base
    if base.endswith(".git"):
        base = base[:-4]
    base = base.strip() or "repo"
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", base).strip("-._")
    return slug or "repo"


def _clone(url: str, dest: str) -> None:
    """Shallow-clone ``url`` into ``dest``. The ONLY subprocess this module runs.

    Raises RuntimeError on failure. URL passed as an explicit argument (no
    shell), credential prompting disabled, time bounded.
    """
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env.setdefault("GIT_ASKPASS", "/usr/bin/false")
    # Belt-and-braces with the https-only check in analyze(): even if a
    # gitconfig insteadOf rewrite maps https:// onto an ssh remote, the ssh
    # transport itself is disabled, so the user's SSH keys can never be used
    # to authenticate this clone to anyone. (GIT_SSH_COMMAND overrides
    # core.sshCommand.)
    env["GIT_SSH_COMMAND"] = "/usr/bin/false"
    try:
        proc = subprocess.run(
            ["git", "clone", "--depth", "1", "--quiet", "--", url, dest],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=CLONE_TIMEOUT,
            env=env,
            check=False,
        )
    except FileNotFoundError as exc:  # git not installed
        raise RuntimeError("git is not available to clone the URL") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("git clone timed out") from exc
    if proc.returncode != 0:
        msg = (proc.stderr or b"").decode("utf-8", "replace").strip()
        raise RuntimeError("git clone failed: " + (msg or "unknown error"))


def _iter_source_files(root: Path, deadline: float) -> List[Path]:
    """Walk ``root`` collecting source files, honoring skip dirs and caps."""
    files: List[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        if time.monotonic() > deadline:
            break
        # prune skip dirs in place (and any dotted dir)
        dirnames[:] = [
            d for d in dirnames
            if d not in SKIP_DIRS and not (d.startswith(".") and d not in (".",))
        ]
        for fn in filenames:
            ext = os.path.splitext(fn)[1].lower()
            if ext not in SOURCE_EXTS:
                continue
            p = Path(dirpath) / fn
            try:
                if p.is_symlink() or not p.is_file():
                    continue
                if p.stat().st_size > MAX_FILE_BYTES:
                    continue
            except OSError:
                continue
            files.append(p)
            if len(files) >= MAX_FILES:
                return files
    return files


def _empty_result(target: str, error: str) -> Dict[str, Any]:
    return {
        "target": target,
        "ok": False,
        "error": error,
        "files_scanned": 0,
        "total_nloc": 0,
        "total_functions": 0,
        "satd": {"count": 0, "per_kloc": 0.0, "markers": {}},
        "complexity": {"avg_ccn": 0.0, "max_ccn": 0, "avg_func_len": 0.0,
                       "functions_over_ccn": 0, "functions_over_len": 0},
        "smells": {"large_files": [], "long_functions": [],
                   "high_complexity_functions": []},
        "report_path": None,
    }


def analyze(target: str) -> Dict[str, Any]:
    """Analyze ``target`` (a local repo PATH or a git URL). Blocking — call
    via ctx.tasks.run_sync.

    Returns a structured dict; also writes a markdown + JSON report into the
    work sandbox. On a missing dependency (lizard) or an invalid target the
    returned dict has ``ok=False`` and an ``error`` string.
    """
    target = (target or "").strip()
    if not target:
        return _empty_result(target, "No target provided.")

    try:
        import lizard  # noqa: F401  (imported for analysis below)
    except Exception:
        res = _empty_result(target, "The 'lizard' library is not installed.")
        res["lizard_missing"] = True
        return res

    start = time.monotonic()
    deadline = start + MAX_TIME_SECONDS

    tmp_dir: Optional[str] = None
    try:
        if _is_url(target):
            if not _is_cloneable_url(target):
                return _empty_result(
                    target,
                    "Only https:// clone URLs are supported (ssh/git/http URLs"
                    " are refused so my SSH keys and credentials can't be used"
                    " against an arbitrary host). Use the repo's https URL.",
                )
            tmp_dir = tempfile.mkdtemp(prefix="ymir-measure-")
            root = Path(tmp_dir) / "repo"
            try:
                _clone(target, str(root))
            except RuntimeError as exc:
                return _empty_result(target, str(exc))
        else:
            root = Path(target).expanduser()
            if not root.exists():
                return _empty_result(target, f"Path not found: {target}")
            if not root.is_dir() and not root.is_file():
                return _empty_result(target, f"Not a file or directory: {target}")

        result = _scan(target, root, deadline)
    finally:
        if tmp_dir is not None:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    result["elapsed_seconds"] = round(time.monotonic() - start, 2)
    result["report_path"] = _write_report(target, result)
    return result


def _scan(target: str, root: Path, deadline: float) -> Dict[str, Any]:
    """Do the actual measurement under ``root``."""
    import lizard

    files = [root] if root.is_file() else _iter_source_files(root, deadline)
    truncated = len(files) >= MAX_FILES

    total_nloc = 0
    total_functions = 0
    ccn_sum = 0
    ccn_max = 0
    func_len_sum = 0
    funcs_over_ccn = 0
    funcs_over_len = 0
    satd_total = 0
    marker_counts: Dict[str, int] = {m: 0 for m in SATD_MARKERS}

    large_files: List[Dict[str, Any]] = []
    long_functions: List[Dict[str, Any]] = []
    high_ccn_functions: List[Dict[str, Any]] = []

    scanned = 0
    hit_time_cap = False

    for p in files:
        if time.monotonic() > deadline:
            hit_time_cap = True
            break

        # --- SATD (per-marker) ---
        satd_total += _count_per_marker(p, marker_counts)

        # --- lizard complexity/size ---
        try:
            info = lizard.analyze_file(str(p))
        except Exception:
            continue
        scanned += 1

        file_nloc = info.nloc or 0
        total_nloc += file_nloc
        rel = _rel(p, root)

        if file_nloc > LARGE_FILE_LOC:
            large_files.append({"file": rel, "nloc": file_nloc})

        for fn in info.function_list:
            total_functions += 1
            ccn = int(fn.cyclomatic_complexity or 0)
            length = int(fn.length or 0)
            ccn_sum += ccn
            func_len_sum += length
            if ccn > ccn_max:
                ccn_max = ccn
            if ccn > HIGH_CCN:
                funcs_over_ccn += 1
                high_ccn_functions.append(
                    {"file": rel, "function": fn.name,
                     "ccn": ccn, "line": fn.start_line}
                )
            if length > LONG_FUNC_LEN:
                funcs_over_len += 1
                long_functions.append(
                    {"file": rel, "function": fn.name,
                     "length": length, "line": fn.start_line}
                )

    avg_ccn = round(ccn_sum / total_functions, 2) if total_functions else 0.0
    avg_len = round(func_len_sum / total_functions, 2) if total_functions else 0.0
    per_kloc = round(satd_total / (total_nloc / 1000.0), 2) if total_nloc else 0.0

    # Top offenders, sorted worst-first and capped.
    large_files.sort(key=lambda d: d["nloc"], reverse=True)
    long_functions.sort(key=lambda d: d["length"], reverse=True)
    high_ccn_functions.sort(key=lambda d: d["ccn"], reverse=True)

    return {
        "target": target,
        "ok": True,
        "error": None,
        "files_scanned": scanned,
        "files_found": len(files),
        "truncated": truncated or hit_time_cap,
        "total_nloc": total_nloc,
        "total_functions": total_functions,
        "satd": {
            "count": satd_total,
            "per_kloc": per_kloc,
            "markers": {k: v for k, v in marker_counts.items() if v},
        },
        "complexity": {
            "avg_ccn": avg_ccn,
            "max_ccn": ccn_max,
            "avg_func_len": avg_len,
            "functions_over_ccn": funcs_over_ccn,
            "functions_over_len": funcs_over_len,
        },
        "smells": {
            "large_files": large_files[:15],
            "long_functions": long_functions[:15],
            "high_complexity_functions": high_ccn_functions[:15],
        },
    }


def _count_per_marker(path: Path, marker_counts: Dict[str, int]) -> int:
    """Count SATD markers in ``path``, updating ``marker_counts`` in place."""
    total = 0
    try:
        with path.open("r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                if not _SATD_RE.search(line):
                    continue
                stripped = line.strip()
                if not (_COMMENT_HINT_RE.search(stripped) or _SATD_RE.match(stripped)):
                    continue
                for m in _SATD_RE.finditer(line):
                    key = m.group(1).upper()
                    marker_counts[key] = marker_counts.get(key, 0) + 1
                    total += 1
    except OSError:
        return 0
    return total


def _rel(p: Path, root: Path) -> str:
    # When the scan target is a single file, ``root`` *is* that file.
    if p == root:
        return p.name
    try:
        return str(p.relative_to(root))
    except ValueError:
        return str(p)


# --------------------------------------------------------------------------- #
# Report rendering
# --------------------------------------------------------------------------- #

def _write_report(target: str, result: Dict[str, Any]) -> Optional[str]:
    """Write a markdown report (and a sibling .json) into WORK. Best-effort."""
    try:
        WORK.mkdir(parents=True, exist_ok=True)
        name = _safe_name(target)
        md_path = WORK / f"measure-{name}.md"
        json_path = WORK / f"measure-{name}.json"
        md_path.write_text(_render_markdown(target, result), encoding="utf-8")
        json_path.write_text(
            json.dumps(result, indent=2, sort_keys=True), encoding="utf-8"
        )
        return str(md_path)
    except OSError:
        return None


def _render_markdown(target: str, r: Dict[str, Any]) -> str:
    lines: List[str] = []
    lines.append(f"# Code measurement: {target}")
    lines.append("")
    if not r.get("ok"):
        lines.append(f"**Analysis failed:** {r.get('error')}")
        lines.append("")
        return "\n".join(lines)

    c = r["complexity"]
    s = r["satd"]
    lines.append(f"- Files scanned: **{r['files_scanned']}** "
                 f"(found {r.get('files_found', r['files_scanned'])})")
    lines.append(f"- Total NLOC: **{r['total_nloc']:,}**")
    lines.append(f"- Functions: **{r['total_functions']}**")
    if r.get("truncated"):
        lines.append("- _Note: scan was truncated by the file/time cap._")
    lines.append("")
    lines.append("## Complexity")
    lines.append(f"- Average CCN: **{c['avg_ccn']}**, max CCN: **{c['max_ccn']}**")
    lines.append(f"- Average function length: **{c['avg_func_len']}** lines")
    lines.append(f"- Functions over CCN {HIGH_CCN}: **{c['functions_over_ccn']}**")
    lines.append(f"- Functions over {LONG_FUNC_LEN} lines: **{c['functions_over_len']}**")
    lines.append("")
    lines.append("## SATD (self-admitted technical debt)")
    lines.append(f"- Total markers: **{s['count']}** "
                 f"(**{s['per_kloc']}** per KLOC)")
    if s["markers"]:
        breakdown = ", ".join(f"{k}={v}" for k, v in sorted(s["markers"].items()))
        lines.append(f"- Breakdown: {breakdown}")
    lines.append("")
    lines.append("## Smells")

    def _section(title: str, items: List[Dict[str, Any]], fmt) -> None:
        lines.append(f"### {title} ({len(items)} shown)")
        if not items:
            lines.append("- none")
        else:
            for it in items:
                lines.append("- " + fmt(it))
        lines.append("")

    _section(
        f"Large files (> {LARGE_FILE_LOC} LOC)", r["smells"]["large_files"],
        lambda it: f"`{it['file']}` — {it['nloc']} NLOC",
    )
    _section(
        f"Long functions (> {LONG_FUNC_LEN} lines)", r["smells"]["long_functions"],
        lambda it: f"`{it['function']}` in `{it['file']}`:{it['line']} — {it['length']} lines",
    )
    _section(
        f"High-complexity functions (CCN > {HIGH_CCN})",
        r["smells"]["high_complexity_functions"],
        lambda it: f"`{it['function']}` in `{it['file']}`:{it['line']} — CCN {it['ccn']}",
    )

    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# plugin
# --------------------------------------------------------------------------- #

class MeasurePlugin(Plugin):
    name = "measure"
    intents = ("measure",)
    description = (
        "Code-quality analysis of a repo (local path or git URL):"
        " complexity, SATD/tech-debt markers, smells."
    )
    timeout = 600.0

    async def handle(self, msg: Message, params: dict, ctx: Context) -> Reply:
        target = self._extract_target(msg, params)
        if not target:
            return Reply(
                text="What should I measure? Send a local repo path or a git URL."
            )

        _log.info("measuring %s", log.kv(target=target))
        result = await ctx.tasks.run_sync(analyze, target)

        if not result.get("ok"):
            if result.get("lizard_missing"):
                return Reply(
                    text="I can't run code measurement yet — the 'lizard' "
                         "library isn't installed in my venv."
                )
            return Reply(text=f"Couldn't analyze that: {result.get('error')}")

        return Reply(text=self._format(result))

    # ----------------------------------------------------------------- #

    @staticmethod
    def _extract_target(msg: Message, params: dict) -> str:
        for key in ("path", "target", "url", "repo"):
            val = (params or {}).get(key)
            if val and str(val).strip():
                return str(val).strip()
        # Fall back to the raw text, stripping a leading verb if present.
        text = (msg.text or "").strip()
        return _LEAD_VERB_RE.sub("", text).strip()

    @staticmethod
    def _format(r: dict) -> str:
        c = r.get("complexity", {})
        s = r.get("satd", {})
        lines = [f"Code profile: {r.get('target')}"]
        lines.append(
            f"Files: {r.get('files_scanned', 0)} | "
            f"NLOC: {r.get('total_nloc', 0):,} | "
            f"Functions: {r.get('total_functions', 0)}"
        )
        lines.append(
            f"CCN: avg {c.get('avg_ccn', 0)}, max {c.get('max_ccn', 0)} | "
            f"avg func len {c.get('avg_func_len', 0)}"
        )
        lines.append(
            f"Over-threshold: {c.get('functions_over_ccn', 0)} funcs CCN>10, "
            f"{c.get('functions_over_len', 0)} funcs >60 lines"
        )
        lines.append(
            f"SATD: {s.get('count', 0)} markers "
            f"({s.get('per_kloc', 0)} per KLOC)"
        )

        smells = r.get("smells", {})
        top_ccn = smells.get("high_complexity_functions", [])
        if top_ccn:
            worst = top_ccn[0]
            lines.append(
                f"Worst function: {worst['function']} "
                f"({worst['file']}:{worst['line']}) CCN {worst['ccn']}"
            )
        big = smells.get("large_files", [])
        if big:
            lines.append(f"Largest file: {big[0]['file']} ({big[0]['nloc']} NLOC)")

        if r.get("truncated"):
            lines.append("(Scan truncated by file/time cap.)")

        report = r.get("report_path")
        if report:
            lines.append("")
            lines.append(f"Full report: {report}")
        return "\n".join(lines)
