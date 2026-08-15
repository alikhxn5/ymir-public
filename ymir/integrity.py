"""Integrity baseline & tamper detection for Ymir (blue-team hardening).

Ymir auto-discovers plugins, boots from launchd plists, and trusts a pile of
JSON state files — and before this module, nothing verified ANY of it. This
module provides:

  * baseline(reason=...) — record a sha256 manifest of every ymir/**/*.py,
    config.json (HASH ONLY — contents are never stored or logged), the
    launchd plists, requirements.txt, run.sh and scripts/*.sh|*.plist.
    Re-baselining is a deliberate, audited act: each call appends the
    superseded baseline and the exact changes it accepted to a capped
    history inside the manifest.
  * verify() — structured findings (added / removed / modified, split by
    severity), plus git drift (uncommitted tracked changes, HEAD vs
    origin/main) and a memory.db health check (PRAGMA integrity_check +
    WAL size sanity).
  * load_json_state() / quarantine_file() — the shared loud-corruption
    state loader: a torn or tampered state file is logged at ERROR,
    preserved as <name>.corrupt-<n> for forensics, recorded as an
    integrity event, and the caller degrades safely instead of silently
    resetting.

Everything here is best-effort: no function raises to its caller, nothing
blocks the event loop for long, and no secret ever enters the manifest,
the events file, or a log line.

Consumers: ymir/usage.py, ymir/scheduler.py, ymir/transports/imessage.py
(state loading) and the selfmonitor/watchdog layer (verify + events).
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from . import log
from .config import DATA, ROOT
from .util import write_json_atomic

_log = log.get("integrity")

# Severity levels for findings.
SEV_HIGH = "high"
SEV_MEDIUM = "medium"
SEV_LOW = "low"

# Where the signed-off baseline manifest and the corruption/tamper event log
# live. Both are written atomically (write_json_atomic) and hold NO secrets —
# only paths, hashes, timestamps and short reasons.
MANIFEST_PATH = DATA / "integrity_manifest.json"
EVENTS_PATH = DATA / "integrity_events.json"

# launchd plists that actually control what code launchd runs. An edited
# ProgramArguments here is invisible to everything else in the repo.
PLIST_PATHS = (
    Path.home() / "Library" / "LaunchAgents" / "com.adept.ymir.plist",
    Path.home() / "Library" / "LaunchAgents" / "com.adept.ymir.watchdog.plist",
)

# Repo-relative glob patterns covered by the manifest (besides the plists).
_REPO_GLOBS = (
    "ymir/**/*.py",
    "scripts/*.sh",
    "scripts/*.plist",
)
_REPO_SINGLES = ("config.json", "requirements.txt", "run.sh")

_HISTORY_CAP = 20  # audit entries kept in the manifest
_EVENTS_CAP = 50  # events kept in integrity_events.json
_GIT_TIMEOUT_S = 10
_DIRTY_FINDINGS_CAP = 25
# WAL sanity: warn when memory.db-wal exceeds BOTH this floor and 5x the db.
_WAL_FLOOR_BYTES = 64 * 1024 * 1024
_WAL_RATIO = 5

_events_lock = threading.Lock()


# ------------------------------------------------------------------ findings


@dataclass
class Finding:
    """One integrity observation. kind: modified|added|removed|git_dirty|
    git_drift|db_corrupt|db_missing|wal_bloat|no_baseline."""

    severity: str
    kind: str
    path: str
    detail: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class VerifyReport:
    """Structured verify() result. `ok` is True only when there are zero
    findings; `errors` are best-effort checks that could not run (they do
    not flip `ok` — absence of evidence, not evidence of tampering)."""

    ok: bool
    baseline_ts: float | None
    baseline_reason: str
    findings: list[Finding] = field(default_factory=list)
    checked: int = 0
    errors: list[str] = field(default_factory=list)

    @property
    def high(self) -> list[Finding]:
        return [f for f in self.findings if f.severity == SEV_HIGH]

    @property
    def medium(self) -> list[Finding]:
        return [f for f in self.findings if f.severity == SEV_MEDIUM]

    @property
    def low(self) -> list[Finding]:
        return [f for f in self.findings if f.severity == SEV_LOW]

    def summary(self) -> str:
        if self.ok:
            return f"integrity OK ({self.checked} files verified)"
        return (
            f"integrity: {len(self.high)} high / {len(self.medium)} medium / "
            f"{len(self.low)} low finding(s) across {self.checked} files"
        )

    def alert_text(self, max_lines: int = 8) -> str:
        """User-facing alert body (for iMessage). Empty string when there is
        nothing worth alerting on (no high/medium findings)."""
        serious = self.high + self.medium
        if not serious:
            return ""
        lines = [
            f"Integrity alert: {len(self.high)} high, "
            f"{len(self.medium)} medium finding(s)."
        ]
        for f in serious[:max_lines]:
            lines.append(f"[{f.severity.upper()}] {f.kind}: {f.path}"
                         + (f" — {f.detail}" if f.detail else ""))
        if len(serious) > max_lines:
            lines.append(f"…and {len(serious) - max_lines} more.")
        lines.append(
            "If these changes are yours, re-baseline deliberately: "
            'ymir.integrity.baseline(reason="…").'
        )
        return "\n".join(lines)

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "baseline_ts": self.baseline_ts,
            "baseline_reason": self.baseline_reason,
            "checked": self.checked,
            "findings": [f.to_dict() for f in self.findings],
            "errors": list(self.errors),
        }


def _severity_for(key: str) -> str:
    """Classify a manifest key. Plugins/plists/config/daemon code are HIGH
    (they change what code runs or how wide the blast radius is); deps are
    MEDIUM; docs are LOW."""
    if key.endswith(".plist") or key == "config.json":
        return SEV_HIGH
    if key.startswith("ymir/plugins/"):
        return SEV_HIGH
    if key.endswith(".py") or key.endswith(".sh") or key == "run.sh":
        return SEV_HIGH
    if key == "requirements.txt":
        return SEV_MEDIUM
    if key.endswith((".md", ".rst")) or key.startswith("docs/"):
        return SEV_LOW
    return SEV_MEDIUM


# ------------------------------------------------------------------ manifest


def file_sha256(path: Path | str) -> str:
    """sha256 hex digest of a file, streamed. Raises OSError on read failure
    (callers here always catch it)."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def build_manifest(
    root: Path | None = None, plists: tuple | list | None = None
) -> tuple[dict, list[str]]:
    """Hash the covered file set. Returns ({key: {sha256, bytes}}, errors).

    Keys are repo-relative posix paths; plists keep their absolute path so
    files outside the repo are unambiguous. Contents are NEVER stored —
    config.json in particular is hash-only.
    """
    root = Path(root or ROOT)
    files: dict[str, dict] = {}
    errors: list[str] = []

    targets: list[tuple[str, Path]] = []
    for pattern in _REPO_GLOBS:
        try:
            for p in sorted(root.glob(pattern)):
                if p.is_file():
                    targets.append((p.relative_to(root).as_posix(), p))
        except OSError as e:
            errors.append(f"glob {pattern}: {e}")
    for name in _REPO_SINGLES:
        p = root / name
        if p.is_file():
            targets.append((name, p))
    for p in (PLIST_PATHS if plists is None else plists):
        p = Path(p)
        if p.is_file():
            targets.append((str(p), p))

    for key, p in targets:
        try:
            files[key] = {"sha256": file_sha256(p), "bytes": p.stat().st_size}
        except OSError as e:
            errors.append(f"{key}: {e}")
    return files, errors


def load_baseline(manifest_path: Path | None = None) -> dict | None:
    """The recorded baseline manifest, or None if absent/unreadable."""
    path = Path(manifest_path or MANIFEST_PATH)
    try:
        obj = json.loads(path.read_text())
        return obj if isinstance(obj, dict) and isinstance(obj.get("files"), dict) else None
    except (OSError, ValueError):
        return None


def baseline(
    reason: str = "manual",
    root: Path | None = None,
    plists: tuple | list | None = None,
    manifest_path: Path | None = None,
) -> dict:
    """Record a new baseline manifest. DELIBERATE ACT — call this after a
    legitimate deploy so verify() stops alarming on your own changes.

    Never automatic. Every call is audited: the superseded baseline and the
    exact set of added/removed/modified paths it accepted are appended to
    the manifest's `history` (capped). Returns the new baseline dict.
    """
    path = Path(manifest_path or MANIFEST_PATH)
    files, errors = build_manifest(root=root, plists=plists)
    now = time.time()
    prev = load_baseline(path)

    history: list[dict] = []
    if prev:
        history = [h for h in prev.get("history", []) if isinstance(h, dict)]
        old = prev.get("files", {})
        added = sorted(set(files) - set(old))
        removed = sorted(set(old) - set(files))
        modified = sorted(
            k for k in set(files) & set(old)
            if files[k].get("sha256") != old[k].get("sha256")
        )
        history.append({
            "superseded_ts": prev.get("created_ts"),
            "superseded_reason": prev.get("reason", ""),
            "rebaselined_ts": now,
            "rebaselined_iso": _iso(now),
            "reason": reason,
            "accepted": {
                "added": added[:40],
                "removed": removed[:40],
                "modified": modified[:40],
                "counts": {
                    "added": len(added),
                    "removed": len(removed),
                    "modified": len(modified),
                },
            },
        })
        history = history[-_HISTORY_CAP:]

    doc = {
        "version": 1,
        "created_ts": now,
        "created_iso": _iso(now),
        "reason": reason,
        "hostname": _hostname(),
        "git_head": _git_out(Path(root or ROOT), "rev-parse", "HEAD") or "",
        "files": files,
        "errors": errors,
        "history": history,
    }
    try:
        write_json_atomic(path, doc, indent=1)
    except OSError as e:
        _log.error("could not write integrity baseline to %s: %s", path, e)
    _log.warning(
        "integrity baseline recorded %s",
        log.kv(files=len(files), reason=reason, path=str(path)),
    )
    return doc


def verify(
    root: Path | None = None,
    plists: tuple | list | None = None,
    manifest_path: Path | None = None,
    db_path: Path | None = None,
    include_git: bool = True,
    include_db: bool = True,
) -> VerifyReport:
    """Compare the current tree against the recorded baseline.

    Returns a VerifyReport (never raises). With no baseline recorded, the
    report is not-ok with a single `no_baseline` finding — you cannot attest
    what you never measured.
    """
    try:
        return _verify_inner(root, plists, manifest_path, db_path, include_git, include_db)
    except Exception as e:  # noqa: BLE001 — verify must never crash a caller
        _log.exception("integrity verify crashed")
        return VerifyReport(
            ok=False, baseline_ts=None, baseline_reason="",
            findings=[], errors=[f"verify crashed: {e}"],
        )


def _verify_inner(root, plists, manifest_path, db_path, include_git, include_db) -> VerifyReport:
    base = load_baseline(manifest_path)
    findings: list[Finding] = []
    errors: list[str] = []

    if base is None:
        return VerifyReport(
            ok=False, baseline_ts=None, baseline_reason="",
            findings=[Finding(
                SEV_MEDIUM, "no_baseline", str(manifest_path or MANIFEST_PATH),
                'no integrity baseline recorded — run integrity.baseline(reason="initial")',
            )],
        )

    current, errs = build_manifest(root=root, plists=plists)
    errors.extend(errs)
    old = base["files"]

    for key in sorted(set(current) - set(old)):
        findings.append(Finding(
            _severity_for(key), "added", key,
            "file did not exist at baseline",
        ))
    for key in sorted(set(old) - set(current)):
        findings.append(Finding(
            _severity_for(key), "removed", key,
            "file existed at baseline and is now missing/unreadable",
        ))
    for key in sorted(set(old) & set(current)):
        if current[key].get("sha256") != old[key].get("sha256"):
            findings.append(Finding(
                _severity_for(key), "modified", key,
                f"sha256 differs from baseline "
                f"({old[key].get('bytes')}B -> {current[key].get('bytes')}B)",
            ))

    if include_git:
        gf, ge = check_git_drift(root=root)
        findings.extend(gf)
        errors.extend(ge)
    if include_db:
        df, de = check_memory_db(db_path=db_path)
        findings.extend(df)
        errors.extend(de)

    report = VerifyReport(
        ok=not findings,
        baseline_ts=base.get("created_ts"),
        baseline_reason=base.get("reason", ""),
        findings=findings,
        checked=len(current),
        errors=errors,
    )
    if not report.ok:
        _log.warning("integrity verify: %s", report.summary())
    return report


# ----------------------------------------------------------------- git drift


def _git_out(root: Path, *args: str) -> str | None:
    """stdout of `git -C root <args>` or None on any failure. Never raises."""
    try:
        r = subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True, text=True, timeout=_GIT_TIMEOUT_S,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout.strip() if r.returncode == 0 else None


def check_git_drift(root: Path | None = None) -> tuple[list[Finding], list[str]]:
    """Uncommitted changes to tracked files + HEAD vs origin/main.

    No network: origin/main is whatever the local remote-tracking ref says
    (a fetch is someone else's job). Best-effort; returns (findings, errors).
    """
    root = Path(root or ROOT)
    findings: list[Finding] = []
    errors: list[str] = []

    status = _git_out(root, "status", "--porcelain", "--untracked-files=no")
    if status is None:
        errors.append("git status unavailable (not a repo, or git missing)")
    elif status:
        lines = [ln for ln in status.splitlines() if ln.strip()]
        for ln in lines[:_DIRTY_FINDINGS_CAP]:
            # porcelain v1: "XY path" — split rather than slice, because the
            # leading status column may already be whitespace-trimmed.
            parts = ln.strip().split(maxsplit=1)
            code, path = (parts[0], parts[1]) if len(parts) == 2 else ("??", ln.strip())
            findings.append(Finding(
                _severity_for(path), "git_dirty", path,
                f"uncommitted change to a tracked file ({code})",
            ))
        if len(lines) > _DIRTY_FINDINGS_CAP:
            findings.append(Finding(
                SEV_MEDIUM, "git_dirty", "(more)",
                f"{len(lines) - _DIRTY_FINDINGS_CAP} additional dirty tracked files",
            ))

    head = _git_out(root, "rev-parse", "HEAD")
    main = _git_out(root, "rev-parse", "origin/main")
    if head and main and head != main:
        findings.append(Finding(
            SEV_LOW, "git_drift", "HEAD",
            f"HEAD {head[:9]} != origin/main {main[:9]} "
            "(deploy drift, or unpushed/unpulled commits)",
        ))
    elif head and not main:
        errors.append("origin/main not resolvable — cannot check deploy drift")
    return findings, errors


# ------------------------------------------------------------------ memory.db


def check_memory_db(db_path: Path | None = None) -> tuple[list[Finding], list[str]]:
    """PRAGMA integrity_check + WAL-size sanity on memory.db (read-only).

    Best-effort; returns (findings, errors) and never raises.
    """
    db = Path(db_path or DATA / "memory.db")
    findings: list[Finding] = []
    errors: list[str] = []
    wal = db.with_name(db.name + "-wal")

    if not db.exists():
        if wal.exists():
            findings.append(Finding(
                SEV_HIGH, "db_missing", str(db),
                "memory.db is gone but its -wal sidecar remains",
            ))
        return findings, errors

    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            rows = conn.execute("PRAGMA integrity_check(10)").fetchall()
            msgs = [str(r[0]) for r in rows]
            if msgs != ["ok"]:
                findings.append(Finding(
                    SEV_HIGH, "db_corrupt", str(db),
                    "PRAGMA integrity_check: " + "; ".join(msgs[:3]),
                ))
        finally:
            conn.close()
    except sqlite3.Error as e:
        findings.append(Finding(
            SEV_HIGH, "db_corrupt", str(db),
            f"cannot integrity-check ({e}) — file may not be a SQLite database",
        ))
    except OSError as e:
        errors.append(f"memory.db unreadable: {e}")

    try:
        if wal.exists():
            wal_size = wal.stat().st_size
            db_size = max(db.stat().st_size, 1)
            if wal_size > _WAL_FLOOR_BYTES and wal_size > _WAL_RATIO * db_size:
                findings.append(Finding(
                    SEV_MEDIUM, "wal_bloat", str(wal),
                    f"WAL is {wal_size // (1024 * 1024)}MB vs db "
                    f"{db_size // (1024 * 1024)}MB — checkpointing may be failing",
                ))
    except OSError as e:
        errors.append(f"wal stat failed: {e}")
    return findings, errors


# --------------------------------------------- loud state loading (GAP B API)


def quarantine_file(path: Path | str) -> Path | None:
    """Preserve a corrupt file as <name>.corrupt-<n> (first free n) instead of
    overwriting the evidence. Returns the new path, or None if it could not
    be moved. Never raises."""
    path = Path(path)
    try:
        for n in range(1, 100):
            cand = path.with_name(f"{path.name}.corrupt-{n}")
            if not cand.exists():
                path.rename(cand)
                return cand
    except OSError as e:
        _log.warning("could not quarantine %s: %s", path, e)
    return None


def load_json_state(
    path: Path | str, *, expect: type = dict, label: str = ""
) -> tuple[Any, str]:
    """Load a JSON state file with LOUD corruption handling.

    Returns (obj, status):
      * ("ok")        — obj is the parsed value, isinstance of `expect`.
      * ("missing")   — file absent (normal first boot); obj is None.
      * ("corrupt")   — invalid JSON or wrong top-level type. The file is
                        preserved as <name>.corrupt-<n>, an ERROR is logged,
                        and an integrity event is recorded. obj is None.
      * ("unreadable")— OS-level read failure (permissions, IO). Logged and
                        recorded; the file is left in place. obj is None.

    Never raises. Callers decide what a safe empty state looks like — this
    function only guarantees the failure is visible and the evidence kept.
    """
    path = Path(path)
    name = label or path.name
    try:
        text = path.read_text()
    except FileNotFoundError:
        return None, "missing"
    except OSError as e:
        _log.error("state file %s unreadable: %s", path, e)
        record_event("state_unreadable", str(path), str(e), severity=SEV_MEDIUM)
        return None, "unreadable"
    try:
        obj = json.loads(text)
        if not isinstance(obj, expect):
            raise ValueError(
                f"expected {expect.__name__}, got {type(obj).__name__}"
            )
    except ValueError as e:  # json.JSONDecodeError is a ValueError
        kept = quarantine_file(path)
        _log.error(
            "STATE CORRUPTION in %s (%s): %s — preserved as %s; "
            "state resets to empty (visible, not silent)",
            path, name, e, kept or "(rename failed; left in place)",
        )
        record_event(
            "state_corrupt", str(path),
            f"{e}; preserved={kept.name if kept else 'rename-failed'}",
            severity=SEV_HIGH,
        )
        return None, "corrupt"
    return obj, "ok"


# ------------------------------------------------------------ event registry


def record_event(kind: str, path: str, detail: str, severity: str = SEV_HIGH) -> None:
    """Append an integrity event to DATA/integrity_events.json (capped,
    atomic, best-effort). Events survive restarts so the monitoring layer
    can alert on corruption that happened during boot."""
    event = {
        "ts": time.time(),
        "iso": _iso(time.time()),
        "kind": kind,
        "path": path,
        "detail": str(detail)[:400],
        "severity": severity,
    }
    try:
        with _events_lock:
            events: list = []
            try:
                loaded = json.loads(EVENTS_PATH.read_text())
                if isinstance(loaded, list):
                    events = loaded
            except (OSError, ValueError):
                pass  # start fresh; the events file is itself best-effort
            events.append(event)
            write_json_atomic(EVENTS_PATH, events[-_EVENTS_CAP:], indent=1)
    except Exception:  # noqa: BLE001 — eventing must never hurt the caller
        _log.debug("integrity event persist failed", exc_info=True)


def recent_events(limit: int = _EVENTS_CAP) -> list[dict]:
    """Most recent integrity events (oldest first), [] on any failure."""
    try:
        loaded = json.loads(EVENTS_PATH.read_text())
        if isinstance(loaded, list):
            return [e for e in loaded if isinstance(e, dict)][-limit:]
    except (OSError, ValueError):
        pass
    return []


# --------------------------------------------------------------------- misc


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(ts))


def _hostname() -> str:
    try:
        import socket
        return socket.gethostname()
    except Exception:  # noqa: BLE001
        return "unknown"
