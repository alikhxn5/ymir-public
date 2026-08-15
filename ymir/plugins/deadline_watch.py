"""deadline_watch — escalating Canvas deadline reminders (job only).

Deliberately UNROUTABLE: `intents = ()` (clubroom precedent). startup()
registers one hourly scheduler job. Each tick pulls unsubmitted assignments
due within 72h and nudges the self-chat on the original 2025 spec's cadence,
with the T1 window widened to 72h (owner decision, 2026-08-03):

    T1  36 < H <= 72   every 5h
    T2   6 < H <= 36   every 2h
    T3       H <= 6    every 1h, marked CRITICAL

A tier upgrade fires at once, even inside the spacing. Quiet hours (extras
coursework.quiet_start/quiet_end, default 23 to 8 local) suppress T1/T2;
T3 always sends. Suppressed items keep their old state, so the pending
nudge fires on the first tick after quiet hours end.

Per-assignment state (last nudge time, tier, due) lives in
data/deadline_watch.json via write_json_atomic; entries 7 days past due are
pruned. State is written before notify, so a failed send is dropped rather
than repeated. No LLM calls: this job spends no Max quota.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone

from .. import log
from ..config import DATA
from ..events import Message, Reply
from ..util import write_json_atomic
from . import canvas as _canvas
from .base import Context, Plugin

_log = log.get("deadline_watch")

STATE = DATA / "deadline_watch.json"
WINDOW_H = 72.0
SPACING_H = {1: 5.0, 2: 2.0, 3: 1.0}
PRUNE_AFTER_S = 7 * 86400


def tier_for(hours_left: float) -> int | None:
    """Escalation tier for an assignment due in `hours_left` hours."""
    if hours_left <= 0:
        return None  # past due: the brief covers post-mortems, we do not nag
    if hours_left <= 6:
        return 3
    if hours_left <= 36:
        return 2
    if hours_left <= WINDOW_H:
        return 1
    return None


def in_quiet_hours(local_hour: int, start: int, end: int) -> bool:
    """True when local_hour falls in the [start, end) wrap-around window."""
    if start == end:
        return False
    if start < end:
        return start <= local_hour < end
    return local_hour >= start or local_hour < end


def should_nudge(
    tier: int | None, last_tier: int | None, last_ts: float, now_ts: float
) -> bool:
    """First sighting and tier upgrades fire at once; otherwise honor spacing."""
    if tier is None:
        return False
    if last_tier is None or tier > last_tier:
        return True
    return (now_ts - last_ts) >= SPACING_H[tier] * 3600


def prune(state: dict, now_ts: float) -> dict:
    """Drop entries more than 7 days past due. Malformed entries are kept."""
    out: dict = {}
    for key, entry in state.items():
        due = entry.get("due_ts") if isinstance(entry, dict) else None
        if isinstance(due, (int, float)) and now_ts - due > PRUNE_AFTER_S:
            continue
        out[key] = entry
    return out


class DeadlineWatchPlugin(Plugin):
    name = "deadline_watch"
    intents = ()  # job-only; the canvas intent already answers "what's due"
    description = "Escalating Canvas deadline reminders (scheduled job only)."

    async def handle(self, msg: Message, params: dict, ctx: Context) -> Reply:
        # Unreachable with intents = (); kept for the Plugin contract.
        return Reply(text="deadline_watch runs on a schedule.")

    @staticmethod
    def _tick(
        extras: dict,
        now: datetime | None = None,
        local_hour: int | None = None,
    ) -> str | None:
        """One check. Blocking (urllib + file IO): call via ctx.tasks.run_sync.

        `now` and `local_hour` are injectable for tests only.
        """
        ccfg = extras.get("canvas", {}) or {}
        cw = extras.get("coursework", {}) or {}
        try:
            qs, qe = int(cw.get("quiet_start", 23)), int(cw.get("quiet_end", 8))
        except (TypeError, ValueError):
            qs, qe = 23, 8
        now = now or datetime.now(timezone.utc)
        now_ts = now.timestamp()
        if local_hour is None:
            local_hour = time.localtime(now_ts).tm_hour
        quiet = in_quiet_hours(local_hour, qs, qe)

        client = _canvas.CanvasClient(ccfg["base_url"], ccfg["token"])
        items = client.upcoming_detailed(days=4)

        try:
            state = json.loads(STATE.read_text())
            if not isinstance(state, dict):
                state = {}
        except (OSError, ValueError):
            state = {}
        state = prune(state, now_ts)

        lines: list[str] = []
        for it in items:
            if it.get("submitted"):
                continue
            hours = (it["due"] - now).total_seconds() / 3600
            tier = tier_for(hours)
            if tier is None:
                continue
            if quiet and tier < 3:
                continue  # state untouched: fires after quiet hours end
            key = f"{it['course_id']}:{it['assignment_id']}"
            prev = state.get(key) if isinstance(state.get(key), dict) else {}
            if not should_nudge(
                tier, prev.get("tier"), float(prev.get("t") or 0.0), now_ts
            ):
                continue
            mark = "🚨 CRITICAL " if tier == 3 else "• "
            lines.append(
                f"{mark}{it['course']}: {it['title']} due "
                f"{_canvas._fmt_due(it['due'], now)}"
            )
            state[key] = {"t": now_ts, "tier": tier, "due_ts": it["due"].timestamp()}

        write_json_atomic(STATE, state)
        if not lines:
            return None
        return "⏰ Deadline watch:\n" + "\n".join(lines)

    async def startup(self, ctx: Context) -> None:
        ccfg = ctx.extras.get("canvas", {}) or {}
        if not (
            str(ccfg.get("base_url") or "").strip()
            and str(ccfg.get("token") or "").strip()
        ):
            _log.info("canvas not configured, deadline watch not registered")
            return
        chat_id = ctx.config.imessage.chat_identifier
        if not chat_id or ctx.scheduler is None:
            return

        async def _watch() -> None:
            try:
                text = await ctx.tasks.run_sync(self._tick, ctx.extras)
            except _canvas.CanvasError as e:
                _log.warning("deadline watch: %s", e)
                return
            except Exception:  # noqa: BLE001 — never crash the loop
                _log.exception("deadline watch tick failed")
                return
            if text:
                await ctx.notify(chat_id, Reply(text=text))

        ctx.scheduler.register("deadline_watch", _watch, every_hours=1.0)
