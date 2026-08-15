"""chiefofstaff — Ymir's INTELLIGENCE LAYER: one holistic plan across everything.

Where the individual plugins each watch a single silo (Canvas deadlines, health
vitals, the calendar, finances, habits), the chief of staff gathers signals from
ALL of them at once and then REASONS ACROSS them on the Max plan — connecting
dots no single watcher can. It surfaces the 1-3 things that actually matter right
now, flags any tension or conflict (e.g. "recovery's been low AND three deadlines
land this week → do the hard one tonight while you're fresh, rest tomorrow"), and
hands back a short, prioritized, realistic plan.

Two ways in:
  - On demand via intents ("chief", "plan", "focus", "situation", "priorities").
  - Proactively via the "chief_of_staff" job, registered in startup() at the
    configured local hours (default a morning [9] and an evening [18] synthesis).
    Each run gathers signals and ONLY texts the user when there's a genuine
    cross-signal insight worth a heads-up; a calm day with nothing to synthesize
    sends nothing. Debounced through DATA/chiefofstaff_state.json so it fires at
    most once per run-window and never repeats the same insight.

Everything is best-effort. Each signal source is wrapped so one failure is
dropped, never fatal; all blocking work runs off the event loop via
ctx.tasks.run_sync. A failed source or a failed job logs and continues — it never
crashes the scheduler loop. Best-effort is not silent, though: gather_signals
reports which sources FAILED (as opposed to merely empty), and a plan built
without the calendar says so in a fixed note appended OUTSIDE the model — the
synthesis prompt's "never note missing data" rule cannot suppress it.

config.json extras block ("chiefofstaff"):
    "chiefofstaff": {
        "enabled": true,
        "hours": [9, 18]
    }

The closing motivation line has no switch of its own here. It follows the
persona layer's "coaching" flag (ymir/persona.py), because a coach you cannot
turn off is not a setting. An unconfigured or disabled persona layer means no
motivation line at all. The "not now" snooze is a separate, local thing: it
answers "not this week", not "not ever", so it stays in this plugin's state.

This plugin REUSES sibling plugins' read helpers (morningbrief's calendar /
reminders / canvas gatherers, life's health + habits readers, finance's ledger,
canvas' client) and never re-implements or modifies any of them.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
import time
from datetime import datetime, timezone
from typing import Any

from .. import log, persona
from ..config import DATA
from ..events import Message, Reply
from .base import Context, Plugin

# --- Reused, unmodified, from sibling plugins. ---------------------------- #
# Canvas: read client + due-date helpers (mirror morningbrief/proactive usage).
from .canvas import CanvasClient, CanvasError
# Calendar + reminders: morningbrief's AppleScript gatherers (via icloud).
from .morningbrief import _todays_events, _reminders
from .icloud import AutomationDenied
# Health: iCloud export readers, activity/sleep, anomaly thresholds, habits.
from .life import (
    _ALERTS,
    _flatten_metrics,
    _habits_pending_today,
    _health_dir,
    _load as _life_load,
    _read_health_csvs,
    _read_health_exports,
    read_activity_and_sleep,
)
# Finance: the ledger loader + this-month bounds.
from .finance import _load as _finance_load, _period_bounds
# Shopify (optional): read client + "is it configured" check.
from . import shopify as _shopify

_log = log.get("plugins.chiefofstaff")

STATE_PATH = DATA / "chiefofstaff_state.json"

# Canvas lookahead for the chief — a full week so it can see the whole horizon,
# not just the imminent-deadline window the proactive escalator uses.
CANVAS_DAYS = 7


# --------------------------------------------------------------------------- #
# state — debounce (atomic temp+replace, mirrors proactive._save_state)
# --------------------------------------------------------------------------- #

def _load_state() -> dict[str, Any]:
    try:
        raw = json.loads(STATE_PATH.read_text())
    except (OSError, ValueError):
        raw = {}
    return raw if isinstance(raw, dict) else {}


def _save_state(state: dict[str, Any]) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(
        dir=str(STATE_PATH.parent), prefix=".chiefofstaff.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(state, f, indent=2, sort_keys=True)
        os.replace(tmp, str(STATE_PATH))
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


# --------------------------------------------------------------------------- #
# individual signal gatherers (blocking — each called via ctx.tasks.run_sync)
# --------------------------------------------------------------------------- #

def _deadlines_block(canvas_cfg: dict, days: int) -> str:
    """Upcoming Canvas assignments, each with hours-until-due. Blocking (urllib).

    Reuses CanvasClient.upcoming + the shared due helpers so the wording matches
    the rest of Ymir. Returns "" if creds are missing or nothing's due.
    """
    base = str(canvas_cfg.get("base_url") or "").strip()
    token = str(canvas_cfg.get("token") or "").strip()
    if not (base and token):
        return ""
    now = datetime.now(timezone.utc)
    try:
        items = list(CanvasClient(base, token).upcoming(days=days))
    except (CanvasError, Exception):  # noqa: BLE001 — best-effort, drop on error
        return ""
    if not items:
        return ""
    lines = []
    for it in items:
        due = it.get("due")
        if not isinstance(due, datetime):
            continue
        hours = max(0, int(round((due - now).total_seconds() / 3600.0)))
        when = f"in {hours}h" if hours < 48 else f"in {hours // 24}d"
        lines.append(f"- {it.get('course')}: {it.get('title')}, due {when}")
    return "\n".join(lines)


def _read_all_metrics(directory) -> dict[str, float]:
    """Merge JSON-export + CSV health metrics (same as proactive._read_all_metrics)."""
    return {
        **_flatten_metrics(_read_health_exports(directory)),
        **_read_health_csvs(directory),
    }


def _health_block(directory) -> str:
    """Current vitals + activity/sleep + a short recovery read + anomaly flags.

    Blocking (file reads) — call via ctx.tasks.run_sync. Returns "" if no health
    data has synced. Recovery read mirrors life._health_text_summary's takeaway
    logic without importing its emoji formatting.
    """
    metrics = _read_all_metrics(directory)
    act = read_activity_and_sleep(directory) if directory else {}
    if not metrics and not act:
        return ""

    parts: list[str] = []
    hr = metrics.get("heart_rate")
    rhr = metrics.get("resting_heart_rate")
    hrv = metrics.get("heart_rate_variability")
    spo2 = metrics.get("blood_oxygen_saturation")
    if rhr:
        parts.append(f"resting HR {rhr:.0f}")
    if hrv:
        parts.append(f"HRV {hrv:.0f}")
    if hr:
        parts.append(f"heart rate ~{hr:.0f}")
    if spo2:
        parts.append(f"blood O2 {spo2:.0f}%")

    sleep = act.get("sleep_hours")
    steps = act.get("steps") or metrics.get("step_count")
    ex = act.get("exercise_min")
    if sleep:
        parts.append(f"slept {sleep:.1f}h last night")
    if steps:
        parts.append(f"{steps:,.0f} steps today")
    if ex:
        parts.append(f"{ex:.0f} min exercise today")

    # A short recovery read — the single most decision-relevant takeaway.
    if hrv and hrv < 25:
        recovery = "recovery looks rough (low HRV), a hard-effort day is risky"
    elif rhr and rhr > 75:
        recovery = "resting HR is up, you're running warm, ease up"
    elif sleep and sleep < 6:
        recovery = f"under-slept ({sleep:.1f}h), judgment and energy will be down"
    elif hrv and hrv >= 55 and (not sleep or sleep >= 7):
        recovery = "recovery looks strong, good day to push"
    else:
        recovery = "recovery looks about normal"

    # Hard anomalies (life._ALERTS) worth calling out.
    flags = []
    for name, val in metrics.items():
        test = _ALERTS.get(name)
        if test and test(val):
            flags.append(f"{name.replace('_', ' ')} out of range ({val:g})")

    block = ""
    if parts:
        block += ", ".join(parts) + ".\n"
    block += f"Recovery read: {recovery}."
    if flags:
        block += "\nFlags: " + "; ".join(flags) + "."
    return block


def _finance_block() -> str:
    """This-month spend total + top categories from finance.json. Blocking (disk)."""
    entries = _finance_load()
    if not entries:
        return ""
    start, label = _period_bounds("this month")
    picked = [e for e in entries if float(e.get("ts") or 0) >= start]
    if not picked:
        return ""
    by_cat: dict[str, float] = {}
    total = 0.0
    for e in picked:
        amt = float(e.get("amount") or 0)
        cat = str(e.get("category") or "misc")
        by_cat[cat] = by_cat.get(cat, 0.0) + amt
        total += amt
    top = sorted(by_cat.items(), key=lambda kv: kv[1], reverse=True)[:3]
    tops = ", ".join(f"{c} ${a:.0f}" for c, a in top)
    return f"Spent ${total:.0f} {label} across {len(picked)} entries. Top: {tops}."


def _habits_block() -> str:
    """Habits still pending today + reading-list count. Blocking (disk)."""
    parts = []
    pending = _habits_pending_today()
    if pending:
        parts.append("Habits not done yet today: " + ", ".join(pending) + ".")
    state = _life_load()
    unread = [b for b in state.get("reading", []) if not b.get("done")]
    if unread:
        parts.append(f"{len(unread)} unread on the reading list.")
    return "\n".join(parts)


def _shopify_block(creds: dict, low_stock: int) -> str:
    """Optional Shopify inventory/sales flags. Blocking (HTTP). "" if unconfigured."""
    if not _shopify.configured(creds):
        return ""
    try:
        client = _shopify.ShopifyClient(creds.get("store"), creds.get("token"))
        flags = []
        low = []
        for lvl in client.inventory_levels() or []:
            avail = lvl.get("available")
            if isinstance(avail, (int, float)) and avail <= low_stock:
                name = lvl.get("title") or lvl.get("sku") or "(unnamed)"
                low.append(f"{name} ({int(avail)} left)")
        if low:
            flags.append("Low stock: " + "; ".join(low[:5]) + ".")
        recent = client.sales_summary(days=2)
        baseline = client.sales_summary(days=30)
        if baseline.get("orders", 0) > 0 and recent.get("orders", 0) == 0:
            flags.append("No sales in 48h (store usually moves).")
        return "\n".join(flags)
    except Exception as e:  # noqa: BLE001 — best-effort
        _log.info("chiefofstaff: shopify block failed: %s", e)
        return ""


def _launch_calendar() -> None:
    """Launch Calendar.app hidden (-j) and in the background (-ga).

    open(1) is not an Apple event, so this adds no new TCC/Automation surface;
    the follow-up osascript read is covered by the existing Automation grant.
    Bounded and best-effort — a failed launch just means the retry fails too.
    BLOCKING — only called from _calendar_events, which runs via run_sync.
    """
    subprocess.run(["open", "-gja", "Calendar"], check=False, timeout=10)


#: Appended to the outgoing plan OUTSIDE the model when the calendar source
#: failed. The synthesis prompt orders "never note missing data", which is
#: right for sources that are merely empty but would present a plan built
#: without the calendar as complete — so the note is deterministic text the
#: prompt cannot suppress and the model cannot hallucinate around.
_CAL_UNAVAILABLE_NOTE = "\n\n(calendar unavailable on this host)"

#: How long to give Calendar.app to finish launching before the one retry.
_CAL_RELAUNCH_WAIT_S = 3.0


def _calendar_events() -> str:
    """morningbrief._todays_events, tolerant of Calendar.app not running.

    On the Studio, Calendar is always up and the first read answers — that
    path is byte-identical to calling _todays_events directly. On a fallback
    host (the MacBook), osascript's implicit launch races and fails with
    AppleScript -600 "Application isn't running", so that one failure gets a
    background launch and EXACTLY one retry; a second failure re-raises so
    gather_signals reports the source as failed. Any other error passes
    through untouched (AutomationDenied is not a RuntimeError and never
    reaches the retry). BLOCKING — call via run_sync. Worst case is bounded
    well inside the plugin's 300s timeout: open(1) capped at 10s, a ~3s wait,
    and each osascript attempt capped by icloud._OSA_TIMEOUT (90s).
    """
    try:
        return _todays_events()
    except RuntimeError as e:
        low = str(e).lower()
        if "-600" not in low and "running" not in low:
            raise
    _launch_calendar()
    time.sleep(_CAL_RELAUNCH_WAIT_S)
    return _todays_events()


# --------------------------------------------------------------------------- #
# gather — assemble the SIGNAL BUNDLE, every source best-effort
# --------------------------------------------------------------------------- #

async def gather_signals(ctx: Context, chat_id: str) -> tuple[dict[str, str], set[str]]:
    """Assemble a compact signal bundle from every source Ymir tracks.

    Returns ({source: text_block}, {source that FAILED}). The bundle drops any
    source that's empty or failed; the failed set separates "the read blew up"
    from "the read answered with nothing", so callers can be honest about a
    plan built without a source. Each blocking read runs via
    ctx.tasks.run_sync; each source is wrapped so a single failure is logged
    and skipped, never fatal.
    """
    run = ctx.tasks.run_sync
    extras = ctx.extras or {}
    out: dict[str, str] = {}
    failed: set[str] = set()

    async def _safe(key: str, coro) -> None:
        try:
            val = await coro
        except AutomationDenied as e:
            _log.info("chiefofstaff: %s skipped, automation denied (%s)", key,
                      getattr(e, "app", ""))
            failed.add(key)
            return
        except Exception as e:  # noqa: BLE001 — a dead source is dropped, not fatal
            _log.info("chiefofstaff: %s failed: %s", key, e)
            failed.add(key)
            return
        if val and str(val).strip():
            out[key] = str(val).strip()

    # Time context — pure, always available.
    out["now"] = time.strftime("%A, %B %d, %Y at %I:%M %p").lstrip("0")

    # Deadlines (Canvas).
    canvas_cfg = extras.get("canvas") if isinstance(extras.get("canvas"), dict) else {}
    if canvas_cfg:
        await _safe("deadlines", run(_deadlines_block, canvas_cfg, CANVAS_DAYS))

    # Health — vitals + activity/sleep + recovery + anomaly flags.
    life_cfg = extras.get("life") if isinstance(extras.get("life"), dict) else {}
    directory = _health_dir(life_cfg)
    await _safe("health", run(_health_block, directory))

    # Calendar + reminders (today/tomorrow window via morningbrief's gatherers;
    # the calendar read relaunches Calendar.app once if it isn't running).
    await _safe("calendar", run(_calendar_events))
    await _safe("reminders", run(_reminders))

    # Finance — this-month total + top categories.
    await _safe("finance", run(_finance_block))

    # Habits pending + reading list.
    await _safe("habits", run(_habits_block))

    # Shopify (optional).
    shopify_creds = extras.get("shopify") if isinstance(extras.get("shopify"), dict) else {}
    if shopify_creds:
        try:
            low_stock = int((extras.get("proactive") or {}).get("low_stock", 5))
        except (TypeError, ValueError):
            low_stock = 5
        await _safe("store", run(_shopify_block, shopify_creds, low_stock))

    # Long-term facts about the user (car build, courses, goals…), so the chief
    # reasons in context and knows who it's advising.
    if ctx.memory and chat_id:
        try:
            facts = ctx.memory.render_facts(chat_id)
        except Exception as e:  # noqa: BLE001 — memory must never break the gather
            _log.info("chiefofstaff: facts failed: %s", e)
            facts = ""
        if facts and facts.strip():
            out["about_you"] = facts.strip()

    return out, failed


# --------------------------------------------------------------------------- #
# synthesis — feed the bundle to the brain, get a holistic plan back
# --------------------------------------------------------------------------- #

_COS_SYSTEM = (
    "You are Ymir acting as your user's sharp, trusted chief of staff. Each run"
    " hands you a SIGNAL BUNDLE from every data source Ymir tracks. It covers"
    " deadlines, health/recovery, calendar, reminders, finances, habits, the"
    " store, and long-term facts about the user. Your job is JUDGMENT AND"
    " SYNTHESIS, not a data dump.\n\n"
    "Read the WHOLE picture and CONNECT the signals across domains. Health vs."
    " workload: low recovery + heavy deadlines → sequence the hard thing while"
    " fresh, protect rest. Sleep vs. decisions: under-slept → don't schedule"
    " high-stakes calls. Deadlines vs. calendar: spot the collision where a"
    " meeting eats the only block to finish something due. Spending vs. goals:"
    " a category creeping against what the user is saving/building toward.\n\n"
    "Surface the 1-3 things that matter right now. Flag any real"
    " tension or conflict explicitly. Then give a short, prioritized, realistic"
    " plan: concrete moves, in order, that fit the time and energy the signals"
    " imply.\n\n"
    "Rules: Treat the bundle as your ONLY source of facts. Never invent a"
    " deadline, number, event, or metric that isn't there. You MAY reason and"
    " advise freely, and connect dots across sources. If a source is absent,"
    " skip it. Never note missing data. If the day is genuinely calm with"
    " nothing to synthesize, say so briefly instead of manufacturing urgency.\n\n"
    "Output: plain text only. This is a text message, so NO markdown, no"
    " headers, no bullet characters, no emoji spam. Tight and human, like a"
    " sharp assistant talking to you. About 6-12 lines."
)


_MOTIVATION_ADDON = (
    "\n\nMotivation policy: you may add at most ONE closing line of"
    " motivation, and only when the signals genuinely warrant it: low"
    " recovery colliding with heavy obligations, or something the user"
    " started sitting one push from done. Register: Marcus Aurelius and"
    " Kant. Do the work; finish the thing you started. Make it specific to"
    " the actual signal, never generic cheerleading. If the user's own"
    " words in the bundle sound low, make the line steady and practical"
    " with no pep. Most runs deserve no motivation line at all: silence is"
    " the default."
)

#: 7 days. "not now" means not this week, per the owner's design ask.
_SNOOZE_S = 7 * 86400
_SNOOZE_OFF = ("not now", "stop motivating", "no motivation")


def _snooze_action(text: str) -> str | None:
    """Parse a motivation-snooze request out of an inbound chief message.
    "on" re-enables, "off" snoozes for a week, None means an ordinary ask."""
    t = (text or "").lower()
    if "motivate me" in t:
        return "on"
    if any(p in t for p in _SNOOZE_OFF):
        return "off"
    return None


def _motivation_active(state: dict, now_ts: float) -> bool:
    """False while a snooze is in force. Malformed state reads as active."""
    until = state.get("motivation_snooze_until")
    return not (isinstance(until, (int, float)) and now_ts < until)


def _motivation_addon(extras: dict, state: dict, now_ts: float) -> str:
    """The motivation addon for this run, or "" when it is switched off.

    The ONLY way the addon reaches a prompt, so every gate in front of it is
    in one place. Two of them, and both must be open. persona.coaching_enabled
    is the standing answer to "do I want a coach at all" and lives with the
    rest of the character configuration; the snooze answers "not this week"
    and lives here. Neither substitutes for the other, and a config with no
    persona block gets no coaching: an unconfigured persona layer is an off
    persona layer, not a default-on one.
    """
    if not persona.coaching_enabled(extras):
        return ""
    return _MOTIVATION_ADDON if _motivation_active(state, now_ts) else ""


def _bundle_prompt(bundle: dict[str, str], mode: str) -> str:
    """Render the signal bundle into a labelled prompt for the brain."""
    order = [
        ("now", "Right now"),
        ("about_you", "About the user"),
        ("deadlines", "Upcoming deadlines"),
        ("calendar", "Today's calendar"),
        ("reminders", "Open reminders"),
        ("health", "Health & recovery"),
        ("finance", "Spending this month"),
        ("habits", "Habits & reading"),
        ("store", "Store"),
    ]
    parts = []
    for key, label in order:
        if key in bundle:
            parts.append(f"[{label}]\n{bundle[key]}")
    body = "\n\n".join(parts)
    ask = (
        "Synthesize the situation and give me the plan."
        if mode == "on_demand"
        else "Only flag it if there's a genuine cross-signal insight worth my"
        " attention right now; otherwise it's fine to say it's a calm stretch."
    )
    return f"SIGNAL BUNDLE:\n\n{body}\n\n{ask}"


async def _synthesize(ctx: Context, chat_id: str, bundle: dict[str, str],
                      mode: str, system_extra: str = "") -> str:
    """Run the bundle through the brain for a synthesized plan. Best-effort.
    `system_extra` carries the motivation addon when it is not snoozed."""
    prompt = _bundle_prompt(bundle, mode)
    system = _COS_SYSTEM + system_extra
    try:
        # Prefer the Max-plan agentic backend (cc) for the sharpest synthesis;
        # ctx.brain.agent degrades to ctx.brain.chat when cc isn't available.
        out = await ctx.brain.agent(
            prompt, system=system, tools=["WebSearch"], chat_id=chat_id
        )
    except Exception as e:  # noqa: BLE001 — fall back to plain chat on any failure
        _log.info("chiefofstaff: agent synthesis failed (%s), falling back to chat", e)
        try:
            out = await ctx.brain.chat(prompt, system=system, chat_id=chat_id)
        except Exception as e2:  # noqa: BLE001
            _log.warning("chiefofstaff: chat synthesis failed: %s", e2)
            return ""
    return (out or "").strip()


# --------------------------------------------------------------------------- #
# plugin
# --------------------------------------------------------------------------- #

class ChiefOfStaffPlugin(Plugin):
    name = "chiefofstaff"
    intents = ("chief", "plan", "focus", "situation", "priorities")
    description = (
        "One plan across everything Ymir knows: deadlines, health, calendar,"
        " finances, habits. Connects the dots and tells you what to focus on."
    )
    timeout = 300.0

    def catalog_entries(self) -> list[dict]:
        # Advertise ONE line. `plan`, `focus`, `situation` and `priorities` are
        # pure aliases of `chief`: handle() branches on the message wording, not
        # on which of them the router picked, so five identical catalog lines
        # only gave the model five ways to spell the same answer. They stay in
        # `intents` and stay dispatchable, they are just not offered as separate
        # choices any more.
        return [{"intent": "chief", "description": self.description}]

    @staticmethod
    def _cfg(ctx: Context) -> dict:
        cfg = ctx.extras.get("chiefofstaff", {})
        return cfg if isinstance(cfg, dict) else {}

    # ------------------------------------------------------------- on demand #

    async def handle(self, msg: Message, params: dict, ctx: Context) -> Reply:
        chat_id = msg.chat_id or ctx.config.imessage.chat_identifier

        action = _snooze_action(msg.text)
        if action is not None:
            state = await ctx.tasks.run_sync(_load_state)
            if action == "off":
                state["motivation_snooze_until"] = time.time() + _SNOOZE_S
                await ctx.tasks.run_sync(_save_state, state)
                return Reply(text=(
                    "Understood. No motivation lines from me for a week."
                    " Say motivate me to turn them back on."
                ))
            state.pop("motivation_snooze_until", None)
            await ctx.tasks.run_sync(_save_state, state)
            return Reply(text="Motivation lines are back on.")

        bundle, failed = await gather_signals(ctx, chat_id)
        cal_note = _CAL_UNAVAILABLE_NOTE if "calendar" in failed else ""
        # Only "now" present (plus maybe about_you) → nothing real to synthesize.
        substantive = [k for k in bundle if k not in ("now", "about_you")]
        if not substantive:
            # A quiet day must not claim it saw a calendar it couldn't read.
            return Reply(text=(
                "Nothing's on the radar from any of your sources right now. No"
                " deadlines, health flags, calendar items, or spend to react to."
                " Genuinely quiet. Good time to get ahead on something."
            ) + cal_note)
        state = await ctx.tasks.run_sync(_load_state)
        addon = _motivation_addon(ctx.extras, state, time.time())
        text = await _synthesize(
            ctx, chat_id, bundle, mode="on_demand", system_extra=addon
        )
        if not text:
            return Reply(text=(
                "I pulled your signals but couldn't put a plan together just"
                " now. Try again in a moment."
            ))
        return Reply(text=text + cal_note)

    # -------------------------------------------------------------- startup #

    async def startup(self, ctx: Context) -> None:
        cfg = self._cfg(ctx)
        if not cfg.get("enabled", True):
            _log.info("chiefofstaff disabled, so proactive job not registered")
            return
        chat_id = ctx.config.imessage.chat_identifier
        if not chat_id or ctx.scheduler is None:
            _log.info("chiefofstaff: no chat_identifier or scheduler, so job not registered")
            return

        hours = self._parse_hours(cfg.get("hours", [9, 18]))
        if not hours:
            _log.info("chiefofstaff: no valid hours, so job not registered")
            return

        for hour in hours:
            ctx.scheduler.register(
                f"chief_of_staff_{hour}",
                self._make_job(ctx, chat_id, hour),
                at_hour=hour,
            )
        _log.info("chiefofstaff proactive job(s) registered %s", log.kv(hours=hours))

    @staticmethod
    def _parse_hours(raw: Any) -> list[int]:
        """Normalize the configured hours to a sorted, de-duped [0..23] list."""
        if isinstance(raw, (int, float)):
            raw = [raw]
        if not isinstance(raw, (list, tuple)):
            return [9, 18]
        out: set[int] = set()
        for h in raw:
            try:
                hi = int(h)
            except (TypeError, ValueError):
                continue
            if 0 <= hi <= 23:
                out.add(hi)
        return sorted(out)

    # -------------------------------------------------------- proactive job #

    def _make_job(self, ctx: Context, chat_id: str, hour: int):
        window = "morning" if hour < 12 else ("afternoon" if hour < 17 else "evening")

        async def _job() -> None:
            try:
                bundle, failed = await gather_signals(ctx, chat_id)
            except Exception as e:  # noqa: BLE001 — never crash the scheduler loop
                _log.warning("chiefofstaff job: gather failed: %s", e)
                return

            substantive = [k for k in bundle if k not in ("now", "about_you")]
            if not substantive:
                return  # calm day — nothing to synthesize, send nothing

            # Debounce: at most once per run-window (per calendar day), and skip
            # if this synthesis is identical to the last one we sent.
            today = time.strftime("%Y-%m-%d")
            state = await ctx.tasks.run_sync(_load_state)
            wkey = f"{window}"
            wstate = state.get(wkey, {}) if isinstance(state.get(wkey), dict) else {}
            if wstate.get("day") == today:
                return  # already sent this window today

            addon = _motivation_addon(ctx.extras, state, time.time())
            text = await _synthesize(
                ctx, chat_id, bundle, mode="proactive", system_extra=addon
            )
            if not text:
                return

            # A calm-day synthesis that just says "nothing pressing" isn't worth
            # a proactive ping — only send when there's real content.
            if self._is_calm(text):
                # Still record the window so we don't re-run synthesis all day.
                state[wkey] = {"day": today, "hash": ""}
                await ctx.tasks.run_sync(_save_state, state)
                return

            # Note a dead calendar on anything that actually goes out — after
            # the calm check (the note must never turn a no-send day into a
            # ping), before the digest (dedupe covers the text as sent).
            if "calendar" in failed:
                text += _CAL_UNAVAILABLE_NOTE

            digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
            if wstate.get("hash") == digest:
                return  # identical insight already sent — don't repeat

            state[wkey] = {"day": today, "hash": digest}
            await ctx.tasks.run_sync(_save_state, state)
            await ctx.notify(chat_id, Reply(text="🧭 " + text))

        return _job

    @staticmethod
    def _is_calm(text: str) -> bool:
        """Heuristic: did the model basically say 'nothing to flag'?"""
        low = (text or "").lower()
        calm_markers = (
            "calm stretch", "nothing pressing", "nothing to flag",
            "nothing worth", "genuinely quiet", "nothing on the radar",
            "no cross-signal", "quiet day", "all clear", "nothing to synthesize",
        )
        return len(low) < 220 and any(m in low for m in calm_markers)
