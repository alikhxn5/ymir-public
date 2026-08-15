"""Structured logging for Ymir.

One line per event, key=value tail, ISO timestamps. Everything goes to
stderr (launchd captures it) and to data/ymir.log with size-based rotation.

Error ledger: setup() also installs a lightweight in-process handler that
aggregates every ERROR+ record (and WARNINGs from a small watchlist of
failure-prone subsystems) into a bounded in-memory ledger, grouped by logger
name. This exists because a long list of failures used to log and die in the
file — iMessage send failures, poll-loop crashes, scheduler job deaths,
plugin startup failures — with nothing ever surfacing them to the user.
The selfmonitor plugin consumes `errors_since()` on its schedule and
escalates (debounced) over iMessage. The ledger never touches disk and can
never raise out of emit() — a broken monitor must not break logging.
"""

from __future__ import annotations

import logging
import logging.handlers
import re
import sys
import threading
import time

from .config import DATA

_FMT = "%(asctime)s %(levelname).1s %(name)s | %(message)s"

# ---------------------------------------------------------------------------
# error ledger
# ---------------------------------------------------------------------------

# WARNING-level records are only worth escalating from subsystems whose
# warnings are actual delivery/poll failures (GAP: they never reached the
# user). Everything else's warnings stay log-only to keep noise down.
WARN_WATCH = (
    "ymir.transports.imessage",   # chat.db reconnects, send retries
    "ymir.kernel.process",        # agent report/persist delivery failures
    "ymir.scheduler",             # schedule state persist failures
    "ymir.main",
    "ymir.icloud_sync",
)
_LEDGER_MAX_KEYS = 128
_OVERFLOW_KEY = "ymir.other"
_MSG_TRUNC = 200

# Defense in depth for "never alert with secrets": an unbroken 28+ char
# alphanumeric run in a log message is almost certainly a token/key/hash and
# never needed for a human diagnosis. Paths survive (slashes break the run).
_SECRET_RUN = re.compile(r"[A-Za-z0-9_\-]{28,}")

_ledger_lock = threading.Lock()
_ledger: dict[str, dict] = {}
_ledger_started = time.time()


def scrub(text: str) -> str:
    """Redact token-shaped runs; used for anything that may reach an alert."""
    return _SECRET_RUN.sub("[redacted]", text or "")


class _LedgerHandler(logging.Handler):
    """Aggregate ERROR+ (and watchlisted WARNING) records per logger name."""

    def emit(self, record: logging.LogRecord) -> None:  # noqa: D102
        try:
            if record.levelno < logging.WARNING:
                return
            if record.levelno < logging.ERROR and not record.name.startswith(WARN_WATCH):
                return
            try:
                msg = record.getMessage()
            except Exception:  # noqa: BLE001 — bad format args must not raise
                msg = str(record.msg)
            msg = scrub(msg)[:_MSG_TRUNC]
            now = time.time()
            with _ledger_lock:
                key = record.name
                if key not in _ledger and len(_ledger) >= _LEDGER_MAX_KEYS:
                    key = _OVERFLOW_KEY
                e = _ledger.setdefault(
                    key,
                    {"errors": 0, "warnings": 0, "first_ts": now,
                     "last_ts": now, "last_level": "", "last_msg": ""},
                )
                if record.levelno >= logging.ERROR:
                    e["errors"] += 1
                else:
                    e["warnings"] += 1
                e["last_ts"] = now
                e["last_level"] = record.levelname[:1]
                e["last_msg"] = msg
        except Exception:  # noqa: BLE001 — the monitor must never break logging
            pass


def error_ledger() -> dict[str, dict]:
    """Snapshot of the whole in-process ledger ({logger: counters})."""
    with _ledger_lock:
        return {k: dict(v) for k, v in _ledger.items()}


def errors_since(ts: float) -> dict[str, dict]:
    """Ledger entries whose most recent record is newer than `ts`."""
    with _ledger_lock:
        return {k: dict(v) for k, v in _ledger.items() if v["last_ts"] > ts}


def ledger_started() -> float:
    """Epoch when this process's ledger began (i.e. roughly process start)."""
    return _ledger_started


def reset_ledger() -> None:
    """Testing hook: drop all aggregated records."""
    global _ledger_started
    with _ledger_lock:
        _ledger.clear()
        _ledger_started = time.time()


def setup(level: str = "INFO") -> None:
    root = logging.getLogger()
    if root.handlers:  # idempotent
        return
    root.setLevel(level)

    console = logging.StreamHandler(sys.stderr)
    console.setFormatter(logging.Formatter(_FMT))
    root.addHandler(console)

    DATA.mkdir(exist_ok=True)
    rotating = logging.handlers.RotatingFileHandler(
        DATA / "ymir.log", maxBytes=5_000_000, backupCount=3
    )
    rotating.setFormatter(logging.Formatter(_FMT))
    root.addHandler(rotating)

    root.addHandler(_LedgerHandler())


def get(name: str) -> logging.Logger:
    return logging.getLogger(f"ymir.{name}")


def kv(**pairs) -> str:
    """Format trailing key=value context: log.info('sent %s', kv(chat=c))."""
    return " ".join(f"{k}={v}" for k, v in pairs.items())
