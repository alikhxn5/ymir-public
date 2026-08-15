"""nightshift — turn idle overnight Max quota into shipped work (the "Ralph loop").

Ymir's Max plan sits idle while you sleep. The night shift converts that unused
overnight capacity into progress on a queue of goals via a BOUNDED, self-iterating
loop (the "Ralph loop" pattern from Claude Code workflows): each nightly tick
advances ONE pending task by exactly ONE increment, capped so it can never run
away, and pings you when a task finishes.

Two ways in:
  - On demand via the "nightshift" intent — manage the queue by message. The
    router (or natural params) supplies an op:
      {op:"add",    goal:"…"}   append a goal (goal must be non-empty)
      {op:"cancel", id:"…"}      cancel a queued task
      {op:"status"}              show the queue (default when no op given)
  - Proactively via the "night_shift" scheduler job, registered in startup() in
    INTERVAL mode. The job fires on every tick but only does real work INSIDE the
    configurable nightly window (default 02:00-06:00 local); outside the window,
    or when disabled, it returns immediately. When active and a task is pending it
    runs ONE increment via `_run_increment` (the single well-named async step
    where a real deploy calls ctx.brain.agent / ctx.kernel — monkeypatched in
    tests, never `claude -p`). A task is marked done when the increment reports
    completion OR the iteration cap (task.max_iterations, default 6) is hit, and
    the owner is notified via ctx.notify on completion.

Everything is best-effort: the queue persists atomically (temp+replace) to
data/nightshift_queue.json, and the job body catches and logs any failure so it
never crashes the scheduler loop.

config.json extras block ("nightshift") — default enabled=false so it never
surprises the user until they opt in:
    "nightshift": {
        "enabled": false,
        "start_hour": 2,
        "end_hour": 6,
        "max_iterations": 6
    }
"""

from __future__ import annotations

import json
import os
import tempfile
import time
import uuid
from typing import Any, Callable, Optional

from .. import log
from ..config import DATA
from ..events import Message, Reply
from .base import Context, Plugin

_log = log.get("plugins.nightshift")

# Module-level so tests can redirect the queue away from the real data/ file.
QUEUE_PATH = DATA / "nightshift_queue.json"

DEFAULT_START_HOUR = 2
DEFAULT_END_HOUR = 6
DEFAULT_MAX_ITERATIONS = 6
# Interval between ticks (hours). The job gates internally on the window, so a
# sub-hourly tick just means it checks in often while you sleep.
TICK_HOURS = 0.5

# Terminal statuses — never picked up as pending work again.
_TERMINAL = ("done", "cancelled")


# --------------------------------------------------------------------------- #
# queue — atomic (temp+replace) load / append / update
# --------------------------------------------------------------------------- #

def _load_queue() -> list[dict[str, Any]]:
    """Read the task queue. Returns [] on any error (missing/corrupt)."""
    try:
        raw = json.loads(QUEUE_PATH.read_text())
    except (OSError, ValueError):
        return []
    if not isinstance(raw, list):
        return []
    return [t for t in raw if isinstance(t, dict)]


_MAX_TERMINAL = 40  # cap retained done/cancelled tasks; unbounded before


def _prune(tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep every active task (original order preserved for FIFO _next_pending)
    plus only the most recent _MAX_TERMINAL terminal tasks, so the queue file
    can't grow without bound as tasks complete."""
    active = [t for t in tasks if t.get("status") not in _TERMINAL]
    terminal = [t for t in tasks if t.get("status") in _TERMINAL]
    terminal.sort(key=lambda t: t.get("created_ts", 0.0), reverse=True)
    return active + terminal[:_MAX_TERMINAL]


def _save_queue(tasks: list[dict[str, Any]]) -> None:
    """Atomically write the queue (temp file + os.replace), pruning old
    terminal tasks first."""
    tasks = _prune(tasks)
    QUEUE_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(
        dir=str(QUEUE_PATH.parent), prefix=".nightshift.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(tasks, f, indent=2, sort_keys=True)
        os.replace(tmp, str(QUEUE_PATH))
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


def _append_task(goal: str, max_iterations: int = DEFAULT_MAX_ITERATIONS) -> dict[str, Any]:
    """Append a fresh pending task and return it."""
    task = {
        "id": uuid.uuid4().hex[:8],
        "goal": goal.strip(),
        "status": "pending",
        "iterations_done": 0,
        "max_iterations": int(max_iterations) if int(max_iterations) > 0
        else DEFAULT_MAX_ITERATIONS,
        "progress": "",
        "created_ts": time.time(),
    }
    tasks = _load_queue()
    tasks.append(task)
    _save_queue(tasks)
    return task


def _update_task(task_id: str, changes: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Merge *changes* into the task with *task_id* and persist. Returns the
    updated task, or None if no such id exists (a no-op)."""
    tasks = _load_queue()
    updated: Optional[dict[str, Any]] = None
    for t in tasks:
        if t.get("id") == task_id:
            t.update(changes)
            updated = t
            break
    if updated is not None:
        _save_queue(tasks)
    return updated


def _next_pending(tasks: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """The first task still eligible for work (not done/cancelled)."""
    for t in tasks:
        if t.get("status") not in _TERMINAL:
            return t
    return None


# --------------------------------------------------------------------------- #
# window gating — pure, hour-based (an injectable clock drives the job)
# --------------------------------------------------------------------------- #

def _in_window(start_hour: int, end_hour: int, hour: int) -> bool:
    """Is *hour* inside the nightly window [start, end)? Handles wrap past
    midnight (e.g. 22-4 means 22,23,0,1,2,3). Start inclusive, end exclusive."""
    if start_hour == end_hour:
        return False
    if start_hour < end_hour:
        return start_hour <= hour < end_hour
    # wraps past midnight
    return hour >= start_hour or hour < end_hour


# --------------------------------------------------------------------------- #
# plugin
# --------------------------------------------------------------------------- #

class NightShiftPlugin(Plugin):
    name = "nightshift"
    intents = ("nightshift",)
    description = (
        "Night shift — a queue of goals Ymir works on overnight one bounded"
        " increment at a time (the Ralph loop). Manage it by message: add a"
        " goal, cancel one, or show status (\"night shift\", \"queue a task"
        " for tonight\", \"what's on the night shift\")."
    )
    timeout = 300.0

    # ------------------------------------------------------------- config #

    @staticmethod
    def _cfg(ctx: Context) -> dict:
        cfg = ctx.extras.get("nightshift", {})
        return cfg if isinstance(cfg, dict) else {}

    @staticmethod
    def _window(cfg: dict) -> tuple[int, int]:
        def _hr(key, default):
            try:
                h = int(cfg.get(key, default))
            except (TypeError, ValueError):
                return default
            return h if 0 <= h <= 23 else default

        return _hr("start_hour", DEFAULT_START_HOUR), _hr("end_hour", DEFAULT_END_HOUR)

    @staticmethod
    def _max_iterations(cfg: dict) -> int:
        try:
            m = int(cfg.get("max_iterations", DEFAULT_MAX_ITERATIONS))
        except (TypeError, ValueError):
            return DEFAULT_MAX_ITERATIONS
        return m if m > 0 else DEFAULT_MAX_ITERATIONS

    # ------------------------------------------------------------ on demand #

    async def handle(self, msg: Message, params: dict, ctx: Context) -> Reply:
        op = (params.get("op") or "status").lower()

        if op == "add":
            goal = (params.get("goal") or "").strip()
            if not goal:
                return Reply(text=(
                    "Give me a goal to queue for the night shift — e.g."
                    " \"add night shift task: refactor the parser\"."
                ))
            cfg = self._cfg(ctx)
            task = await ctx.tasks.run_sync(
                _append_task, goal, self._max_iterations(cfg)
            )
            start, end = self._window(cfg)
            return Reply(text=(
                f"Queued for the night shift: {goal}\n"
                f"(id {task['id']}, up to {task['max_iterations']} increments,"
                f" runs {start:02d}:00-{end:02d}:00)."
            ))

        if op == "cancel":
            task_id = (params.get("id") or "").strip()
            if not task_id:
                return Reply(text="Which task? Give me its id (from \"nightshift\").")
            updated = await ctx.tasks.run_sync(
                _update_task, task_id, {"status": "cancelled"}
            )
            if updated is None:
                return Reply(text=f"No night-shift task with id {task_id}.")
            return Reply(text=f"Cancelled night-shift task {task_id}: {updated.get('goal', '')}")

        # default: status
        return await self._status_reply(ctx)

    async def _status_reply(self, ctx: Context) -> Reply:
        tasks = await ctx.tasks.run_sync(_load_queue)
        active = [t for t in tasks if t.get("status") not in _TERMINAL]
        if not active:
            cfg = self._cfg(ctx)
            start, end = self._window(cfg)
            enabled = bool(cfg.get("enabled", False))
            tail = "" if enabled else " (night shift is disabled — enable it in config)"
            return Reply(text=(
                f"Night-shift queue is empty. It runs {start:02d}:00-{end:02d}:00"
                f" local{tail}."
            ))
        lines = ["Night-shift queue:"]
        for t in active:
            done = t.get("iterations_done", 0)
            cap = t.get("max_iterations", DEFAULT_MAX_ITERATIONS)
            prog = str(t.get("progress") or "").strip()
            line = f"- [{t.get('id')}] {t.get('goal')} ({t.get('status')}, {done}/{cap})"
            if prog:
                line += f" — {prog}"
            lines.append(line)
        return Reply(text="\n".join(lines))

    # -------------------------------------------------------------- startup #

    async def startup(self, ctx: Context) -> None:
        cfg = self._cfg(ctx)
        # Default disabled — never surprise the user until they opt in.
        if not cfg.get("enabled", False):
            _log.info("nightshift disabled — night_shift job not registered")
            return
        chat_id = ctx.config.imessage.chat_identifier
        if not chat_id or ctx.scheduler is None:
            _log.info("nightshift: no chat_identifier or scheduler — job not registered")
            return

        ctx.scheduler.register(
            "night_shift",
            self._make_job(ctx, chat_id),
            every_hours=TICK_HOURS,
        )
        start, end = self._window(cfg)
        _log.info("nightshift job registered %s",
                  log.kv(start=start, end=end, tick=TICK_HOURS))

    # ------------------------------------------------------- the run step #

    async def _run_increment(self, task: dict[str, Any], ctx: Context) -> dict[str, Any]:
        """Advance *task* by ONE bounded increment. THIS is where a real deploy
        calls ctx.brain.agent / ctx.kernel to do actual work. Tests monkeypatch
        this method — it is never exercised against `claude -p` in unit tests.

        Returns a dict {done: bool, progress: str}: `done` signals the goal is
        complete (loop stops early); `progress` is a short human note stored on
        the task and shown in status.
        """
        goal = task.get("goal", "")
        n = task.get("iterations_done", 0) + 1
        cap = task.get("max_iterations", DEFAULT_MAX_ITERATIONS)
        prior = str(task.get("progress") or "").strip()
        prompt = (
            f"You are working an overnight shift on ONE goal, incrementally. This"
            f" is increment {n} of at most {cap}. Do the single most valuable next"
            f" chunk of work toward the goal, then summarize what you did and"
            f" whether the goal is now COMPLETE.\n\n"
            f"GOAL: {goal}\n"
            + (f"\nProgress so far: {prior}\n" if prior else "")
            + "\nRespond with a short note on what you did this increment, and end"
            " with 'COMPLETE' on its own line if the goal is fully done."
        )
        system = (
            "You are Ymir's night shift — a bounded, self-iterating worker. Make"
            " concrete progress on one goal per increment. Be honest about"
            " completion: only say COMPLETE when the goal is genuinely finished."
        )
        out = await ctx.brain.agent(prompt, system=system, chat_id=None)
        text = (out or "").strip()
        done = "complete" in text.lower().splitlines()[-1] if text else False
        progress = text[:400] if text else f"increment {n} ran"
        return {"done": bool(done), "progress": progress}

    # -------------------------------------------------------- scheduler job #

    def _make_job(self, ctx: Context, chat_id: str,
                  now: Callable[[], float] = time.time):
        """Build the night_shift job body. `now` is an INJECTABLE clock (returns
        epoch seconds) so the nightly-window gate is testable without real time."""

        async def _job() -> None:
            try:
                cfg = self._cfg(ctx)
                if not cfg.get("enabled", False):
                    return  # disabled — do nothing

                start, end = self._window(cfg)
                hour = time.localtime(now()).tm_hour
                if not _in_window(start, end, hour):
                    return  # outside the nightly window — return immediately

                tasks = await ctx.tasks.run_sync(_load_queue)
                task = _next_pending(tasks)
                if task is None:
                    return  # nothing queued

                # Run exactly ONE increment. A failure here is logged and the
                # task is left pending — never crash the scheduler loop.
                try:
                    result = await self._run_increment(task, ctx)
                except Exception as e:  # noqa: BLE001 — best-effort increment
                    _log.warning("nightshift: increment failed for %s: %s",
                                 task.get("id"), e)
                    return

                done = bool(result.get("done"))
                progress = str(result.get("progress") or "").strip()
                iterations = task.get("iterations_done", 0) + 1
                cap = task.get("max_iterations", DEFAULT_MAX_ITERATIONS)

                changes: dict[str, Any] = {"iterations_done": iterations}
                if progress:
                    changes["progress"] = progress

                # Done when the increment reports completion OR we hit the cap.
                finished = done or iterations >= cap
                if finished:
                    changes["status"] = "done"

                await ctx.tasks.run_sync(_update_task, task.get("id"), changes)

                if finished:
                    reason = "completed" if done else f"hit its {cap}-increment cap"
                    await ctx.notify(chat_id, Reply(text=(
                        f"🌙 Night shift finished a task ({reason}): {task.get('goal')}\n"
                        + (progress if progress else "")
                    )))
            except Exception as e:  # noqa: BLE001 — never crash the scheduler loop
                _log.exception("nightshift job failed: %s", e)

        return _job
