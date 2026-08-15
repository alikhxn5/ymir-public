"""proactive — Ymir reaches out FIRST.

Ymir is otherwise reactive: it answers when texted. This plugin flips that.
At startup() it registers a handful of best-effort scheduler jobs that watch
things the user cares about and text the self-chat via ctx.notify the moment
something needs attention — no prompt required.

Two watches, each independently gated by config and each a no-op when its
upstream isn't configured:

  1. HEALTH NUDGE    (every N h, default 6) — reads the user's exported WHOOP /
     Apple Health metrics and sends a supportive "ease up" nudge when recovery
     looks rough (low HRV / high resting-HR vs a recent baseline, or an
     out-of-range anomaly).
  2. SHOPIFY WATCH   (every N h, default 4) — low-stock items and sales
     droughts on the connected store.

(The Canvas DEADLINE WATCH that used to live here moved to the dedicated
deadline_watch plugin, 2026-08-03 — owner-approved removal. That plugin
carries the 72h window, quiet hours, and the submitted-work skip this one
never had.)

Everything is defensive. A single job failure logs and is skipped; it never
crashes the scheduler loop or the other jobs. Every notification is DEBOUNCED
through a JSON state file (DATA/proactive_state.json, atomic temp+replace
writes) so the user is never spammed with the same alert. All blocking work
(Shopify HTTP, health file reads) is pushed off the event loop via
ctx.tasks.run_sync.

Config lives in config.json extras under "proactive":

    "proactive": {
        "health": true,              // enable the health nudge
        "shopify": true,             // enable the Shopify watch (no-op if
                                     //   shopify isn't configured/enabled)
        "health_every_hours": 6,     // how often to sample health
        "shopify_every_hours": 4,    // how often to check the store
        "low_stock": 5               // inventory at/below this = "low stock"
    }

Shopify creds are shared with the shopify plugin (extras["shopify"]); health
data with the life plugin (extras["life"]). This plugin re-uses those plugins' clients and helpers
rather than re-implementing any HTTP, parsing, or file reads.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from .. import log
from ..config import DATA
from ..events import Message, Reply
from .base import Context, Plugin

# Shopify read client + "is it configured" check.
from . import shopify as _shopify
# Health: iCloud export readers + anomaly thresholds.
from .life import (
    _ALERTS,
    _flatten_metrics,
    _health_dir,
    _read_health_csvs,
    _read_health_exports,
    read_activity_and_sleep,
)

_log = log.get("plugins.proactive")

STATE_PATH = DATA / "proactive_state.json"

# Health nudge fires at most once per this many hours, even if sampled more
# often, so an "ease up" doesn't repeat every check.
HEALTH_MIN_INTERVAL_H = 8.0


# --------------------------------------------------------------------------- #
# state (atomic temp+replace, mirrors life.py's _save)
# --------------------------------------------------------------------------- #

def _load_state() -> Dict[str, Any]:
    try:
        raw = json.loads(STATE_PATH.read_text())
    except (OSError, ValueError):
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    raw.setdefault("health", {})      # {"last": ts, "note": str}
    raw.setdefault("shopify", {})     # issue_key -> {"last": ts, "detail": str}
    raw.setdefault("activity", {})    # {"rings_day": "YYYY-MM-DD", "sleep_day": "..."}
    return raw


def _save_state(state: Dict[str, Any]) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(
        dir=str(STATE_PATH.parent), prefix=".proactive.", suffix=".tmp"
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
# 2. health heuristics (pure)
# --------------------------------------------------------------------------- #

def _health_findings(metrics: Dict[str, float]) -> List[str]:
    """Turn a metrics snapshot into human "worth saying" findings, or [].

    Two signals:
      * Recovery heuristic — low HRV and/or elevated resting HR read as "ease
        up today". We use the same _ALERTS thresholds life.py uses for its
        hourly anomaly check, plus softer recovery bands.
      * Anomalies — any metric _ALERTS flags as out of range.
    """
    findings: List[str] = []

    hrv = metrics.get("heart_rate_variability")
    rhr = metrics.get("resting_heart_rate")

    # Recovery: low HRV or high resting HR => ease up. Soft bands sit above the
    # hard _ALERTS thresholds so we nudge before things are truly abnormal.
    low_hrv = hrv is not None and hrv < 30
    high_rhr = rhr is not None and rhr > 70
    if low_hrv and high_rhr:
        findings.append(
            f"HRV's low ({hrv:g} ms) and resting HR's up ({rhr:g} bpm)"
        )
    elif low_hrv:
        findings.append(f"HRV's on the low side ({hrv:g} ms)")
    elif high_rhr:
        findings.append(f"resting HR's elevated ({rhr:g} bpm)")

    # Hard anomalies from life._ALERTS (out-of-range vitals), de-duped against
    # what the recovery heuristic already covered.
    for name, val in metrics.items():
        test = _ALERTS.get(name)
        if test and test(val):
            label = name.replace("_", " ")
            if not any(label.split()[0] in f for f in findings):
                findings.append(f"{label} looks off ({val:g})")

    return findings


def _read_all_metrics(directory: Path) -> Dict[str, float]:
    """Merge JSON-export + CSV health metrics for a directory. Blocking."""
    return {
        **_flatten_metrics(_read_health_exports(directory)),
        **_read_health_csvs(directory),
    }


# --------------------------------------------------------------------------- #
# 2b. Apple Watch activity-ring + sleep nudges (pure)
# --------------------------------------------------------------------------- #

def _rings_nudge(
    act: Dict[str, float], hour: int, exercise_goal: float, stand_goal: float
) -> Optional[str]:
    """Late-afternoon ring-close nudge, or None if not warranted.

    Only fires from `hour` >= 16 (late afternoon / evening) when there's still
    time to move but the exercise or stand rings lag their goals.
    """
    if hour < 16:
        return None
    ex = act.get("exercise_min")
    stand = act.get("stand_hours")
    behind_ex = ex is not None and ex < exercise_goal * 0.75
    behind_stand = stand is not None and stand < stand_goal
    if not (behind_ex or behind_stand):
        return None
    parts = []
    if ex is not None:
        parts.append(f"{ex:g} min exercise")
    if stand is not None:
        parts.append(f"{stand:g} stand hours")
    detail = ", ".join(parts) if parts else "rings low"
    return f"⌚ rings aren't closed: {detail}. Still time."


def _sleep_nudge(act: Dict[str, float], sleep_min: float) -> Optional[str]:
    """Morning low-sleep note, or None. Fires when last night was short."""
    sleep = act.get("sleep_hours")
    if sleep is None or sleep >= sleep_min:
        return None
    return (f"😴 only slept {sleep:g}h last night. Take it easy, "
            "caffeine's your friend.")


# --------------------------------------------------------------------------- #
# 3. shopify watch logic
# --------------------------------------------------------------------------- #

def _shopify_issues(creds: dict, low_stock: int) -> List[tuple[str, str]]:
    """Scan the store for (issue_key, human_message) tuples. Blocking (HTTP).

    Two checks:
      * low stock — any variant at/below `low_stock` available.
      * sales drought — the store has sold in the last 30d but NOT in 48h.
    Returns [] if Shopify isn't configured, or on any transport error.
    """
    if not _shopify.configured(creds):
        return []
    client = _shopify.ShopifyClient(creds.get("store"), creds.get("token"))
    issues: List[tuple[str, str]] = []

    # -- low stock ------------------------------------------------------- #
    try:
        for lvl in client.inventory_levels() or []:
            avail = lvl.get("available")
            if not isinstance(avail, (int, float)):
                continue
            if avail <= low_stock:
                sku = lvl.get("sku") or ""
                name = lvl.get("title") or sku or "(unnamed)"
                label = f"{name} [{sku}]" if sku else name
                key = f"lowstock:{lvl.get('inventory_item_id') or sku or name}:{int(avail)}"
                issues.append((key, f"🛒 Low stock: {label} ({int(avail)} left)"))
    except Exception as e:  # noqa: BLE001 — best-effort
        _log.warning("shopify inventory check failed: %s", e)

    # -- sales drought --------------------------------------------------- #
    try:
        recent = client.sales_summary(days=2)
        baseline = client.sales_summary(days=30)
        if baseline.get("orders", 0) > 0 and recent.get("orders", 0) == 0:
            issues.append(
                ("drought:48h", "🛒 No sales in 48h. The store's usually moving.")
            )
    except Exception as e:  # noqa: BLE001
        _log.warning("shopify sales check failed: %s", e)

    return issues


# --------------------------------------------------------------------------- #
# plugin
# --------------------------------------------------------------------------- #

class ProactivePlugin(Plugin):
    name = "proactive"
    intents = ("proactive",)
    description = (
        "What Ymir is proactively watching for me (health, the store) and "
        "when each last alerted. 'what are you watching', 'proactive "
        "status'."
    )
    timeout = 30.0

    # --------------------------------------------------------------- config #

    @staticmethod
    def _cfg(ctx: Context) -> dict:
        cfg = ctx.extras.get("proactive", {})
        return cfg if isinstance(cfg, dict) else {}

    @staticmethod
    def _bool(cfg: dict, key: str, default: bool = True) -> bool:
        v = cfg.get(key, default)
        return bool(v)

    @staticmethod
    def _hours(cfg: dict, key: str, default: float) -> float:
        try:
            h = float(cfg.get(key, default))
            return h if h > 0 else default
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _shopify_creds(ctx: Context) -> dict:
        c = ctx.extras.get("shopify", {})
        return c if isinstance(c, dict) else {}

    @staticmethod
    def _life_cfg(ctx: Context) -> dict:
        c = ctx.extras.get("life", {})
        return c if isinstance(c, dict) else {}

    # --------------------------------------------------------------- intent #

    async def handle(self, msg: Message, params: dict, ctx: Context) -> Reply:
        """Report what's being watched and when things last fired."""
        cfg = self._cfg(ctx)
        state = await ctx.tasks.run_sync(_load_state)
        chat = ctx.config.imessage.chat_identifier
        now = time.time()

        def ago(ts: float) -> str:
            if not ts:
                return "not yet"
            secs = now - ts
            if secs < 3600:
                return f"{int(secs // 60)}m ago"
            if secs < 86400:
                return f"{int(secs // 3600)}h ago"
            return f"{int(secs // 86400)}d ago"

        lines = ["🔭 Proactive watches:"]

        # (Canvas deadlines live in the deadline_watch plugin now.)

        # Health
        if self._bool(cfg, "health"):
            every = self._hours(cfg, "health_every_hours", 6.0)
            last_h = state.get("health", {}).get("last", 0) if isinstance(state.get("health"), dict) else 0
            note = state.get("health", {}).get("note", "") if isinstance(state.get("health"), dict) else ""
            tail = f' — last: "{note}"' if note else ""
            lines.append(
                f"• Health nudge (every {every:g}h) — last {ago(last_h)}{tail}."
            )
        else:
            lines.append("• Health nudge — off.")

        # Shopify
        if self._bool(cfg, "shopify"):
            every = self._hours(cfg, "shopify_every_hours", 4.0)
            sh_on = _shopify.configured(self._shopify_creds(ctx))
            sh = state.get("shopify", {})
            last_s = max((v.get("last", 0) for v in sh.values() if isinstance(v, dict)), default=0)
            status = "on" if sh_on else "on (store not configured — idle)"
            lines.append(
                f"• Shopify watch (every {every:g}h, {status}) — "
                f"{len(sh)} tracked issue(s), last alert {ago(last_s)}."
            )
        else:
            lines.append("• Shopify watch — off.")

        # Activity / sleep (Apple Watch)
        if self._bool(cfg, "activity"):
            every = self._hours(cfg, "activity_every_hours", 3.0)
            act = state.get("activity", {}) if isinstance(state.get("activity"), dict) else {}
            bits = []
            if act.get("rings_day"):
                bits.append(f"rings nudged {act['rings_day']}")
            if act.get("sleep_day"):
                bits.append(f"sleep noted {act['sleep_day']}")
            tail = f" — {', '.join(bits)}" if bits else ""
            lines.append(f"• Activity/sleep (every {every:g}h){tail}.")
        else:
            lines.append("• Activity/sleep — off.")

        _ = chat  # (kept for symmetry; report goes back to the asker)
        return Reply(text="\n".join(lines))

    # --------------------------------------------------------------- startup #

    async def startup(self, ctx: Context) -> None:
        if ctx.scheduler is None:
            _log.info("no scheduler — proactive jobs not registered")
            return
        chat_id = ctx.config.imessage.chat_identifier
        if not chat_id:
            _log.info("no chat_identifier — proactive jobs not registered")
            return

        cfg = self._cfg(ctx)

        if self._bool(cfg, "health"):
            every = self._hours(cfg, "health_every_hours", 6.0)
            ctx.scheduler.register(
                "proactive_health", self._make_health_job(ctx, chat_id),
                every_hours=every,
            )
        if self._bool(cfg, "shopify"):
            every = self._hours(cfg, "shopify_every_hours", 4.0)
            ctx.scheduler.register(
                "proactive_shopify", self._make_shopify_job(ctx, chat_id),
                every_hours=every,
            )
        if self._bool(cfg, "activity"):
            every = self._hours(cfg, "activity_every_hours", 3.0)
            ctx.scheduler.register(
                "activity_nudge", self._make_activity_job(ctx, chat_id),
                every_hours=every,
            )
        _log.info("proactive watches registered")


    # ---------------------------------------------------------- job: health #

    def _make_health_job(self, ctx: Context, chat_id: str):
        life_cfg = self._life_cfg(ctx)
        directory = _health_dir(life_cfg)

        async def _job() -> None:
            try:
                metrics = await ctx.tasks.run_sync(_read_all_metrics, directory)
            except Exception as e:  # noqa: BLE001
                _log.warning("health nudge: read failed: %s", e)
                return
            if not metrics:
                return

            findings = _health_findings(metrics)
            if not findings:
                return

            state = await ctx.tasks.run_sync(_load_state)
            hstate = state.get("health", {}) if isinstance(state.get("health"), dict) else {}
            last = float(hstate.get("last", 0.0))
            if time.time() - last < HEALTH_MIN_INTERVAL_H * 3600:
                return  # debounce: at most once per ~8h

            note = " and ".join(findings)
            msg = f"🩺 {note} — recovery looks rough, take it easy today."
            state["health"] = {"last": time.time(), "note": note}
            await ctx.tasks.run_sync(_save_state, state)
            await ctx.notify(chat_id, Reply(text=msg))

        return _job

    # --------------------------------------------------------- job: shopify #

    def _make_shopify_job(self, ctx: Context, chat_id: str):
        creds = self._shopify_creds(ctx)
        low_stock = self._low_stock(self._cfg(ctx))

        async def _job() -> None:
            if not _shopify.configured(creds):
                return  # no-op when the store isn't configured
            try:
                issues = await ctx.tasks.run_sync(_shopify_issues, creds, low_stock)
            except Exception as e:  # noqa: BLE001
                _log.warning("shopify watch failed: %s", e)
                return
            if not issues:
                return

            state = await ctx.tasks.run_sync(_load_state)
            sh = state.get("shopify", {}) if isinstance(state.get("shopify"), dict) else {}
            now = time.time()
            fresh: List[str] = []
            for key, message in issues:
                last = float(sh.get(key, {}).get("last", 0.0)) if isinstance(sh.get(key), dict) else 0.0
                # Debounce per-issue: same issue at most once per shopify cycle
                # window (re-alert only after 24h so a lingering low stock
                # doesn't nag hourly).
                if now - last < 24 * 3600:
                    continue
                fresh.append(message)
                sh[key] = {"last": now, "detail": message}

            # Prune stale keys (issues that no longer surface) so state doesn't
            # grow unbounded; keep only ones seen this run.
            seen = {k for k, _ in issues}
            sh = {k: v for k, v in sh.items() if k in seen}
            state["shopify"] = sh
            await ctx.tasks.run_sync(_save_state, state)

            if fresh:
                await ctx.notify(chat_id, Reply(text="\n".join(fresh)))

        return _job

    # -------------------------------------------------------- job: activity #

    def _make_activity_job(self, ctx: Context, chat_id: str):
        life_cfg = self._life_cfg(ctx)
        directory = _health_dir(life_cfg)
        cfg = self._cfg(ctx)
        exercise_goal = self._hours(cfg, "exercise_goal_min", 30.0)
        stand_goal = self._hours(cfg, "stand_goal", 10.0)
        sleep_min = self._hours(cfg, "sleep_min_hours", 6.0)

        async def _job() -> None:
            try:
                act = await ctx.tasks.run_sync(read_activity_and_sleep, directory)
            except Exception as e:  # noqa: BLE001 — never crash the loop
                _log.warning("activity nudge: read failed: %s", e)
                return
            if not act:
                return

            lt = time.localtime()
            today = time.strftime("%Y-%m-%d", lt)
            state = await ctx.tasks.run_sync(_load_state)
            astate = state.get("activity", {}) if isinstance(state.get("activity"), dict) else {}

            msgs: List[str] = []
            changed = False

            # Ring-close nudge — at most once/day.
            if astate.get("rings_day") != today:
                rings = _rings_nudge(act, lt.tm_hour, exercise_goal, stand_goal)
                if rings:
                    msgs.append(rings)
                    astate["rings_day"] = today
                    changed = True

            # Low-sleep morning note — at most once/day.
            if astate.get("sleep_day") != today:
                sleep = _sleep_nudge(act, sleep_min)
                if sleep:
                    msgs.append(sleep)
                    astate["sleep_day"] = today
                    changed = True

            if changed:
                state["activity"] = astate
                await ctx.tasks.run_sync(_save_state, state)
            for m in msgs:
                await ctx.notify(chat_id, Reply(text=m))

        return _job

    @staticmethod
    def _low_stock(cfg: dict) -> int:
        try:
            n = int(cfg.get("low_stock", 5))
            return n if n >= 0 else 5
        except (TypeError, ValueError):
            return 5
