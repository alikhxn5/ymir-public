"""Tamper-evident, append-only audit log of privileged actions (Pillar 2).

ROADMAP Pillar 2 calls for "a capability manifest + audit log of every
privileged call". This module is the general audit spine: approvals, outbound
iMessages, agent spawns/outcomes, and pref/config changes all land here. (The
commerce-specific ``_commerce_core.AuditStore`` keeps its own domain log with
before/after state; this module reuses its proven append-only design — fresh
connection per call via ``contextlib.closing``, commit per append, NO
update/delete API — and adds a sha256 hash chain for tamper evidence.)

Design:

- SQLite at ``DATA/audit.sqlite3`` (override: ``YMIR_AUDIT_DB`` env var), WAL
  journal mode. The public API is append + read + verify_chain — nothing else.
- **Hash chain**: every row stores ``hash = sha256(prev_hash + canonical row
  content)``, seeded from a fixed genesis value. Editing or deleting ANY
  historical row breaks the chain at that point, and ``verify_chain()``
  returns the first broken scan index (``None`` == intact). Known limitation
  of a pure hash chain: truncating the *newest* rows off the tail is not
  self-detectable — catching that needs an external anchor (e.g. the iCloud
  backup snapshot of this file), which is out of scope here.
- **No secrets**: args pass through key-based redaction (same idea as
  ``icloud_sync._SECRET_KEY_RE``) plus a value-shaped token scrub, then are
  truncated to ``MAX_SUMMARY`` chars. Message bodies are never logged at all —
  callers log length + sha256 instead (see ``sha256_hex``).
- **Best-effort by contract**: call sites use module-level ``emit(...)``,
  which NEVER raises — an audit failure is logged and swallowed, because the
  log must never break the action it records.
- **Cheap + thread-safe**: one tiny INSERT per event, serialized by an
  in-process lock and a ``BEGIN IMMEDIATE`` transaction (the read-last-hash +
  insert pair is atomic even across processes). Callers on the event loop can
  emit directly; hot paths that already run in the TaskManager pool
  (imessage send, prefs apply) emit from their worker thread.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Optional

from . import log
from .config import DATA

_log = log.get("audit")

# --------------------------------------------------------------------------- #
# redaction
# --------------------------------------------------------------------------- #

# Keys whose values are secrets (same shape as icloud_sync._SECRET_KEY_RE).
_SECRET_KEY_RE = re.compile(
    r"(token|secret|password|passwd|api[_-]?key|access[_-]?key|"
    r"client[_-]?secret|bearer|credential)",
    re.IGNORECASE,
)

# Value-shaped secrets inside free-form strings: API-key prefixes
# (sk-/shpat_/ghp_/xox…), "Bearer <blob>", "password: hunter2", JWTs.
_SECRET_VALUE_RE = re.compile(
    r"(sk-[A-Za-z0-9_\-]{8,}"
    r"|shpat_[A-Za-z0-9]{8,}"
    r"|gh[pousr]_[A-Za-z0-9]{16,}"
    r"|xox[a-z]-[A-Za-z0-9\-]{8,}"
    r"|bearer\s+[A-Za-z0-9._\-]{8,}"
    r"|(?:token|secret|password|passwd|api[_-]?key|credential)\s*[=:]\s*\S+"
    r"|eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,})",
    re.IGNORECASE,
)

REDACTED = "[redacted]"

# Hard cap on args_summary — the audit log records THAT something happened
# and roughly with what, never full payloads.
MAX_SUMMARY = 500


def redact(obj: Any) -> Any:
    """Recursively replace values under secret-looking keys and scrub
    token-shaped substrings out of strings. Non-destructive (returns a copy)."""
    if isinstance(obj, dict):
        return {
            k: (REDACTED if _SECRET_KEY_RE.search(str(k)) else redact(v))
            for k, v in obj.items()
        }
    if isinstance(obj, (list, tuple)):
        return [redact(v) for v in obj]
    if isinstance(obj, str):
        return _SECRET_VALUE_RE.sub(REDACTED, obj)
    return obj


def summarize(args: Any, limit: int = MAX_SUMMARY) -> str:
    """Redacted, truncated, deterministic one-line summary of call args."""
    if args is None:
        return ""
    if isinstance(args, str):
        text = _SECRET_VALUE_RE.sub(REDACTED, args)
    else:
        try:
            text = json.dumps(redact(args), default=str, sort_keys=True,
                              ensure_ascii=False)
        except (TypeError, ValueError):
            text = _SECRET_VALUE_RE.sub(REDACTED, str(args))
    if len(text) > limit:
        text = text[:limit] + f"…(+{len(text) - limit} chars)"
    return text


def sha256_hex(data: str | bytes) -> str:
    """Content fingerprint for things we deliberately do NOT log (bodies)."""
    if isinstance(data, str):
        data = data.encode("utf-8", "replace")
    return hashlib.sha256(data).hexdigest()


# --------------------------------------------------------------------------- #
# the store
# --------------------------------------------------------------------------- #

_GENESIS = hashlib.sha256(b"ymir-audit-genesis").hexdigest()


def _default_path() -> Path:
    env = os.environ.get("YMIR_AUDIT_DB", "").strip()
    return Path(env) if env else (DATA / "audit.sqlite3")


class Audit:
    """Append-only, hash-chained SQLite audit log. No update, no delete."""

    def __init__(self, path: Path | str | None = None):
        self.path = Path(path) if path is not None else _default_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init_db()

    def _connect(self):
        """closing() over a fresh connection — `with sqlite3.connect(...)`
        alone commits but never closes (same leak _commerce_core fixed)."""
        conn = sqlite3.connect(str(self.path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        return contextlib.closing(conn)

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS audit ("
                " id INTEGER PRIMARY KEY AUTOINCREMENT,"
                " ts TEXT NOT NULL,"
                " actor TEXT NOT NULL,"
                " action TEXT NOT NULL,"
                " target TEXT NOT NULL DEFAULT '',"
                " args_summary TEXT NOT NULL DEFAULT '',"
                " result TEXT NOT NULL DEFAULT 'ok',"
                " approval_id TEXT NOT NULL DEFAULT '',"
                " prev_hash TEXT NOT NULL,"
                " hash TEXT NOT NULL )"
            )
            conn.commit()

    @staticmethod
    def _row_hash(prev_hash: str, ts: str, actor: str, action: str,
                  target: str, args_summary: str, result: str,
                  approval_id: str) -> str:
        # A JSON array is canonical: fixed field order, unambiguous escaping.
        canonical = json.dumps(
            [ts, actor, action, target, args_summary, result, approval_id],
            separators=(",", ":"), ensure_ascii=False,
        )
        return hashlib.sha256((prev_hash + canonical).encode("utf-8")).hexdigest()

    def append(
        self,
        *,
        actor: str,
        action: str,
        target: str = "",
        args: Any = None,
        result: str = "ok",
        approval_id: str = "",
    ) -> int:
        """Append one immutable row; returns its rowid. Each append commits.
        May raise on DB failure — call sites should use module-level emit(),
        which wraps this and never lets an audit failure escape."""
        ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        actor, action = str(actor), str(action)
        target, result = str(target), str(result)
        approval_id = str(approval_id)
        args_summary = summarize(args)
        with self._lock, self._connect() as conn:
            # BEGIN IMMEDIATE: the read-last-hash + insert pair is atomic even
            # against a second process appending to the same file.
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT hash FROM audit ORDER BY id DESC LIMIT 1"
            ).fetchone()
            prev = row["hash"] if row is not None else _GENESIS
            h = self._row_hash(prev, ts, actor, action, target,
                               args_summary, result, approval_id)
            cur = conn.execute(
                "INSERT INTO audit (ts, actor, action, target, args_summary,"
                " result, approval_id, prev_hash, hash)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (ts, actor, action, target, args_summary, result,
                 approval_id, prev, h),
            )
            conn.commit()
            return int(cur.lastrowid)

    def read(self, *, actor: str | None = None, action: str | None = None,
             limit: int = 100) -> list[dict]:
        """Read back rows, newest first. Optional actor/action filters."""
        sql = "SELECT * FROM audit"
        clauses: list[str] = []
        params: list[Any] = []
        if actor is not None:
            clauses.append("actor = ?")
            params.append(actor)
        if action is not None:
            clauses.append("action = ?")
            params.append(action)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(int(limit))
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def verify_chain(self) -> Optional[int]:
        """Walk the whole chain oldest-first. Returns the 0-based scan index
        of the FIRST broken row (its prev_hash doesn't match the previous
        row's hash, or its stored hash doesn't match its own content), or
        None if the chain is intact. A deleted middle row surfaces as a break
        at the first surviving row after the gap."""
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM audit ORDER BY id ASC").fetchall()
        prev = _GENESIS
        for idx, row in enumerate(rows):
            if row["prev_hash"] != prev:
                return idx
            expected = self._row_hash(
                row["prev_hash"], row["ts"], row["actor"], row["action"],
                row["target"], row["args_summary"], row["result"],
                row["approval_id"],
            )
            if row["hash"] != expected:
                return idx
            prev = row["hash"]
        return None


# --------------------------------------------------------------------------- #
# module-level default store + best-effort emit
# --------------------------------------------------------------------------- #

_default: Audit | None = None
_default_lock = threading.Lock()


def get_audit() -> Audit:
    """The process-wide default store at DATA/audit.sqlite3 (lazy)."""
    global _default
    with _default_lock:
        if _default is None:
            _default = Audit()
        return _default


def emit(
    *,
    actor: str,
    action: str,
    target: str = "",
    args: Any = None,
    result: str = "ok",
    approval_id: str = "",
) -> int | None:
    """Best-effort append to the default audit log. NEVER raises: an audit
    write failure is logged and swallowed so it cannot crash the privileged
    action it was recording. Returns the rowid, or None if the write failed."""
    try:
        return get_audit().append(
            actor=actor, action=action, target=target, args=args,
            result=result, approval_id=approval_id,
        )
    except Exception as e:  # noqa: BLE001 — audit must never break the caller
        try:
            _log.warning("audit write dropped %s: %s",
                         log.kv(actor=str(actor)[:40], action=str(action)[:60]), e)
        except Exception:  # noqa: BLE001 — not even logging may raise
            pass
        return None
