"""ledger — the personal-cash guardrail (red / yellow / green).

The pattern this answers: ruthless cost discipline inside the systems you
build, none of it pointed at your own checking account. The fix is to give
the money the same machine everything else got, because discipline only
lasts once it is architecture. This is that architecture.

What it does:
  - Keeps last-known balances (chase / bofa / paypal / cash) and a debt list
    with due dates in data/ledger.json (atomic writes, serialized by a lock).
  - Computes one status: RED (any balance below red_below, any debt overdue
    or in collections), YELLOW (below yellow_below, a debt due within 7
    days, or balances stale past 7 days), else GREEN.
  - Daily job (default 09:00): texts the self-chat ONLY when the status is
    not green — a healthy ledger stays silent.
  - Weekly check-in (Monday): asks for fresh balances so the picture never
    goes quietly stale. Reply in one line: "chase 45 bofa 120".

Update by text (intent "ledger"):
  - "chase 45 bofa 120 paypal -12"     -> update balances
  - "debt rent 800 due 2026-08-15"     -> add/replace a debt
  - "paid rent"                        -> mark a debt cleared
  - "ledger" / "money status"          -> full status

This module ships with NO accounts and NO debts. Nobody's financial
position belongs in tracked source, so the starting picture (if you want
one) lives in the gitignored config.json under "ledger.seed" and is written
to data/ledger.json on first run only; after that the state file owns it and
editing config changes nothing. With no seed and no state, the plugin says
so and waits for a first line instead of inventing a number. An amount you
do not know yet is stored as null and shown as "confirm amount" — this thing
asks, it never guesses.

No brain calls, no network — pure stdlib, zero Max-quota spend.

config.json extras block ("ledger"), all optional:
    "ledger": {
        "enabled": true,
        "hour": 9,
        "checkin_day": 0,        // 0=Mon .. 6=Sun
        "red_below": 25,
        "yellow_below": 150,
        "seed": {                // first run only; same shape as the state
            "balances": {"chase": {"amount": null, "ts": 0, "note": ""}},
            "debts": [{"id": "", "name": "", "amount": null, "due": null,
                       "status": "open", "note": ""}]
        }
    }
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import time
from typing import Any, Optional

from .. import log
from ..config import DATA
from ..events import Message, Reply
from .base import Context, Plugin

_log = log.get("plugins.ledger")

LEDGER_PATH = DATA / "ledger.json"

DAY = 86400
STALE_AFTER = 7 * DAY

ACCOUNTS = ("chase", "bofa", "paypal", "cash")
_ACCOUNT_ALIASES = {"boa": "bofa", "bank of america": "bofa", "pp": "paypal"}

RED_BELOW_DEFAULT = 25.0
YELLOW_BELOW_DEFAULT = 150.0

# What a brand-new install says instead of inventing a starting position.
EMPTY_PROMPT = (
    "Nothing on the books yet. Send me your balances in one line to start "
    "tracking, like 'chase 45 bofa 120', and add anything you owe with "
    "'debt rent 800 due 8/1'."
)


def _num(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def seed_from_config(cfg: dict) -> Optional[dict[str, Any]]:
    """The optional starting position from config.json ("ledger.seed")."""
    seed = (cfg or {}).get("seed")
    return seed if isinstance(seed, dict) else None


def _seed_state(seed: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """A fresh ledger: empty unless config.json handed us a starting position.

    No balance and no debt is hard-coded here on purpose — this file is
    tracked source, and someone else's money has no business in it.
    """
    state: dict[str, Any] = {"balances": {}, "debts": [], "checkin_last_date": ""}
    if not isinstance(seed, dict):
        return state
    now = time.time()
    balances = seed.get("balances")
    if isinstance(balances, dict):
        for name, entry in balances.items():
            if not isinstance(entry, dict):
                continue
            amount = entry.get("amount")
            state["balances"][str(name).strip().lower()] = {
                "amount": None if amount is None else _num(amount),
                "ts": _num(entry.get("ts"), now) or now,
                "note": str(entry.get("note") or ""),
            }
    debts = seed.get("debts")
    if isinstance(debts, list):
        state["debts"] = [dict(d) for d in debts if isinstance(d, dict)]
    return state


def is_empty(state: dict[str, Any]) -> bool:
    """True when nothing is on the books yet — no accounts, no debts."""
    return not (state.get("balances") or {}) and not (state.get("debts") or [])


# --------------------------------------------------------------------------- #
# storage
# --------------------------------------------------------------------------- #

_STATE_LOCK = threading.Lock()


def _load(seed: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """Read the state file; fall back to the (config-supplied) seed."""
    try:
        raw = json.loads(LEDGER_PATH.read_text())
    except (OSError, ValueError):
        return _seed_state(seed)
    if not isinstance(raw, dict) or not isinstance(raw.get("balances"), dict):
        return _seed_state(seed)
    raw.setdefault("debts", [])
    raw.setdefault("checkin_last_date", "")
    raw["debts"] = [d for d in raw["debts"] if isinstance(d, dict)]
    return raw


def _save(state: dict[str, Any]) -> None:
    LEDGER_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(LEDGER_PATH.parent), prefix=".ledger.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(state, f, indent=2, sort_keys=True)
        os.replace(tmp, str(LEDGER_PATH))
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


def _mutate(fn, seed: Optional[dict[str, Any]] = None) -> Any:
    with _STATE_LOCK:
        state = _load(seed)
        result = fn(state)
        _save(state)
        return result


# --------------------------------------------------------------------------- #
# parsing
# --------------------------------------------------------------------------- #

_BAL_RE = re.compile(
    r"\b(chase|bofa|boa|bank of america|paypal|pp|cash)\b\s*:?\s*\$?\s*(-?\d+(?:[.,]\d{1,2})?)",
    re.IGNORECASE,
)
_DEBT_RE = re.compile(
    r"\bdebt\s+(.+?)\s+\$?\s*(\d+(?:[.,]\d{1,2})?)(?:\s+due\s+(\S+))?\s*$",
    re.IGNORECASE,
)
_PAID_RE = re.compile(r"\bpaid(?:\s+off)?\s+(.+)$", re.IGNORECASE)


def parse_balances(text: str) -> dict[str, float]:
    """Pull {account: amount} updates out of a message like 'chase 45 bofa 120'."""
    found: dict[str, float] = {}
    for m in _BAL_RE.finditer(text or ""):
        name = _ACCOUNT_ALIASES.get(m.group(1).lower(), m.group(1).lower())
        try:
            found[name] = round(float(m.group(2).replace(",", ".")), 2)
        except ValueError:
            continue
    return found


def _parse_due(raw: Optional[str], now: float) -> Optional[str]:
    if not raw:
        return None
    m = re.match(r"(\d{4})-(\d{1,2})-(\d{1,2})$", raw.strip())
    if m:
        return f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    m = re.match(r"(\d{1,2})/(\d{1,2})$", raw.strip())
    if m:
        year = time.localtime(now).tm_year
        mon, day = int(m.group(1)), int(m.group(2))
        try:
            due_ts = time.mktime((year, mon, day, 23, 59, 0, 0, 0, -1))
        except (ValueError, OverflowError):
            return None
        if due_ts < now:
            year += 1
        return f"{year}-{mon:02d}-{day:02d}"
    return None


# --------------------------------------------------------------------------- #
# status
# --------------------------------------------------------------------------- #

def _days_until(due: Optional[str], now: float) -> Optional[int]:
    if not due:
        return None
    try:
        t = time.mktime(time.strptime(due, "%Y-%m-%d")) + DAY - 1
    except (ValueError, OverflowError):
        return None
    return int((t - now) // DAY)


def compute_status(
    state: dict[str, Any],
    now: float,
    red_below: float = RED_BELOW_DEFAULT,
    yellow_below: float = YELLOW_BELOW_DEFAULT,
) -> tuple[str, list[str]]:
    """Return (color, reasons). Color is 'red' | 'yellow' | 'green'."""
    reasons: list[str] = []
    color = "green"

    def worse(c: str) -> None:
        nonlocal color
        order = {"green": 0, "yellow": 1, "red": 2}
        if order[c] > order[color]:
            color = c

    for name, entry in (state.get("balances") or {}).items():
        if not isinstance(entry, dict):
            continue
        amt = entry.get("amount")
        ts = float(entry.get("ts") or 0)
        if amt is not None:
            if amt < red_below:
                worse("red")
                reasons.append(f"{name} ${amt:.2f}")
            elif amt < yellow_below:
                worse("yellow")
                reasons.append(f"{name} ${amt:.2f}")
        if now - ts > STALE_AFTER:
            worse("yellow")
            days = int((now - ts) // DAY)
            reasons.append(f"{name} balance {days}d stale")
        elif amt is None:
            worse("yellow")
            reasons.append(f"{name}: {entry.get('note') or 'confirm amount'}")

    for d in state.get("debts") or []:
        if d.get("status") == "paid":
            continue
        label = str(d.get("name") or d.get("id") or "debt")
        if d.get("status") == "collections":
            worse("red")
            reasons.append(f"{label}: in collections")
            continue
        left = _days_until(d.get("due"), now)
        if left is not None and left < 0:
            worse("red")
            reasons.append(f"{label}: {-left}d overdue")
        elif left is not None and left <= 7:
            worse("yellow")
            reasons.append(f"{label}: due in {left}d")
        elif d.get("amount") is None:
            worse("yellow")
            reasons.append(f"{label}: confirm amount")

    return color, reasons


def status_text(
    state: dict[str, Any],
    now: float,
    red_below: float = RED_BELOW_DEFAULT,
    yellow_below: float = YELLOW_BELOW_DEFAULT,
) -> str:
    color, reasons = compute_status(state, now, red_below, yellow_below)
    lines = [f"Money check: {color}."]
    for name in ACCOUNTS:
        entry = (state.get("balances") or {}).get(name)
        if not isinstance(entry, dict):
            continue
        amt = entry.get("amount")
        age = int((now - float(entry.get("ts") or 0)) // DAY)
        shown = f"${amt:.2f}" if amt is not None else "?"
        stale = f" ({age}d old)" if age >= 1 else ""
        lines.append(f"  {name}: {shown}{stale}")
    open_debts = [d for d in state.get("debts") or [] if d.get("status") != "paid"]
    if open_debts:
        lines.append("  still owe:")
        for d in open_debts:
            amt = d.get("amount")
            shown = f"${amt:.2f}" if amt is not None else "amount?"
            due = f" due {d.get('due')}" if d.get("due") else ""
            tag = " (collections)" if d.get("status") == "collections" else ""
            lines.append(f"    {d.get('name')}: {shown}{due}{tag}")
    if reasons:
        lines.append("  what's driving it: " + "; ".join(reasons[:6]))
    lines.append("  update me like: 'chase 45 bofa 120' / 'paid rent' / 'debt rent 800 due 8/1'")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# plugin
# --------------------------------------------------------------------------- #

class LedgerPlugin(Plugin):
    name = "ledger"
    intents = ("money",)
    description = (
        "Personal cash guardrail: 'money' / 'money status' shows balances, "
        "debts, and a red/yellow/green verdict; 'chase 45 bofa 120' updates "
        "balances, 'paid rent' clears a debt, 'debt rent 800 due 8/1' adds "
        "one. (Business spend logging stays with 'finance'.)"
    )
    timeout = 60.0

    async def handle(self, msg: Message, params: dict, ctx: Context) -> Reply:
        text = (msg.text or "").strip()
        now = time.time()
        cfg = ctx.extras.get("ledger", {})
        cfg = cfg if isinstance(cfg, dict) else {}
        seed = seed_from_config(cfg)
        red_below, yellow_below = _thresholds(cfg)

        m = _PAID_RE.search(text)
        if m and not _BAL_RE.search(text):
            words = [w for w in re.split(r"\W+", m.group(1).lower()) if w]

            def _pay(state):
                for d in state.get("debts") or []:
                    hay = (str(d.get("id") or "") + " " + str(d.get("name") or "")).lower()
                    if d.get("status") != "paid" and all(w in hay for w in words):
                        d["status"] = "paid"
                        d["paid_ts"] = now
                        return dict(d)
                return None

            d = await ctx.tasks.run_sync(_mutate, _pay, seed)
            if not d:
                return Reply(text=f"Couldn't find an open debt matching '{m.group(1).strip()}'. Text 'money' for the list.")
            return Reply(text=f"Cleared: {d.get('name')}. One less wire loose.")

        m = _DEBT_RE.search(text)
        if m:
            name, amt_raw, due_raw = m.group(1).strip(), m.group(2), m.group(3)
            try:
                amount = round(float(amt_raw.replace(",", ".")), 2)
            except ValueError:
                return Reply(text="I couldn't read that amount.")
            due = _parse_due(due_raw, now)
            did = re.sub(r"\W+", "-", name.lower()).strip("-")[:40] or "debt"

            def _add(state):
                state["debts"] = [d for d in state.get("debts") or [] if d.get("id") != did]
                state["debts"].append({
                    "id": did, "name": name, "amount": amount, "due": due,
                    "status": "open", "note": "",
                })

            await ctx.tasks.run_sync(_mutate, _add, seed)
            tail = f", due {due}" if due else ""
            return Reply(text=f"Tracked: {name} ${amount:.2f}{tail}. I'll watch the date.")

        updates = parse_balances(text)
        if updates:
            def _upd(state):
                for name, amount in updates.items():
                    entry = state["balances"].get(name)
                    if not isinstance(entry, dict):
                        entry = {}
                    entry.update({"amount": amount, "ts": now, "note": ""})
                    state["balances"][name] = entry
                return dict(state)

            state = await ctx.tasks.run_sync(_mutate, _upd, seed)
            color, _ = compute_status(state, now, red_below, yellow_below)
            names = ", ".join(f"{k} ${v:.2f}" for k, v in updates.items())
            return Reply(text=f"Got it: {names}. You're {color} right now.")

        state = await ctx.tasks.run_sync(_load, seed)
        if is_empty(state):
            return Reply(text=EMPTY_PROMPT)
        return Reply(text=status_text(state, now, red_below, yellow_below))

    # -- scheduled jobs -------------------------------------------------------

    async def startup(self, ctx: Context) -> None:
        cfg = ctx.extras.get("ledger", {})
        cfg = cfg if isinstance(cfg, dict) else {}
        if cfg.get("enabled") is False:
            _log.info("ledger disabled - jobs not registered")
            return
        if ctx.scheduler is None:
            _log.info("ledger: no scheduler - jobs not registered")
            return
        owner = ctx.config.imessage.chat_identifier
        seed = seed_from_config(cfg)
        red_below, yellow_below = _thresholds(cfg)
        try:
            hour = int(cfg.get("hour", 9))
        except (TypeError, ValueError):
            hour = 9
        try:
            checkin_day = int(cfg.get("checkin_day", 0)) % 7
        except (TypeError, ValueError):
            checkin_day = 0

        async def _daily() -> None:
            try:
                now = time.time()
                state = await ctx.tasks.run_sync(_load, seed)
                if is_empty(state):
                    return  # nothing tracked yet - nothing to report
                color, _ = compute_status(state, now, red_below, yellow_below)
                is_checkin = time.localtime(now).tm_wday == checkin_day
                if color == "green" and not is_checkin:
                    return  # a healthy ledger stays silent
                body = status_text(state, now, red_below, yellow_below)
                if is_checkin:
                    today = time.strftime("%Y-%m-%d", time.localtime(now))

                    def _stamp(s):
                        if s.get("checkin_last_date") == today:
                            return False
                        s["checkin_last_date"] = today
                        return True

                    fresh = await ctx.tasks.run_sync(_mutate, _stamp, seed)
                    if not fresh:
                        return
                    body += "\nWeekly check-in: text me fresh balances in one line when you get a sec."
                if owner:
                    await ctx.notify(owner, Reply(text=body))
            except Exception as e:  # noqa: BLE001 - money status must never crash the loop
                _log.warning("ledger daily job failed: %s", e)

        ctx.scheduler.register("ledger_daily", _daily, at_hour=hour)
        _log.info("ledger job registered %s", log.kv(hour=hour, checkin_day=checkin_day))


def _thresholds(cfg: dict) -> tuple[float, float]:
    try:
        red = float(cfg.get("red_below", RED_BELOW_DEFAULT))
    except (TypeError, ValueError):
        red = RED_BELOW_DEFAULT
    try:
        yellow = float(cfg.get("yellow_below", YELLOW_BELOW_DEFAULT))
    except (TypeError, ValueError):
        yellow = YELLOW_BELOW_DEFAULT
    return red, max(yellow, red)
