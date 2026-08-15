"""Minimal job scheduler — daily-at-hour and every-N-hours jobs.

Plugins register jobs at startup(); last-run times persist so restarts
don't double-fire. A failing job never affects the loop or other jobs.
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time
from dataclasses import dataclass
from typing import Awaitable, Callable

from . import log
from .backoff import fib_delay
from .brain import BrainError
from .config import DATA
from .integrity import load_json_state

_log = log.get("scheduler")
STATE = DATA / "schedule.json"

# A single job may not wedge the whole scheduler forever. Generous enough for a
# slow claude -p brief or an iCloud backup, but bounded so a hung job can't
# freeze every other job behind it.
JOB_TIMEOUT_S = 1200.0

# Repeat-failure retry spacing (interval jobs only). A job that keeps dying
# used to re-run at its FULL cadence forever — re-burning quota/time and
# re-feeding the error ledger (which the selfmonitor then escalates) every
# interval. Now consecutive failures push the next attempt out on the
# Fibonacci curve in units of the job's own interval (1x, 1x, 2x, 3x, 5x, …
# EXTRA wait on top of the normal interval), with the extra capped at 6h. The
# first failure retries at the normal cadence; a success — or a daemon
# restart, since this is in-memory — clears it. at_hour jobs are exempt:
# daily is already the maximum spacing.
BACKOFF_EXTRA_CAP_S = 6 * 3600.0


@dataclass
class Job:
    name: str
    run: Callable[[], Awaitable[None]]
    every_hours: float | None = None  # interval mode
    at_hour: int | None = None  # daily-at-local-hour mode


class Scheduler:
    def __init__(self):
        self.jobs: list[Job] = []
        self._state: dict = {}
        # Observability (read by the selfmonitor plugin — keep these cheap):
        # last_tick proves the run() loop itself is alive; job_failures records
        # per-job timeout/exception counts so a silently dying job is visible.
        self.last_tick: float = 0.0
        self.job_failures: dict[str, dict] = {}
        # Consecutive-failure tracking per job: (error signature, streak).
        # A repeating identical error logs ONE full traceback, then one-line
        # warnings — an overnight outage must not flood the log with hundreds
        # of identical tracebacks (which also trips the healthcheck's
        # errors-since-boot counter).
        self._streaks: dict[str, tuple[str, int]] = {}
        # Consecutive failures per job regardless of signature (a flapping
        # error message must still back off), and the resulting EXTRA wait
        # (seconds beyond the normal interval) applied by _due(). In-memory
        # on purpose: a restart resets spacing to the normal cadence.
        self._fail_counts: dict[str, int] = {}
        self._retry_extra: dict[str, float] = {}
        # LOUD load: a torn/tampered schedule.json is quarantined (preserved
        # as schedule.json.corrupt-<n>), logged at ERROR, and recorded as an
        # integrity event — never a silent reset of every job's debounce.
        loaded, status = load_json_state(STATE, expect=dict, label="schedule")
        if status in ("corrupt", "unreadable"):
            _log.error(
                "schedule state lost (%s) — jobs fall back to their normal "
                "cadence; last-run debounce history was reset (original file "
                "preserved for review)", status,
            )
        elif status == "ok":
            # Per-entry sanity: a last-run must be a real epoch timestamp.
            # A non-numeric value would TypeError inside run() and kill the
            # scheduler loop; a far-future one would suppress a job forever.
            now = time.time()
            for name, last in loaded.items():
                if (
                    isinstance(last, (int, float))
                    and not isinstance(last, bool)
                    and 0 <= last <= now + 86400
                ):
                    self._state[name] = float(last)
                else:
                    _log.error(
                        "schedule state: dropping invalid last-run for %r "
                        "(%r) — job reverts to its normal schedule", name, last,
                    )

    def register(
        self,
        name: str,
        run: Callable[[], Awaitable[None]],
        every_hours: float | None = None,
        at_hour: int | None = None,
    ) -> None:
        if (every_hours is None) == (at_hour is None):
            raise ValueError(f"job {name}: set exactly one of every_hours / at_hour")
        # Duplicate names share one _state entry: run() stamps it for both
        # copies while only one fires, so the other silently never runs.
        if any(j.name == name for j in self.jobs):
            raise ValueError(f"job {name}: duplicate job name")
        self.jobs.append(Job(name, run, every_hours, at_hour))
        _log.info("registered job %s", log.kv(name=name, every=every_hours, at=at_hour))

    def _due(self, job: Job, now: float) -> bool:
        last = self._state.get(job.name, 0.0)
        if job.every_hours is not None:
            # normal cadence + any repeat-failure backoff (0 when healthy)
            wait = job.every_hours * 3600 + self._retry_extra.get(job.name, 0.0)
            return now - last >= wait
        lt = time.localtime(now)
        already_today = time.strftime("%Y-%m-%d", time.localtime(last)) == time.strftime(
            "%Y-%m-%d", lt
        )
        return lt.tm_hour >= job.at_hour and not already_today

    def _persist(self) -> None:
        """Atomically persist last-run state (temp+replace so a crash mid-write
        can't leave a torn schedule.json that resets every job's debounce). Fully
        best-effort: a write failure (disk full, permissions) is logged and
        swallowed — it must NEVER propagate out of run() and kill the daemon."""
        try:
            STATE.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(
                dir=str(STATE.parent), prefix=".schedule.", suffix=".tmp"
            )
            try:
                with os.fdopen(fd, "w") as f:
                    json.dump(self._state, f)
                os.replace(tmp, str(STATE))
            finally:
                try:
                    if os.path.exists(tmp):
                        os.remove(tmp)
                except OSError:
                    pass
        except OSError as e:
            _log.warning("schedule state persist failed: %s", e)

    def _repeat(self, name: str, sig: str) -> bool:
        """Advance the consecutive-failure streak for `name`. True when this
        failure repeats the previous one's signature (so callers log quietly)."""
        prev = self._streaks.get(name)
        if prev and prev[0] == sig:
            self._streaks[name] = (sig, prev[1] + 1)
            return True
        self._streaks[name] = (sig, 1)
        return False

    def _note_failure(self, name: str, detail: str, now: float) -> None:
        """Record a job failure for the selfmonitor to surface (in-memory)."""
        e = self.job_failures.setdefault(name, {"count": 0, "last_ts": 0.0, "last_error": ""})
        e["count"] += 1
        e["last_ts"] = now
        e["last_error"] = detail[:200]

    def _note_backoff(self, job: Job) -> None:
        """Space out an interval job's next retry after consecutive failures.

        Fibonacci extra wait in units of the job's own interval, capped at
        BACKOFF_EXTRA_CAP_S. The FIRST failure adds nothing (fib_delay(0)==0):
        one transient error keeps the normal cadence; only repeats escalate.
        """
        n = self._fail_counts.get(job.name, 0) + 1
        self._fail_counts[job.name] = n
        if job.every_hours is None:
            return  # daily-at-hour jobs already have maximum spacing
        interval = job.every_hours * 3600
        extra = fib_delay(n - 1, base=interval, cap=BACKOFF_EXTRA_CAP_S)
        self._retry_extra[job.name] = extra
        if extra > 0:
            _log.warning(
                "job %s backing off: %d consecutive failures — next retry in "
                "~%.0fm (interval %.0fm + %.0fm backoff)",
                job.name, n, (interval + extra) / 60, interval / 60, extra / 60,
            )

    def _clear_backoff(self, name: str) -> None:
        """Success: retry spacing snaps back to the job's normal cadence."""
        self._fail_counts.pop(name, None)
        self._retry_extra.pop(name, None)

    async def run(self) -> None:
        while True:
            now = time.time()
            self.last_tick = now
            for job in self.jobs:
                if not self._due(job, now):
                    continue
                self._state[job.name] = now
                self._persist()
                try:
                    # Bound each job so one hang (e.g. a wedged backup) can't
                    # freeze the scheduler and every job queued behind it.
                    await asyncio.wait_for(job.run(), timeout=JOB_TIMEOUT_S)
                    streak = self._streaks.pop(job.name, None)
                    self._clear_backoff(job.name)
                    if streak and streak[1] > 1:
                        _log.info(
                            "job %s recovered after %d consecutive failures",
                            job.name, streak[1],
                        )
                    _log.info("job ran %s", log.kv(name=job.name))
                except asyncio.TimeoutError:
                    sig = f"timeout after {JOB_TIMEOUT_S:.0f}s"
                    if self._repeat(job.name, sig):
                        _log.warning(
                            "job %s timed out again (streak %d)",
                            job.name, self._streaks[job.name][1],
                        )
                    else:
                        _log.error(
                            "job %s exceeded %ss and was cancelled", job.name, JOB_TIMEOUT_S
                        )
                    self._note_failure(job.name, sig, now)
                    self._note_backoff(job)
                except BrainError as e:
                    # Provider/runtime dependency failures are degraded state,
                    # not evidence that the scheduler or daemon is broken.
                    # The shared provider snapshot holds the redacted detail.
                    sig = f"{type(e).__name__}: {e}"
                    if self._repeat(job.name, sig):
                        _log.warning(
                            "job %s dependency unavailable again (streak %d)",
                            job.name, self._streaks[job.name][1],
                        )
                    else:
                        _log.warning(
                            "job %s dependency unavailable: %s",
                            job.name, log.scrub(str(e))[:160],
                        )
                    self._note_failure(job.name, sig, now)
                    self._note_backoff(job)
                except Exception as e:  # noqa: BLE001
                    sig = f"{type(e).__name__}: {e}"
                    if self._repeat(job.name, sig):
                        _log.warning(
                            "job %s failed again, same error (streak %d): %s",
                            job.name, self._streaks[job.name][1], sig[:160],
                        )
                    else:
                        _log.exception("job %s failed", job.name)
                    self._note_failure(job.name, sig, now)
                    self._note_backoff(job)
            await asyncio.sleep(60)
