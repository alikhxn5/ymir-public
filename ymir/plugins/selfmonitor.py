"""selfmonitor — Ymir watches its own health and texts you when it's sick.

This is the assistant proactively saying "heads up, I'm having a problem"
instead of failing quietly. It complements (does not replace) the external
watchdog: that one restarts a dead process; this one is Ymir noticing, while
still alive, that something is going wrong and reaching out over iMessage.
The two watch EACH OTHER: the watchdog probes the daemon's heartbeat, and
this plugin probes the watchdog's liveness stamp + launchd job (a mutual
dead-man's switch — either half dying makes the other half yell).

startup() registers a scheduler job "self_check" (every
extras["selfmonitor"].get("every_hours", 0.5) hours = 30 min default). Each
run inspects Ymir itself across best-effort checks and, ONLY when a real
problem is found, texts config.imessage.chat_identifier a concise, human
diagnosis. The intent "health_self"/"selfcheck"/"diagnostics" runs the same
checks on demand and returns a full green/red status card regardless of
debounce.

Checks (each isolated — one blowing up never sinks the rest, and a check
that CRASHES is reported as its own loud red finding, never as green):
   1. TASK FAILURE RATE   — failed/timeout tasks since the last check.
   2. BRAIN REACHABILITY  — the `claude` CLI resolves (Max-plan backend).
   3. DISK SPACE          — free GB on every distinct volume behind /, data/, work/.
   4. HEARTBEAT           — ROOT/.heartbeat mtime age + log dir writable.
   5. TOKEN USAGE / COST  — today's total near the daily cap (informational).
   6. SCHEDULER LIVENESS  — loop tick age + per-job failure counts + job staleness.
   7. LOG ERROR SPIKE     — level-E/C lines + tracebacks in the ymir.log tail.
   8. WATCHDOG LIVENESS   — data/.watchdog-liveness stamp age + launchd job loaded.
   9. SECOND INSTANCE     — more than one `-m ymir.main` process running.
  10. PROCESS HEALTH      — own RSS + open-fd count vs limits (stdlib/ps, no psutil).
  11. IMESSAGE POLL PATH  — chat.db readable from THIS process (FDA canary)
                            + age of the last processed message.
  12. KERNEL / AGENTS     — running agent count + agents stuck past their
                            hard runtime ceiling (supervisor wedged).
  13. BACKUP FRESHNESS    — iCloud brain-backup age vs its configured cadence.
  14. INTEGRITY           — consumes ymir.integrity when present (seam below).
  15. RUNTIME ERRORS      — escalates log.error_ledger() groups: iMessage send/
                            poll failures, scheduler job deaths, plugin startup
                            failures, agent delivery failures… everything that
                            used to log and die in the file.

Debounce: DATA/selfmonitor_state.json remembers, per check key, when we last
alerted and last-seen counters. The same problem isn't re-alerted more than
once per alert_cooldown_hours (default 6). When a previously-alerted problem
clears, one brief "recovered" note is sent.

Delivery gates the whole write. The state file records an alert only after the
send is confirmed, so a page that failed or hung never buys a cooldown and
never leaves the file claiming he was told. Confirmed means the sender's own
audit row, never merely that ctx.notify returned: notify sends nothing and
raises nothing when the iMessage transport is disabled or absent. A run whose
page is unconfirmed saves nothing at all, which leaves every counter baseline
in place so the next run raises the same findings again, and drops a
DATA/.selfmonitor-undelivered.json marker an external watchdog can read.

config.json extras block ("selfmonitor"):
    "selfmonitor": {
        "enabled": true,
        "every_hours": 0.5,
        "free_gb_min": 5,
        "alert_cooldown_hours": 6
    }
"""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

from .. import audit as audit_mod
from .. import log
from ..config import DATA, ROOT, WORK
from ..events import Message, Reply
from ..util import write_json_atomic
from .base import Context, Plugin

_log = log.get("plugins.selfmonitor")

STATE = DATA / "selfmonitor_state.json"
HEARTBEAT = ROOT / ".heartbeat"
LOGFILE = DATA / "ymir.log"
SCHEDULE = DATA / "schedule.json"
WATCHDOG_STAMP = DATA / ".watchdog-liveness"
IMSG_STATE = DATA / "imessage.state.json"
CHAT_DB = Path.home() / "Library" / "Messages" / "chat.db"

WATCHDOG_LABEL = "com.adept.ymir.watchdog"
DAEMON_LABEL = "com.adept.ymir"
WATCHDOG_PLIST = "~/Library/LaunchAgents/com.adept.ymir.watchdog.plist"

HEARTBEAT_STALE_S = 180.0
LOG_TAIL_LINES = 200
DEFAULT_EVERY_HOURS = 0.5
DEFAULT_FREE_GB_MIN = 5.0
DEFAULT_COOLDOWN_HOURS = 6.0
# thresholds
TASK_FAIL_THRESHOLD = 3          # >= this many new failures since last check -> alert
LOG_ERROR_THRESHOLD = 8          # >= this many error lines in the tail -> alert
USAGE_NEAR_CAP_FRAC = 0.90       # today's total >= 90% of cap -> informational note
SCHEDULE_STALE_HOURS = 26.0      # newest job last-run older than this -> note
# watchdog runs every 300s; 9 missed intervals is dead, not sleeping — generous
# enough that a laptop wake doesn't false-alarm before the watchdog's next run.
WATCHDOG_STALE_S = 2700.0

# Outage awareness: job failures whose errors look like THESE, while a direct
# probe agrees the network is down, are one story ("the internet is out"), not
# N separate "scheduler trouble" stories.
NET_FAIL_WINDOW_S = 7200.0  # only failures this recent count toward "all net"
_NET_ERR_RE = re.compile(
    r"(nodename nor servname|Failed to resolve|Name or service not known"
    r"|Temporary failure in name resolution|getaddrinfo|gaierror"
    r"|Connection(Error| refused| reset| aborted)|Network is unreachable"
    r"|Read timed out|timed out|TimeoutError|TransportError"
    # the scheduler's own wait_for kill ("timeout after 1200s") — a job hung
    # on a dead socket is cancelled by the scheduler, not by a socket error
    r"|timeout after \d+s)",
    re.I,
)


# Raw-IP dial targets on INDEPENDENT providers (Cloudflare, Google): a firewall
# or DNS filter that blocks one of them must not read as "the internet is out",
# especially now that a declared outage is sticky until a probe sees green.
# Timeouts are short so the worst case (every target dead) stays a few seconds,
# well inside the scheduler's job timeout budget.
_NET_PROBE_TARGETS = (("1.1.1.1", 443), ("8.8.8.8", 443))
_NET_PROBE_TIMEOUT_S = 3.0


def _net_down() -> bool:
    """True when the network is genuinely unreachable from here: EVERY raw-IP
    dial (no DNS involved) must fail to count as offline — any one target
    answering plus a DNS resolve counts as online."""
    for target in _NET_PROBE_TARGETS:
        try:
            socket.create_connection(target, timeout=_NET_PROBE_TIMEOUT_S).close()
            break  # one reachable target proves the wire is up
        except OSError:
            continue
    else:
        return True  # all targets unreachable
    try:
        socket.getaddrinfo("apple.com", 443)
    except OSError:
        return True
    return False
# scheduler loop: tick is stamped at the top of each pass, and a single job may
# legitimately block the pass for up to JOB_TIMEOUT_S — stale means beyond that.
SCHED_TICK_STALE_S = 1500.0      # JOB_TIMEOUT_S (1200) + slack
RSS_ALERT_MB = 1500.0            # daemon RSS above this suggests a leak
FD_ALERT_FRAC = 0.85             # open fds above this fraction of the soft limit
FD_ALERT_ABS = 8192              # fallback when the soft limit is unknowable
WARN_ESCALATE_THRESHOLD = 3      # new WARNINGs from a watched source before alerting
MAX_ERR_FINDINGS = 4             # cap error-source findings per run (no storming)

# a line in ymir.log written at ERROR/CRITICAL ("2026-07-27 10:00:00,123 E ymir.x | ...")
_LOG_ERR_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \S+ [EC] ")


# --------------------------------------------------------------------------- #
# a single check's outcome
# --------------------------------------------------------------------------- #

@dataclass
class Finding:
    key: str            # stable id used for debounce ("tasks", "disk", ...)
    label: str          # short human name for the status card
    ok: bool            # True == green
    detail: str = ""    # one-line human explanation (shown either way)
    alert: str = ""     # the text to text the user when this is a *new* problem
    meta: dict = field(default_factory=dict)  # per-check bookkeeping carried in state


def _crashed(key: str, label: str, exc: Exception) -> Finding:
    """GAP-A discipline: a check that blows up is a LOUD unknown, never green.

    Before this, every check wrapped its own failure in Finding(ok=True), so a
    permanently-broken check was indistinguishable from a passing one.
    """
    _log.exception("selfmonitor: %s check crashed", key)
    return Finding(
        key, label, False,
        f"CHECK CRASHED: {type(exc).__name__}: {log.scrub(str(exc))[:160]}",
        alert=(
            f"⚠️ Ymir self-check: the {label} check itself crashed "
            f"({type(exc).__name__}). Its status is UNKNOWN, not healthy. "
            "See data/ymir.log."
        ),
    )


# --------------------------------------------------------------------------- #
# debounce state
# --------------------------------------------------------------------------- #

def _load_state() -> dict:
    try:
        raw = json.loads(STATE.read_text())
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _save_state(state: dict) -> None:
    try:
        write_json_atomic(STATE, state, indent=1)
    except OSError:
        _log.exception("could not persist selfmonitor state")


# --------------------------------------------------------------------------- #
# undelivered-alert marker
#
# When a page cannot be delivered, the alert text is gone and nothing in the
# state file records that a problem was ever found (recording it there is the
# bug this file used to have). The only evidence left is on disk. This marker
# is that evidence: it says "Ymir found a problem, tried to text about it, and
# could not", so an external watchdog can see the failed page from outside the
# process. It sits next to the state file, which in production is
# data/.selfmonitor-undelivered.json, and is deleted the moment a run has
# nothing outstanding.
# --------------------------------------------------------------------------- #

UNDELIVERED_NAME = ".selfmonitor-undelivered.json"


def _undelivered_path() -> Path:
    # Derived from STATE rather than DATA so it always lands beside the state
    # file it belongs to.
    return STATE.with_name(UNDELIVERED_NAME)


def _note_undelivered(messages: list[str], reason: str) -> None:
    """Record that an alert was raised and never reached him. Never raises."""
    try:
        write_json_atomic(_undelivered_path(), {
            "ts": time.time(),
            "reason": reason,
            "count": len(messages),
            "first_line": log.scrub(messages[0])[:200] if messages else "",
        }, indent=1)
    except OSError:
        _log.exception("could not write the undelivered-alert marker")


def _clear_undelivered() -> None:
    """Drop the marker once a run has nothing outstanding. Never raises."""
    try:
        _undelivered_path().unlink()
    except FileNotFoundError:
        pass
    except OSError:
        _log.exception("could not clear the undelivered-alert marker")


# --------------------------------------------------------------------------- #
# proof that the page went out
#
# `ctx.notify` returning normally is NOT evidence of a send. It resolves a
# chat_id to a transport and returns None when there is nothing to resolve to:
# `cfg.imessage.enabled` false, the transport absent from the registry, or a
# `web:` id whose transport failed to import (main.py catches that ImportError
# and keeps going). Nothing raises on any of those paths. Reading the absence of
# an exception as a delivery is the 205-logged-zero-delivered bug wearing a
# different hat, so this module asks for positive evidence instead.
#
# The evidence is the audit row the sender itself writes. Every text send lands
# in `imessage.send_text_result`, which appends action "imessage.send_text" with
# result "ok" only after osascript returned 0. A row for this chat, newer than
# the newest row that existed before the call, is proof a send actually ran.
#
# What this does NOT prove, said plainly rather than left to be assumed:
#   * That the message reached his phone. osascript accepting it is the
#     strongest signal available inside this process; only the end-to-end
#     canary closes that last gap.
#   * It is not immune to a coincidence: another send to the SAME chat,
#     completing inside the one-await window, would satisfy the check.
#   * `audit_emit` is best-effort, so a dropped audit write makes a genuinely
#     delivered page read as unconfirmed. That error direction is the safe one.
#     It costs a repeat page on the next run and never buys silence.
# --------------------------------------------------------------------------- #

SEND_ACTION = "imessage.send_text"
SEND_OK = "ok"          # imessage.SEND_OK; the audit result for a send that ran
AUDIT_SCAN_ROWS = 25    # newest-first scan depth; the loop stops at the cursor


def _audit_send_cursor() -> int | None:
    """Newest audit id for a text send, or None when the ledger is unreadable.

    None is deliberately distinct from 0. No rows at all is a legitimate
    starting point; a ledger that cannot be read means the next check has
    nothing to compare against and must not claim a delivery.
    """
    try:
        rows = audit_mod.get_audit().read(action=SEND_ACTION, limit=1)
    except Exception:  # noqa: BLE001: an unreadable ledger is an answer here
        _log.exception("selfmonitor: could not read the audit log before the page")
        return None
    if not rows:
        return 0
    try:
        return int(rows[0].get("id") or 0)
    except (TypeError, ValueError):
        return None


def _audit_confirms_send(target: str, cursor: int | None) -> tuple[bool, str]:
    """(confirmed, why-not) for a send to `target` appended after `cursor`."""
    if cursor is None:
        return False, "the audit log could not be read before the send"
    try:
        rows = audit_mod.get_audit().read(action=SEND_ACTION, limit=AUDIT_SCAN_ROWS)
    except Exception:  # noqa: BLE001
        _log.exception("selfmonitor: could not read the audit log after the page")
        return False, "the audit log could not be read after the send"
    for row in rows:                      # newest first
        try:
            row_id = int(row.get("id") or 0)
        except (TypeError, ValueError):
            continue
        if row_id <= cursor:
            break                         # everything older was there already
        if str(row.get("target") or "") != target:
            continue
        if str(row.get("result") or "") == SEND_OK:
            return True, ""
    return False, (
        "ctx.notify returned without any send reaching the audit log, so "
        "nothing went out (the iMessage transport is disabled or absent)"
    )


# --------------------------------------------------------------------------- #
# the checks — pure/blocking helpers, called via run_sync where they touch disk
# --------------------------------------------------------------------------- #

def _find_claude() -> str:
    """Locate the claude CLI even when PATH is minimal (launchd).

    Same lookup order as brain._find_claude so a self-check agrees with what
    the real device/chat path would find.
    """
    exe = shutil.which("claude")
    if exe:
        return exe
    for cand in (
        os.path.expanduser("~/.local/bin/claude"),
        "/opt/homebrew/bin/claude",
        "/usr/local/bin/claude",
    ):
        if os.path.exists(cand):
            return cand
    return ""


def _disk_usages() -> list[tuple[str, float]]:
    """(label, free GB) for each DISTINCT volume behind /, data/ and work/.

    The old check looked at / only — a full data/ or work/ volume (external
    drive, separate APFS container) was invisible.
    """
    out: list[tuple[str, float]] = []
    seen: set[int] = set()
    for label, p in (("/", Path("/")), ("data/", DATA), ("work/", WORK)):
        try:
            dev = p.stat().st_dev
            if dev in seen:
                continue
            seen.add(dev)
            out.append((label, shutil.disk_usage(p).free / 1e9))
        except OSError:
            continue
    return out


def _heartbeat_age() -> float | None:
    """Seconds since ROOT/.heartbeat was last touched, or None if absent."""
    try:
        return time.time() - HEARTBEAT.stat().st_mtime
    except OSError:
        return None


def _logdir_writable() -> bool:
    try:
        return os.access(str(DATA), os.W_OK)
    except OSError:
        return False


def _scan_log_errors(lines: int = LOG_TAIL_LINES) -> tuple[int, str]:
    """(count, most-recent-error-line) over the last `lines` of ymir.log.

    ymir.log renders levels as a single char ("... E ymir.x | msg"), so the
    old literal-"ERROR" match missed almost every real error line.
    """
    try:
        with open(LOGFILE, "r", errors="replace") as f:
            tail = f.readlines()[-lines:]
    except OSError:
        return 0, ""
    hits = [
        ln.rstrip() for ln in tail
        if _LOG_ERR_RE.match(ln) or "Traceback" in ln or "ERROR" in ln
    ]
    return len(hits), (hits[-1] if hits else "")


def _schedule_newest_run() -> float | None:
    """Newest last-run epoch across all scheduler jobs, or None if unknown."""
    try:
        raw = json.loads(SCHEDULE.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict) or not raw:
        return None
    vals = [v for v in raw.values() if isinstance(v, (int, float))]
    return max(vals) if vals else None


def _watchdog_stamp_age() -> float | None:
    """Seconds since the watchdog last completed a run, or None if no stamp.

    watchdog.sh writes an epoch to data/.watchdog-liveness at the end of EVERY
    run (healthy or not). This is the daemon's half of the mutual dead-man's
    switch: the watchdog watches our heartbeat, we watch its stamp.
    """
    try:
        raw = WATCHDOG_STAMP.read_text().strip()
        ts = float(raw)
    except (OSError, ValueError):
        # fall back to mtime if the content is garbled but the file exists
        try:
            ts = WATCHDOG_STAMP.stat().st_mtime
        except OSError:
            return None
    return max(0.0, time.time() - ts)


def _launchctl_loaded(label: str) -> bool | None:
    """True/False if launchctl says the job is loaded; None if undeterminable.

    Read-only introspection (`launchctl print`), never mutates job state.
    """
    try:
        r = subprocess.run(
            ["/bin/launchctl", "print", f"gui/{os.getuid()}/{label}"],
            capture_output=True, timeout=10,
        )
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return None


def _ymir_instance_count() -> int:
    """How many `python … -m ymir.main` processes exist (caffeinate excluded).

    Two live instances double-poll chat.db, double-fire scheduler jobs and
    double-text the user — worth an immediate alert.
    """
    r = subprocess.run(
        ["/bin/ps", "-axo", "command"], capture_output=True, text=True, timeout=10,
    )
    if r.returncode != 0:
        raise RuntimeError(f"ps failed rc={r.returncode}")
    n = 0
    for ln in r.stdout.splitlines():
        if "ymir.main" in ln and "python" in ln and "caffeinate" not in ln:
            n += 1
    return n


def _proc_stats() -> dict:
    """Own RSS (MB) + open fd count vs the soft limit — stdlib + /bin/ps only.

    psutil is deliberately NOT a dependency; `ps -o rss=` and /dev/fd give us
    everything this check needs on macOS.
    """
    pid = os.getpid()
    rss_mb = 0.0
    r = subprocess.run(
        ["/bin/ps", "-o", "rss=", "-p", str(pid)],
        capture_output=True, text=True, timeout=10,
    )
    if r.returncode == 0:
        try:
            rss_mb = int(r.stdout.strip() or 0) / 1024.0
        except ValueError:
            pass
    try:
        fds = len(os.listdir("/dev/fd"))
    except OSError:
        fds = -1
    fd_limit = 0
    try:
        import resource
        soft, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
        if 0 < soft < 10**7:
            fd_limit = int(soft)
    except (ImportError, OSError, ValueError):
        pass
    return {"rss_mb": rss_mb, "fds": fds, "fd_limit": fd_limit}


def _chatdb_readable() -> bool:
    """FDA canary from INSIDE the daemon process — the exact TCC client that
    the iMessage poll loop runs as. Read-only open, no locks taken."""
    con = sqlite3.connect(f"file:{CHAT_DB}?mode=ro", uri=True, timeout=5)
    try:
        con.execute("SELECT count(*) FROM sqlite_master")
    finally:
        con.close()
    return True


def _imsg_state_age_h() -> float | None:
    """Hours since the poll loop last persisted progress, or None if never."""
    try:
        return (time.time() - IMSG_STATE.stat().st_mtime) / 3600.0
    except OSError:
        return None


def _backup_locations() -> tuple[Path, Path]:
    """(icloud base, backup dir) — reuse icloud_sync's constants when possible
    so this check can never drift from where backups actually land."""
    try:
        from ..icloud_sync import BACKUP_DIR, ICLOUD_BASE  # type: ignore
        return ICLOUD_BASE, BACKUP_DIR
    except Exception:  # noqa: BLE001 — fall back to the documented layout
        base = Path.home() / "Library" / "Mobile Documents" / "com~apple~CloudDocs"
        return base, base / "Ymir" / "backup"


def _backup_age_h() -> tuple[float | None, str]:
    """(age hours of the newest backup artifact, note). age None == no backup."""
    base, bdir = _backup_locations()
    if not base.exists():
        return None, "icloud_unavailable"
    newest = 0.0
    for name in ("manifest.json", "memory.db"):
        try:
            newest = max(newest, (bdir / name).stat().st_mtime)
        except OSError:
            continue
    if not newest:
        return None, "never"
    return (time.time() - newest) / 3600.0, ""


# --------------------------------------------------------------------------- #
# INTEGRITY SEAM — feat/integrity lands ymir/integrity.py on another branch.
# --------------------------------------------------------------------------- #

async def _integrity_finding(ctx: Context) -> Finding:
    """Consume ymir.integrity DEFENSIVELY.

    ============================ SEAM (feat/integrity) ========================
    The integrity branch owns ymir/integrity.py (baseline/verify of plugin
    files, config.json, launchd plists, git drift, memory.db PRAGMA check).
    This function is the only coupling point. Contract, loosest-first:

      * module absent            -> quiet green (this branch must run standalone)
      * module present, exposes one of `selfmonitor_status()` / `summary()` /
        `verify()` (sync or async) -> call it; interpret a dict with keys
        {"ok": bool, "detail": str, "alert": str} (all optional, extras
        ignored) or an object with .ok/.detail attributes
      * module present, no known entrypoint -> quiet green with a note
      * entrypoint CRASHES       -> loud red (GAP-A discipline)
    ===========================================================================
    """
    try:
        from .. import integrity  # type: ignore
    except Exception:  # noqa: BLE001 — absence is expected until the merge
        return Finding("integrity", "Integrity", True,
                       "integrity module not installed (feat/integrity pending)")

    fn = None
    for name in ("selfmonitor_status", "summary", "verify"):
        cand = getattr(integrity, name, None)
        if callable(cand):
            fn = cand
            break
    if fn is None:
        return Finding("integrity", "Integrity", True,
                       "integrity module present but exposes no known status API")
    try:
        # The real verify() is sync and slow (hashes the plugin tree, runs
        # git subprocesses, sqlite PRAGMA); push sync entrypoints to a thread
        # so the check never stalls the event loop.
        res = fn() if inspect.iscoroutinefunction(fn) else await asyncio.to_thread(fn)
        if hasattr(res, "__await__"):
            res = await res
    except Exception as e:  # noqa: BLE001
        return _crashed("integrity", "Integrity", e)

    ok, detail, alert = True, "integrity check ran", ""
    silence_alert = False  # set when the state is red-but-not-page-worthy
    if isinstance(res, dict):
        ok = bool(res.get("ok", True))
        detail = log.scrub(str(res.get("detail") or res.get("summary") or detail))[:200]
        alert = log.scrub(str(res.get("alert") or ""))[:300]
    elif res is not None:
        ok = bool(getattr(res, "ok", True))
        # Prefer the report's own rendering over repr(): ymir.integrity exposes
        # summary() (one line) and alert_text() (page-worthy findings only, ""
        # when nothing is). Fall back to .detail/str for a foreign shape.
        summarize = getattr(res, "summary", None)
        detail = log.scrub(
            summarize() if callable(summarize) else str(getattr(res, "detail", res))
        )[:200]
        alert_text = getattr(res, "alert_text", None)
        if callable(alert_text):
            alert = log.scrub(alert_text() or "")[:300]
        # "No baseline recorded" means tamper detection is NOT ARMED — an
        # expected state until the owner deliberately runs baseline(). Show it
        # red on the status card so it can't be forgotten, but never page for
        # it: it recurs every run and the owner cannot fix it by being told
        # twice. Any OTHER finding (a modified plugin, a drifted plist) pages
        # normally.
        kinds = {getattr(f, "kind", "") for f in getattr(res, "findings", []) or []}
        if kinds == {"no_baseline"}:
            alert, silence_alert = "", True
            detail = ("tamper detection NOT ARMED. No baseline recorded. Run "
                      "ymir.integrity.baseline(reason=\"initial\")")
    if not ok and not alert and not silence_alert:
        alert = f"⚠️ Ymir self-check: the integrity check failed. {detail}"
    return Finding("integrity", "Integrity", ok, detail, alert)


# --------------------------------------------------------------------------- #
# GAP-D escalation: surface the error ledger (failures that used to die in
# the log — iMessage sends, poll loop, scheduler jobs, plugin startup, agents)
# --------------------------------------------------------------------------- #

def _error_findings(state: dict) -> list[Finding]:
    """Turn new log.error_ledger() activity into debounced findings.

    Delta-based: state["sentry_seen"][logger] remembers the counters we've
    already accounted for, so each error is escalated at most once. A source
    that was alerted and has since gone quiet gets a green finding so
    _reconcile can send its one "recovered" note.
    """
    try:
        ledger = log.error_ledger()
    except Exception as e:  # noqa: BLE001
        return [_crashed("errledger", "Runtime errors", e)]

    seen: dict = state.setdefault("sentry_seen", {})
    reds: list[tuple[int, Finding]] = []
    for name, entry in ledger.items():
        prev = seen.get(name, {})
        prev_e, prev_w = int(prev.get("errors", 0)), int(prev.get("warnings", 0))
        cur_e, cur_w = int(entry.get("errors", 0)), int(entry.get("warnings", 0))
        # process restarted -> ledger reset -> counters shrank: take current as new
        new_e = cur_e - prev_e if cur_e >= prev_e else cur_e
        new_w = cur_w - prev_w if cur_w >= prev_w else cur_w
        seen[name] = {"errors": cur_e, "warnings": cur_w}
        if new_e >= 1 or new_w >= WARN_ESCALATE_THRESHOLD:
            short = name.removeprefix("ymir.")
            last = log.scrub(str(entry.get("last_msg", "")))[:160]
            parts = []
            if new_e:
                parts.append(f"{new_e} error(s)")
            if new_w:
                parts.append(f"{new_w} warning(s)")
            what = " + ".join(parts)
            f = Finding(
                f"err:{short}", f"Errors: {short}", False,
                f"{what} since last check: {last}",
                alert=(
                    f"⚠️ Ymir self-check: {what} from {short} in the last window. "
                    f"Latest: {last}"
                ),
            )
            reds.append((new_e * 1000 + new_w, f))

    reds.sort(key=lambda t: -t[0])
    out = [f for _, f in reds[:MAX_ERR_FINDINGS]]
    if len(reds) > MAX_ERR_FINDINGS:
        rest = reds[MAX_ERR_FINDINGS:]
        names = ", ".join(f.key.removeprefix("err:") for _, f in rest[:6])
        out.append(Finding(
            "err:more", "Errors: other sources", False,
            f"{len(rest)} more error source(s): {names}",
            alert=(
                f"⚠️ Ymir self-check: errors from {len(rest)} more source(s) "
                f"({names}). See data/ymir.log."
            ),
        ))

    # recovery: previously-alerted error sources that are quiet now go green so
    # _reconcile can emit its one "recovered" note and clear the marker.
    red_keys = {f.key for f in out}
    for key, entry in state.get("checks", {}).items():
        if key.startswith("err:") and entry.get("alerted_at") and key not in red_keys:
            short = key.removeprefix("err:")
            out.append(Finding(key, f"Errors: {short}", True,
                               "no new errors in the last window"))
    return out


# --------------------------------------------------------------------------- #
# gather — build a Finding per check, best-effort throughout
# --------------------------------------------------------------------------- #

async def _gather(ctx: Context, state: dict) -> list[Finding]:
    run = ctx.tasks.run_sync
    cfg = _cfg(ctx)
    prev = state.get("checks", {})
    now = time.time()
    findings: list[Finding] = []

    def _add(f: Finding) -> None:
        findings.append(f)

    # 1) TASK FAILURE RATE ---------------------------------------------------
    try:
        recs = ctx.tasks.list(limit=100)
        bad = [r for r in recs if r.get("state") in ("failed", "timeout")]
        total_bad = len(bad)
        seen_before = int(prev.get("tasks", {}).get("bad_count", 0))
        # New failures since the last check. If history rolled (count shrank),
        # treat the whole current batch as the delta rather than going negative.
        delta = total_bad - seen_before if total_bad >= seen_before else total_bad
        names = ", ".join(
            dict.fromkeys(r.get("name", "?") for r in bad[:6])
        )  # de-dup, keep order
        ok = delta < TASK_FAIL_THRESHOLD
        detail = (
            f"{delta} new failed/timeout task(s) since last check"
            f"{f' ({names})' if names and not ok else ''}"
            if delta
            else "no recent task failures"
        )
        alert = ""
        if not ok:
            alert = (
                f"⚠️ Ymir self-check: {delta} tasks failed in the last window"
                f"{f' ({names})' if names else ''}. Worth a look."
            )
        _add(Finding("tasks", "Task failures", ok, detail, alert,
                     meta={"bad_count": total_bad}))
    except Exception as e:  # noqa: BLE001
        _add(_crashed("tasks", "Task failures", e))

    # 2) BRAIN REACHABILITY --------------------------------------------------
    try:
        if getattr(ctx.brain, "cc", False):
            exe = await run(_find_claude)
            ok = bool(exe)
            detail = f"claude CLI at {exe}" if ok else "claude CLI NOT found on PATH"
            alert = "" if ok else (
                "⚠️ Ymir self-check: my brain (claude CLI) isn't reachable. "
                "Device tasks and chat will fail until it's back on PATH."
            )
            _add(Finding("brain", "Brain (claude CLI)", ok, detail, alert))
        else:
            _add(Finding("brain", "Brain (API backend)", True, "API backend, CLI check skipped"))
    except Exception as e:  # noqa: BLE001
        _add(_crashed("brain", "Brain (claude CLI)", e))

    # 3) DISK SPACE (every distinct volume behind /, data/, work/) -----------
    try:
        vols = await run(_disk_usages)
        floor = cfg["free_gb_min"]
        low = [(lbl, gb) for lbl, gb in vols if gb < floor]
        ok = not low and bool(vols)
        detail = ", ".join(f"{lbl} {gb:.1f} GB free" for lbl, gb in vols) or "no volumes visible"
        detail += f" (floor {floor:.0f} GB)"
        alert = "" if ok else (
            "⚠️ Ymir self-check: disk is low. "
            + "; ".join(f"{gb:.1f} GB free on {lbl}" for lbl, gb in low)
            + f" (below the {floor:.0f} GB floor). Downloads/rips may start failing."
            if low else
            "⚠️ Ymir self-check: couldn't stat any volume. The disk check is blind."
        )
        _add(Finding("disk", "Disk space", ok, detail, alert))
    except Exception as e:  # noqa: BLE001
        _add(_crashed("disk", "Disk space", e))

    # 4) HEARTBEAT + log dir writable ---------------------------------------
    try:
        age = await run(_heartbeat_age)
        writable = await run(_logdir_writable)
        if age is None:
            hb_ok = False
            hb_detail = ".heartbeat missing"
        else:
            hb_ok = age <= HEARTBEAT_STALE_S
            hb_detail = f"heartbeat {age:.0f}s old"
        ok = hb_ok and writable
        detail = hb_detail + ("" if writable else "; data dir NOT writable")
        alert = ""
        if not writable:
            alert = (
                "⚠️ Ymir self-check: my data directory isn't writable. "
                "I can't save state, usage or logs."
            )
        elif age is None:
            alert = "⚠️ Ymir self-check: heartbeat file is missing. The main loop may have wedged."
        elif not hb_ok:
            # A stale-but-present beat while THIS job is running means the
            # heartbeat coroutine died or the event loop is starved — a real
            # problem that used to render red with an empty (silent) alert.
            alert = (
                f"⚠️ Ymir self-check: heartbeat is {age:.0f}s old while I'm "
                "still running. The heartbeat task died or the event loop "
                "starved. The watchdog should restart me shortly."
            )
        _add(Finding("heartbeat", "Heartbeat / data dir", ok, detail, alert))
    except Exception as e:  # noqa: BLE001
        _add(_crashed("heartbeat", "Heartbeat / data dir", e))

    # 5) TOKEN USAGE / COST (informational) ---------------------------------
    try:
        usage = getattr(ctx.brain, "usage", None)
        if usage is not None:
            t = usage.today()
            total = t.get("total", 0)
            cap = t.get("cap", 0) or 0
            cost = t.get("est_cost_usd", 0.0)
            near = cap > 0 and total >= cap * USAGE_NEAR_CAP_FRAC
            detail = (
                f"{total:,} tokens today"
                + (f" / {cap:,} cap" if cap else " (no cap)")
                + f", ~${cost:.2f}"
            )
            ok = not near
            alert = "" if ok else (
                f"⚠️ Ymir self-check: token usage is at "
                f"{(total / cap * 100):.0f}% of today's cap ({total:,}/{cap:,}). "
                "I may start refusing work soon."
            )
            _add(Finding("usage", "Token usage", ok, detail, alert))
        else:
            _add(Finding("usage", "Token usage", True, "usage tracking unavailable"))
    except Exception as e:  # noqa: BLE001
        _add(_crashed("usage", "Token usage", e))

    # 6) SCHEDULER LIVENESS (loop tick + per-job failures + staleness) -------
    try:
        sch = ctx.scheduler
        tick = float(getattr(sch, "last_tick", 0.0) or 0.0)
        failures = dict(getattr(sch, "job_failures", {}) or {})
        total_fail = sum(int(e.get("count", 0)) for e in failures.values())
        seen_fail = int(prev.get("scheduler", {}).get("fail_count", 0))
        new_fail = total_fail - seen_fail if total_fail >= seen_fail else total_fail

        problems: list[str] = []
        if tick:
            tick_age = now - tick
            if tick_age > SCHED_TICK_STALE_S:
                problems.append(f"loop hasn't ticked in {tick_age / 60:.0f}m")
            tick_note = f"loop tick {tick_age:.0f}s ago"
        else:
            tick_note = "loop not started yet"
        # Outage-aware: when every recently-failing job died on a network
        # error AND a direct probe agrees the network is down, report ONE
        # offline story (finding below) instead of per-job trouble. A declared
        # outage is STICKY (carried in state via the finding's meta): failing
        # jobs retry on their own cadence, far slower than this check's, so a
        # pass with no NEW failures says nothing about the network — red holds
        # until a fresh probe actually sees it back, and only that flip emits
        # the one "recovered" note.
        net_offline = False
        was_offline = bool(prev.get("offline", {}).get("down"))
        if was_offline:
            net_offline = bool(await run(_net_down))
        if new_fail and not net_offline:
            recent = [
                e for e in failures.values()
                if float(e.get("last_ts", 0.0) or 0.0) > now - NET_FAIL_WINDOW_S
            ]
            all_net = bool(recent) and all(
                _NET_ERR_RE.search(str(e.get("last_error", ""))) for e in recent
            )
            if all_net and not was_offline:  # was_offline already probed above
                net_offline = bool(await run(_net_down))
            if not net_offline:
                worst = sorted(failures.items(), key=lambda kv: -kv[1].get("last_ts", 0))[:3]
                names = ", ".join(
                    f"{n} ({log.scrub(str(e.get('last_error', '')))[:80]})" for n, e in worst
                )
                problems.append(f"{new_fail} job failure(s): {names}")
        newest = await run(_schedule_newest_run)
        if newest is not None:
            age_h = (now - newest) / 3600.0
            if age_h > SCHEDULE_STALE_HOURS:
                problems.append(f"newest job ran {age_h:.0f}h ago")
            stale_note = f"newest job ran {age_h:.1f}h ago"
        else:
            stale_note = "no schedule state yet"

        ok = not problems
        detail = f"{tick_note}; {stale_note}" + (
            f"; {new_fail} new job failure(s)" if new_fail else ""
        )
        alert = "" if ok else (
            "⚠️ Ymir self-check: scheduler trouble. " + "; ".join(problems)
            + ". Background jobs may not be firing."
        )
        _add(Finding("scheduler", "Scheduler", ok, detail, alert,
                     meta={"fail_count": total_fail}))
        if not net_offline:
            off_alert = ""
        elif new_fail:
            off_alert = (
                f"📵 Ymir self-check: the network looks down. All {new_fail} background"
                " job failure(s) were network errors, and a direct probe failed"
                " too. Holding routine alerts. I'll send one note when it's back."
            )
        else:  # sticky pass (cooldown re-alert): no new failures to cite
            off_alert = (
                "📵 Ymir self-check: the network is still down. The direct probe"
                " keeps failing. Holding routine alerts. I'll send one note when"
                " it's back."
            )
        _add(Finding(
            "offline", "Network",
            not net_offline,
            "unreachable, holding routine alerts" if net_offline else "reachable",
            off_alert,
            meta={"down": net_offline},
        ))
    except Exception as e:  # noqa: BLE001
        _add(_crashed("scheduler", "Scheduler", e))

    # 7) LOG ERROR SPIKE -----------------------------------------------------
    try:
        count, last = await run(_scan_log_errors)
        ok = count < LOG_ERROR_THRESHOLD
        detail = f"{count} error line(s) in last {LOG_TAIL_LINES} log lines"
        alert = "" if ok else (
            f"⚠️ Ymir self-check: {count} errors in the recent log tail. "
            f"Latest: {log.scrub(last)[-160:]}"
        )
        _add(Finding("logerrors", "Log errors", ok, detail, alert))
    except Exception as e:  # noqa: BLE001
        _add(_crashed("logerrors", "Log errors", e))

    # 8) WATCHDOG LIVENESS (dead-man's switch, daemon side) ------------------
    try:
        stamp_age = await run(_watchdog_stamp_age)
        loaded = await run(_launchctl_loaded, WATCHDOG_LABEL)
        problems = []
        if loaded is False:
            problems.append(f"launchd job {WATCHDOG_LABEL} is NOT loaded")
        if stamp_age is None:
            problems.append("no liveness stamp yet (watchdog has never completed a run)")
        elif stamp_age > WATCHDOG_STALE_S:
            problems.append(f"liveness stamp is {stamp_age / 60:.0f}m old (runs every 5m)")
        ok = not problems
        detail = (
            f"stamp {stamp_age:.0f}s old" if stamp_age is not None else "stamp missing"
        ) + (
            "; job loaded" if loaded else
            ("; job NOT loaded" if loaded is False else "; launchctl unavailable")
        )
        alert = "" if ok else (
            "⚠️ Ymir self-check: the WATCHDOG looks dead. "
            + "; ".join(problems)
            + ". Nothing will auto-restart me if I hang. Fix: launchctl "
            f"bootstrap gui/$(id -u) {WATCHDOG_PLIST}"
        )
        _add(Finding("watchdog", "Watchdog", ok, detail, alert))
    except Exception as e:  # noqa: BLE001
        _add(_crashed("watchdog", "Watchdog", e))

    # 9) SECOND INSTANCE -----------------------------------------------------
    try:
        n = await run(_ymir_instance_count)
        ok = n <= 1
        detail = f"{n} ymir.main process(es)" + ("" if n else " (not visible from here)")
        alert = "" if ok else (
            f"⚠️ Ymir self-check: {n} Ymir instances are running at once. "
            "Double replies, double scheduler fires. Kill the extra: "
            "launchctl kickstart -k gui/$(id -u)/" + DAEMON_LABEL
            + " after boot-outing any stray copy."
        )
        _add(Finding("instances", "Single instance", ok, detail, alert))
    except Exception as e:  # noqa: BLE001
        _add(_crashed("instances", "Single instance", e))

    # 10) PROCESS HEALTH (RSS + fds; stdlib/ps — psutil is not a dependency) --
    try:
        st = await run(_proc_stats)
        rss, fds, lim = st["rss_mb"], st["fds"], st["fd_limit"]
        problems = []
        if rss > RSS_ALERT_MB:
            problems.append(f"RSS {rss:.0f} MB (> {RSS_ALERT_MB:.0f} MB)")
        if fds >= 0:
            fd_cap = lim * FD_ALERT_FRAC if lim else FD_ALERT_ABS
            if fds > fd_cap:
                problems.append(f"{fds} open fds (limit {lim or 'unknown'})")
        ok = not problems
        detail = f"RSS {rss:.0f} MB, {fds if fds >= 0 else '?'} fds" + (
            f" / {lim} limit" if lim else ""
        )
        alert = "" if ok else (
            "⚠️ Ymir self-check: my process looks unhealthy. " + "; ".join(problems)
            + ". Likely a leak. A restart clears it, the cause still needs a look."
        )
        _add(Finding("proc", "Process health", ok, detail, alert))
    except Exception as e:  # noqa: BLE001
        _add(_crashed("proc", "Process health", e))

    # 11) IMESSAGE POLL PATH (FDA canary from this exact process) ------------
    try:
        if getattr(ctx.config.imessage, "enabled", False):
            try:
                await run(_chatdb_readable)
                readable = True
            except Exception:  # noqa: BLE001 — unreadable IS the finding
                readable = False
            state_age = await run(_imsg_state_age_h)
            ok = readable
            detail = ("chat.db readable" if readable else "chat.db NOT readable") + (
                f"; last message processed {state_age:.1f}h ago"
                if state_age is not None else "; no poll state yet"
            )
            alert = "" if ok else (
                "⚠️ Ymir self-check: I can't read chat.db from my own process. "
                "iMessage is effectively DOWN. If you upgraded python, re-grant "
                "Full Disk Access to .venv/bin/python (System Settings > Privacy "
                "& Security). Restarting won't fix this."
            )
            _add(Finding("imsg", "iMessage poll path", ok, detail, alert))
        else:
            _add(Finding("imsg", "iMessage poll path", True, "iMessage disabled"))
    except Exception as e:  # noqa: BLE001
        _add(_crashed("imsg", "iMessage poll path", e))

    # 12) KERNEL / AGENTS (stuck agents == wedged supervisor) -----------------
    try:
        kernel = ctx.kernel
        if kernel is None:
            _add(Finding("agents", "Kernel / agents", True, "kernel not attached"))
        else:
            procs = kernel.list(limit=50) if callable(getattr(kernel, "list", None)) else []
            running = [p for p in procs if isinstance(p, dict) and p.get("state") == "running"]
            ceiling = float(getattr(kernel, "max_runtime_s", 600.0) or 600.0)
            stuck = [
                p for p in running
                if float(p.get("elapsed") or 0.0) > ceiling * 2
            ]
            ok = not stuck
            detail = f"{len(running)} running agent(s)"
            if stuck:
                names = ", ".join(str(p.get("name") or p.get("id") or "?") for p in stuck[:4])
                detail += f"; {len(stuck)} STUCK past 2x runtime ceiling ({names})"
            alert = "" if ok else (
                f"⚠️ Ymir self-check: {len(stuck)} agent(s) stuck past twice their "
                f"runtime ceiling ({names}). The kernel supervisor may have wedged. "
                "Kill them or restart me."
            )
            _add(Finding("agents", "Kernel / agents", ok, detail, alert))
    except Exception as e:  # noqa: BLE001
        _add(_crashed("agents", "Kernel / agents", e))

    # 13) BACKUP FRESHNESS ----------------------------------------------------
    try:
        ic_cfg = ctx.extras.get("icloud_sync", {}) or {}
        if not (isinstance(ic_cfg, dict) and ic_cfg.get("enabled", True)):
            _add(Finding("backup", "iCloud backup", True, "backups disabled in config"))
        else:
            try:
                every_h = float(ic_cfg.get("every_hours", 6)) if isinstance(ic_cfg, dict) else 6.0
            except (TypeError, ValueError):
                every_h = 6.0
            age_h, note = await run(_backup_age_h)
            stale_after = every_h * 2 + 2
            if note == "icloud_unavailable":
                _add(Finding("backup", "iCloud backup", True,
                             "iCloud Drive not available, backup layer is a no-op"))
            elif age_h is None:
                _add(Finding(
                    "backup", "iCloud backup", False,
                    "no backup has ever completed",
                    alert=(
                        "⚠️ Ymir self-check: the iCloud brain-backup has never "
                        "completed. memory.db has no off-machine copy."
                    ),
                ))
            else:
                ok = age_h <= stale_after
                detail = f"newest backup {age_h:.1f}h old (cadence {every_h:.0f}h)"
                alert = "" if ok else (
                    f"⚠️ Ymir self-check: iCloud backup is stale. Newest artifact "
                    f"is {age_h:.0f}h old against a {every_h:.0f}h cadence."
                )
                _add(Finding("backup", "iCloud backup", ok, detail, alert))
    except Exception as e:  # noqa: BLE001
        _add(_crashed("backup", "iCloud backup", e))

    # 14) INTEGRITY (seam — see _integrity_finding) ---------------------------
    try:
        _add(await _integrity_finding(ctx))
    except Exception as e:  # noqa: BLE001
        _add(_crashed("integrity", "Integrity", e))

    # 15) RUNTIME ERROR ESCALATION (GAP D — the ledger) ------------------------
    try:
        findings.extend(_error_findings(state))
    except Exception as e:  # noqa: BLE001
        _add(_crashed("errledger", "Runtime errors", e))

    return findings


# --------------------------------------------------------------------------- #
# debounce + recovery: decide what to actually text
# --------------------------------------------------------------------------- #

def _reconcile(findings: list[Finding], state: dict, cooldown_h: float, now: float) -> list[str]:
    """Update `state` in place, return the list of message lines to send.

    Per finding key, state stores {"alerted_at": epoch, ...per-check meta}.
    - A red finding fires an alert only if we haven't alerted within cooldown,
      and `alerted_at` is written only when an alert was actually raised. A red
      finding that carries no alert text is deliberately silent, so it must buy
      no silence for the next one under the same key.
    - A green finding that was previously alerted sends one "recovered" note
      and clears the alerted marker.
    - "err:*" keys (runtime-error bursts) hold their recovery note until the
      cooldown has fully lapsed — otherwise a flapping source could ping-pong
      alert/recovered texts every window. Worst case per source is one alert
      + one all-clear per cooldown period.
    """
    cooldown_s = cooldown_h * 3600.0
    checks = state.setdefault("checks", {})
    out: list[str] = []

    for f in findings:
        entry = checks.setdefault(f.key, {})
        # carry forward any per-check bookkeeping (e.g. task bad_count)
        if f.meta:
            entry.update(f.meta)

        if not f.ok:
            last = entry.get("alerted_at")
            if not last or (now - last) >= cooldown_s:
                if f.alert:
                    out.append(f.alert)
                    # The cooldown stamp goes with the page, and only with the
                    # page. _integrity_finding deliberately builds one red
                    # finding with no alert text (kinds == {"no_baseline"}),
                    # and stamping that one bought the full cooldown for a page
                    # nobody composed. The next run's REAL tamper alert landed
                    # on this same key and was suppressed on arrival. No
                    # undelivered marker was written either, because nothing
                    # had been raised, so the external watchdog that reads that
                    # marker reported no lost page while tamper detection sat
                    # mute. A finding that is not worth a page is not worth a
                    # cooldown.
                    entry["alerted_at"] = now
            # else: still broken but inside the cooldown, so stay quiet.
        else:
            if entry.get("alerted_at"):
                if f.key.startswith("err:") and (now - entry["alerted_at"]) < cooldown_s:
                    continue  # burst source: hold the all-clear (anti-flap)
                out.append(f"✅ {f.label} recovered: {f.detail}")
                entry["alerted_at"] = None

    state["last_run"] = now
    return out


# --------------------------------------------------------------------------- #
# status card (on-demand, ignores debounce)
# --------------------------------------------------------------------------- #

def _status_card(findings: list[Finding]) -> str:
    reds = [f for f in findings if not f.ok]
    header = (
        "🟢 Ymir self-check: all systems nominal."
        if not reds
        else f"🔴 Ymir self-check: {len(reds)} issue(s) found."
    )
    lines = [header, ""]
    for f in findings:
        dot = "🟢" if f.ok else "🔴"
        lines.append(f"{dot} {f.label}: {f.detail}")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# config
# --------------------------------------------------------------------------- #

def _cfg(ctx: Context) -> dict:
    c = ctx.extras.get("selfmonitor", {})
    c = c if isinstance(c, dict) else {}

    def _f(key, default):
        try:
            return float(c.get(key, default))
        except (TypeError, ValueError):
            return default

    return {
        "enabled": c.get("enabled", True),
        "every_hours": _f("every_hours", DEFAULT_EVERY_HOURS),
        "free_gb_min": _f("free_gb_min", DEFAULT_FREE_GB_MIN),
        "alert_cooldown_hours": _f("alert_cooldown_hours", DEFAULT_COOLDOWN_HOURS),
    }


# --------------------------------------------------------------------------- #
# plugin
# --------------------------------------------------------------------------- #

class SelfMonitorPlugin(Plugin):
    name = "selfmonitor"
    intents = ("health_self", "selfcheck", "diagnostics")
    description = (
        "Ymir's self-health check. On demand it returns a green/red status card."
        " Covers task failures, brain/claude CLI reachability, disk, heartbeat,"
        " token usage, scheduler, watchdog liveness, duplicate instances, process"
        " health, iMessage poll path, backups, log errors. Also runs on a timer"
        ' and texts you only when something is wrong ("is Ymir healthy",'
        ' "self diagnostics").'
    )
    timeout = 120.0

    def catalog_entries(self) -> list[dict]:
        # Advertise ONE line, under the name the deterministic gate in
        # `brain._ALIASES` already answers with. `health_self` and `diagnostics`
        # are pure aliases: handle() gathers the same findings and prints the
        # same status card for all three. Both stay in `intents` and stay
        # dispatchable, which is what keeps the gate's "selfcheck" answer and
        # any older phrasing working.
        return [{"intent": "selfcheck", "description": self.description}]

    async def handle(self, msg: Message, params: dict, ctx: Context) -> Reply:
        if not _cfg(ctx)["enabled"]:
            return Reply(text="Self-monitor is disabled in config (selfmonitor.enabled).")
        state = _load_state()
        findings = await _gather(ctx, state)
        return Reply(text=_status_card(findings))

    async def startup(self, ctx: Context) -> None:
        cfg = _cfg(ctx)
        if not cfg["enabled"]:
            _log.info("selfmonitor disabled, so self_check job not registered")
            return
        if ctx.scheduler is None:
            _log.info("selfmonitor: no scheduler, so self_check job not registered")
            return

        async def _job() -> None:
            await self._run_check(ctx)

        ctx.scheduler.register("self_check", _job, every_hours=cfg["every_hours"])
        _log.info("selfmonitor self_check registered %s", log.kv(every_hours=cfg["every_hours"]))

    async def _run_check(self, ctx: Context) -> None:
        """One scheduled self-check: gather, debounce, text on real problems.

        No alerting decision this run made is persisted until the page is
        confirmed sent. `_reconcile` stamps `alerted_at` on a problem only when
        it also raises that problem's alert text, and it clears the stamp only
        when it also emits the all-clear, so an empty `messages` means no
        cooldown was started and none was ended. That is what makes the early
        return below safe: there is no page, so there is nothing to confirm.
        What it does write there is the counter baselines and `last_run`, and
        the paragraph after next says why those cannot be held back.

        The stamp buys alert_cooldown_hours of silence, so saving before the
        send turned a page that never left the machine into six hours of "he
        was told". Live proof it was not theoretical: selfmonitor_state.json carried
        `"scheduler": {"fail_count": 2, "alerted_at": 1785897584.69}` for an
        alert whose osascript raised TimeoutExpired thirty seconds later.

        Holding the whole write back is what makes the retry work. The counter
        baselines (`bad_count`, `fail_count`, `sentry_seen`) advance in the same
        save, so discarding the save leaves every baseline where it was and the
        next run rebuilds the identical findings and pages again. Persisting
        the baselines while withholding `alerted_at` would be worse than the
        original bug: the delta would read as zero next run, the finding would
        go green, and the problem would vanish without anyone being told.

        What "confirmed" means here, exactly. `ctx.notify` returning normally
        is NOT confirmation: it silently does nothing when the iMessage
        transport is disabled or was never registered, and an earlier version of
        this docstring asserted the opposite as a guarantee. Confirmation is the
        audit row the sender writes after osascript returns 0, checked by
        `_audit_confirms_send` against a cursor taken before the call. See the
        block above that function for what that does and does not prove.
        """
        cfg = _cfg(ctx)
        state = _load_state()
        try:
            findings = await _gather(ctx, state)
        except Exception:  # noqa: BLE001 — the watcher must never crash the loop
            _log.exception("selfmonitor: gather failed")
            return

        now = time.time()
        messages = _reconcile(findings, state, cfg["alert_cooldown_hours"], now)

        if not messages:
            # No page was raised and none was retired, so _reconcile started no
            # cooldown and ended none, and there is nothing here that could be
            # claimed falsely. What this persists is the counter baselines and
            # last_run. Clearing the marker is safe for the same reason: a
            # cooldown can only exist if an earlier run got its page confirmed,
            # so anything an earlier run failed to deliver is either re-raised
            # above (and this line is not reached) or has since recovered.
            _clear_undelivered()
            _save_state(state)
            return

        chat_id = ctx.config.imessage.chat_identifier
        if not chat_id:
            # Delivery is impossible, so it must not be recorded as done.
            _log.warning(
                "selfmonitor: problem found but no chat_identifier: %s", messages
            )
            _note_undelivered(messages, "no imessage.chat_identifier configured")
            return

        cursor = await ctx.tasks.run_sync(_audit_send_cursor)
        try:
            await ctx.notify(chat_id, Reply(text="\n\n".join(messages)))
        except Exception as e:  # noqa: BLE001: a failed page must not kill the job
            _log.error(
                "selfmonitor: %d alert line(s) were NOT delivered (%s: %s). "
                "Leaving alerted_at unset so the next run raises them again.",
                len(messages), type(e).__name__, log.scrub(str(e))[:200],
            )
            _note_undelivered(
                messages, f"{type(e).__name__}: {log.scrub(str(e))[:200]}"
            )
            return

        confirmed, why = await ctx.tasks.run_sync(
            _audit_confirms_send, chat_id, cursor
        )
        if not confirmed:
            _log.error(
                "selfmonitor: %d alert line(s) are UNCONFIRMED (%s). Leaving "
                "alerted_at unset so the next run raises them again.",
                len(messages), why,
            )
            _note_undelivered(messages, f"unconfirmed: {why}")
            return

        _clear_undelivered()
        _save_state(state)
