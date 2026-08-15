"""Process-wide health and circuit state for the Claude subscription runtime.

One failed ``claude -p`` process is a provider-level signal: launching the
same doomed command from every scheduled plugin wastes quota and floods the
error ledger.  The in-memory circuit permits one half-open probe after a
bounded Fibonacci delay.  A small redacted JSON snapshot gives the external
health check useful dependency state without exposing prompts or credentials.
"""

from __future__ import annotations

import json
import math
import os
import tempfile
import threading
import time
from pathlib import Path

from . import log
from .backoff import fib_delay
from .config import DATA

_log = log.get("provider")
DEFAULT_STATE = DATA / "provider_health.json"
STATE = DEFAULT_STATE
BASE_DELAY_S = 60.0
MAX_DELAY_S = 3600.0


class CircuitOpen(RuntimeError):
    def __init__(self, retry_seconds: float, detail: str = ""):
        self.retry_seconds = max(0.0, float(retry_seconds))
        self.detail = detail
        super().__init__(
            f"Claude provider circuit open; retry in {self.retry_seconds:.0f}s"
            + (f" ({detail})" if detail else "")
        )


def _empty_snapshot() -> dict:
    return {
        "status": "unknown",
        "failures": 0,
        "retry_after": 0.0,
        "last_failure": 0.0,
        "last_success": 0.0,
        "category": "",
        "detail": "",
        "exit_code": None,
    }


def _load_snapshot(path: Path) -> dict:
    """Best-effort restore so restarting Ymir cannot bypass an open circuit."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return _empty_snapshot()
    except (OSError, json.JSONDecodeError):
        return _empty_snapshot()

    snap = _empty_snapshot()
    status = str(raw.get("status") or "unknown")
    snap["status"] = status if status in ("unknown", "healthy", "degraded") else "unknown"
    for key in ("retry_after", "last_failure", "last_success"):
        try:
            value = float(raw.get(key) or 0.0)
        except (TypeError, ValueError):
            value = 0.0
        snap[key] = value if math.isfinite(value) and value >= 0 else 0.0
    try:
        snap["failures"] = max(0, int(raw.get("failures") or 0))
    except (TypeError, ValueError):
        snap["failures"] = 0
    snap["category"] = str(raw.get("category") or "")[:40]
    snap["detail"] = log.scrub(str(raw.get("detail") or ""))[:300]
    exit_code = raw.get("exit_code")
    snap["exit_code"] = exit_code if isinstance(exit_code, int) else None
    return snap


_lock = threading.Lock()
_generation = 0
_snapshot: dict = _load_snapshot(STATE)
_failures = int(_snapshot["failures"])
_retry_after = float(_snapshot["retry_after"])
_probe_generation: int | None = None


def _persist(snapshot: dict) -> None:
    """Best-effort atomic snapshot; provider calls must never fail on telemetry."""
    try:
        STATE.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(
            dir=str(STATE.parent), prefix=".provider-health.", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(snapshot, f, sort_keys=True)
            os.replace(tmp, STATE)
        finally:
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except OSError:
                pass
    except OSError as e:
        _log.warning("provider health snapshot write failed: %s", e)


def before_call(now: float | None = None) -> int:
    """Return a generation token or raise while the shared circuit is open."""
    global _probe_generation
    now = time.time() if now is None else float(now)
    with _lock:
        if _snapshot["status"] != "degraded":
            return _generation
        if now < _retry_after:
            raise CircuitOpen(_retry_after - now, _snapshot.get("category", ""))
        if _probe_generation == _generation:
            raise CircuitOpen(5.0, "half-open probe already running")
        _probe_generation = _generation
        return _generation


def record_failure(
    token: int,
    category: str,
    detail: str,
    exit_code: int | None = None,
    now: float | None = None,
) -> dict:
    """Open/escalate the circuit once for the token's provider generation."""
    global _generation, _failures, _retry_after, _probe_generation, _snapshot
    now = time.time() if now is None else float(now)
    detail = log.scrub(detail).replace("\n", " ").strip()[:300]
    with _lock:
        if token == _generation:
            _generation += 1
            _failures += 1
            _retry_after = now + fib_delay(
                _failures, base=BASE_DELAY_S, cap=MAX_DELAY_S
            )
        _probe_generation = None
        _snapshot = {
            **_snapshot,
            "status": "degraded",
            "failures": _failures,
            "retry_after": _retry_after,
            "last_failure": now,
            "category": category or "unknown",
            "detail": detail,
            "exit_code": exit_code,
        }
        snap = dict(_snapshot)
    _persist(snap)
    return snap


def record_success(token: int, now: float | None = None) -> dict:
    """Close the circuit only if this call belongs to the current generation."""
    global _failures, _retry_after, _probe_generation, _snapshot
    now = time.time() if now is None else float(now)
    with _lock:
        if token != _generation:
            return dict(_snapshot)  # stale success after a newer call failed
        _failures = 0
        _retry_after = 0.0
        _probe_generation = None
        _snapshot = {
            **_snapshot,
            "status": "healthy",
            "failures": 0,
            "retry_after": 0.0,
            "last_success": now,
            "category": "",
            "detail": "",
            "exit_code": None,
        }
        snap = dict(_snapshot)
    _persist(snap)
    return snap


def abandon(token: int) -> None:
    """Release a half-open probe cancelled by its caller without blaming Claude."""
    global _probe_generation
    with _lock:
        if _probe_generation == token:
            _probe_generation = None


def status() -> dict:
    with _lock:
        return dict(_snapshot)


def reset_for_tests(state_path: Path | None = None) -> None:
    """Reset module state; optionally redirect the snapshot path."""
    global STATE, _generation, _failures, _retry_after, _probe_generation, _snapshot
    with _lock:
        STATE = Path(state_path) if state_path is not None else DEFAULT_STATE
        _generation = 0
        _failures = 0
        _retry_after = 0.0
        _probe_generation = None
        _snapshot = _empty_snapshot()
