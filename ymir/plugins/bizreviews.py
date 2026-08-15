"""bizreviews — review-health monitor for the family businesses.

The transferable lesson from the Glassdoor-AI-Stock-Trader repo: review
DISPERSION and ambivalence predicted outcomes; means didn't. So the weekly
stats carry std and neutral-share alongside the mean, and alerts fire on
SHIFTS only (velocity doubling, mean drop, dispersion spike) against a
baselined prior week — never on the level itself.

Ingestion tiers (2026-08-04 source spike, full citations in
~/ymir/work/loonies-extraction-2026-08-04.md):
  A. Google Business Profile API — free and uncapped for businesses the
     owner manages, but approval-gated: the owner must submit the "Basic
     API Access" form from an owner/manager email, then OAuth once with
     scope business.manage. Fetcher lands when extras bizreviews.gbp is
     configured; until then this tier is dormant by design.
  B. Owner-email alerts (GBP + Yelp for Business) parsed via the inbox
     plugin — alerting only, not a ledger of record. Future work.
  C. Manual entry ("log review tire 2 slow service on 2026-08-01") —
     always available, and the v1 path.
Google Places API is deliberately NOT used: 5-review relevance cap plus a
ToS ban on caching review content. Yelp Fusion has no free tier in 2026.

Ledger: append-only JSONL at DATA/bizreviews.jsonl (point-in-time, deduped
on content). Weekly job state in DATA/bizreviews_state.json. No LLM calls.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from datetime import date, timedelta
from pathlib import Path

from .. import log
from ..config import DATA
from ..events import Message, Reply
from ..util import write_json_atomic
from .base import Context, Plugin

_log = log.get("bizreviews")

STORE = DATA / "bizreviews.jsonl"
STATE = DATA / "bizreviews_state.json"

WINDOW_DAYS = 30
MEAN_DROP_ALERT = 0.4
STD_SPIKE_ALERT = 1.0
_LOG_RE = re.compile(
    r"^\s*log\s+review\s+(\S+)\s+([1-5])\s+(.+?)(?:\s+on\s+(\d{4}-\d{2}-\d{2}))?\s*$",
    re.IGNORECASE | re.DOTALL,
)
_SUMMARY_RE = re.compile(r"^\s*reviews?(\s+summary)?\s*$", re.IGNORECASE)


# --------------------------------------------------------------------------- #
# parsing (pure)
# --------------------------------------------------------------------------- #

def parse_log(text: str, businesses: dict, today: str | None = None) -> dict | None:
    """'log review <biz> <1-5> <text...> [on YYYY-MM-DD]' -> row dict, or
    None when the shape or the business alias doesn't match."""
    m = _LOG_RE.match(text or "")
    if not m:
        return None
    biz = m.group(1).strip().lower()
    if biz not in businesses:
        return None
    return {
        "biz": biz,
        "stars": int(m.group(2)),
        "text": m.group(3).strip(),
        "date": m.group(4) or (today or date.today().isoformat()),
    }


# --------------------------------------------------------------------------- #
# ledger (append-only, content-deduped)
# --------------------------------------------------------------------------- #

def _row_key(row: dict) -> str:
    basis = "|".join(
        str(row.get(k) or "") for k in ("biz", "date", "stars", "text", "reviewer")
    )
    return hashlib.sha256(basis.encode()).hexdigest()[:16]


def load_reviews(store: Path = STORE) -> list[dict]:
    rows: list[dict] = []
    try:
        with Path(store).open() as f:
            for line in f:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict):
                    rows.append(row)
    except OSError:
        return []
    return rows


def log_review(row: dict, store: Path = STORE) -> bool:
    """Append one review unless identical content already exists."""
    key = _row_key(row)
    if any(_row_key(r) == key for r in load_reviews(store)):
        return False
    out = dict(row)
    out["ts"] = int(time.time())
    store = Path(store)
    store.parent.mkdir(parents=True, exist_ok=True)
    with store.open("a") as f:
        f.write(json.dumps(out) + "\n")
    return True


# --------------------------------------------------------------------------- #
# stats + shift detection (pure — the Glassdoor lesson lives here)
# --------------------------------------------------------------------------- #

def window_stats(rows: list[dict], biz: str, days: int, today: date) -> dict:
    cutoff = (today - timedelta(days=days)).isoformat()
    stars: list[int] = []
    last: str | None = None
    for r in rows:
        if str(r.get("biz")) != biz:
            continue
        d = str(r.get("date") or "")[:10]
        if d < cutoff:
            continue
        try:
            stars.append(int(r.get("stars")))
        except (TypeError, ValueError):
            continue
        last = max(last or d, d)
    if not stars:
        return {"n": 0, "mean": None, "std": None, "neutral_share": None,
                "days_since_last": None}
    n = len(stars)
    mean = sum(stars) / n
    var = sum((s - mean) ** 2 for s in stars) / n
    return {
        "n": n,
        "mean": mean,
        "std": var ** 0.5,
        "neutral_share": sum(1 for s in stars if s == 3) / n,
        "days_since_last": (today - date.fromisoformat(last)).days,
    }


def detect_shifts(prev: dict | None, cur: dict) -> list[str]:
    """Human-readable shift lines, empty when the week is uneventful.
    prev=None is the first sighting: baseline silently, alert nothing."""
    if not isinstance(prev, dict):
        return []
    shifts: list[str] = []
    prev_n = prev.get("n")
    # A quiet window stores a REAL prev with n=0 (not the prev=None first
    # sighting) — a burst from zero must still alert, so the guard is a
    # type check, never truthiness. max(2, ...) keeps 0->1 quiet: a single
    # review after a quiet month is news, not a velocity shift.
    if (
        cur["n"]
        and isinstance(prev_n, (int, float))
        and cur["n"] >= max(2, 2 * prev_n)
    ):
        shifts.append(f"review velocity doubled: {cur['n']} reviews vs {prev_n}")
    if (
        cur.get("mean") is not None
        and prev.get("mean") is not None
        and prev["mean"] - cur["mean"] > MEAN_DROP_ALERT
    ):
        shifts.append(f"avg stars fell {prev['mean']:.1f} → {cur['mean']:.1f}")
    if (
        cur.get("std") is not None
        and prev.get("std") is not None
        and cur["std"] - prev["std"] > STD_SPIKE_ALERT
    ):
        shifts.append(
            "ratings split sharply (dispersion "
            f"{prev['std']:.1f} → {cur['std']:.1f}) — mixed experiences that"
            " the average hides"
        )
    return shifts


def _fmt_stats(name: str, s: dict) -> str:
    if not s["n"]:
        return f"{name}: no reviews in the last {WINDOW_DAYS}d"
    return (
        f"{name}: {s['n']} reviews/{WINDOW_DAYS}d, avg {s['mean']:.1f}"
        f" (±{s['std']:.1f}), {s['neutral_share'] * 100:.0f}% neutral,"
        f" last {s['days_since_last']}d ago"
    )


# --------------------------------------------------------------------------- #
# plugin
# --------------------------------------------------------------------------- #

def _cfg(ctx: Context) -> dict:
    c = ctx.extras.get("bizreviews", {})
    return c if isinstance(c, dict) else {}


def _businesses(cfg: dict) -> dict:
    b = cfg.get("businesses")
    return b if isinstance(b, dict) and b else {}


def _weekly_tick(businesses: dict) -> str | None:
    """One weekly pass: stats per business, shift alerts vs stored baseline.
    Blocking — call via run_sync. State written before any text returns."""
    rows = load_reviews()
    try:
        state = json.loads(STATE.read_text())
        if not isinstance(state, dict):
            state = {}
    except (OSError, ValueError):
        state = {}
    today = date.today()
    lines: list[str] = []
    for biz, name in businesses.items():
        cur = window_stats(rows, biz, WINDOW_DAYS, today)
        for shift in detect_shifts(state.get(biz), cur):
            lines.append(f"🏪 {name}: {shift}")
        state[biz] = cur
    write_json_atomic(STATE, state)
    return "\n".join(lines) if lines else None


class BizReviewsPlugin(Plugin):
    name = "bizreviews"
    intents = ("reviews",)
    description = (
        "Family-business review health: 'log review tire 4 quick fix' to"
        " record one, 'reviews' for the 30-day picture per shop — weekly"
        " alerts on rating drops, velocity spikes, or split ratings."
    )
    timeout = 30.0

    async def handle(self, msg: Message, params: dict, ctx: Context) -> Reply:
        businesses = _businesses(_cfg(ctx))
        if not businesses:
            return Reply(text=(
                "No businesses configured — add bizreviews.businesses"
                ' {"tire": "Family Tire Shop", ...} to config.'
            ))
        text = msg.text or ""
        logged = parse_log(text, businesses)
        if logged:
            ok = await ctx.tasks.run_sync(log_review, logged)
            name = businesses[logged["biz"]]
            if not ok:
                return Reply(text=f"Already logged that {name} review.")
            return Reply(
                text=f"Logged: {name}, {logged['stars']}★ on {logged['date']}."
            )
        rows = await ctx.tasks.run_sync(load_reviews)
        today = date.today()
        lines = [
            _fmt_stats(name, window_stats(rows, biz, WINDOW_DAYS, today))
            for biz, name in businesses.items()
        ]
        lines.append(
            "(manual ledger for now — Google Business Profile API wires in"
            " once the access application is approved)"
        )
        return Reply(text="\n".join(lines))

    async def startup(self, ctx: Context) -> None:
        cfg = _cfg(ctx)
        businesses = _businesses(cfg)
        if not cfg.get("enabled", True) or not businesses:
            return
        chat_id = ctx.config.imessage.chat_identifier
        if not chat_id or ctx.scheduler is None:
            return

        async def _job() -> None:
            # Weekly cadence via daily tick + weekday gate (rollups idiom).
            if date.today().weekday() != 0:  # Monday morning read
                return
            try:
                text = await ctx.tasks.run_sync(_weekly_tick, businesses)
            except Exception:  # noqa: BLE001 — never crash the loop
                _log.exception("bizreviews weekly tick failed")
                return
            if text:
                await ctx.notify(chat_id, Reply(text=text))

        ctx.scheduler.register("bizreviews_weekly", _job, every_hours=24.0)
