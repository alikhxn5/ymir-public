"""gates — dates on the exposure gates, plus a weekly personal nudge.

The pattern this answers: work gets fully built, then sits behind a gate
only you open. Finished and unpublished. Qualified and never applied. The
fix is to put DATES on the gates and nag as they approach. This plugin is
that fix.

Two jobs, both owner-facing only (never a third party):
  - a daily gate check that texts the self-chat about gates that are overdue
    or closing soon (daily inside 7 days, Mondays inside 30 — never spam);
  - a weekly nudge (default Sunday 19:00) carrying one line of your own
    choosing, for the standing personal commitment that never makes it onto
    a deadline list. It goes to the OWNER only; nothing is ever sent to
    anyone else from here. No text configured means no nudge.

State: data/gates.json (atomic temp+replace writes, serialized by a lock).
Nothing is seeded from this file: a deadline list is personal, and this is
tracked source. Your gates go in the gitignored config.json under
"gates.seed_gates" and are written to the state file on first run only;
after that the state file owns them and editing config changes nothing. A
fresh install with no seed simply starts empty and waits for "gate add".

Intent "gates":
  - "gates" / "gate status"            -> list every open gate with days left
  - "gate done <words>"                -> mark the matching gate done
  - "gate add <title> by <YYYY-MM-DD>" -> add a gate (also accepts MM/DD)
  - "gate push <words> to <date>"      -> move a deadline

No brain calls, no network — pure stdlib, zero Max-quota spend.

config.json extras block ("gates"), all optional:
    "gates": {
        "enabled": true,
        "nag_hour": 9,
        "call_enabled": true,
        "call_day": 6,            // 0=Mon .. 6=Sun
        "call_hour": 19,
        "call_text": "",          // empty = the weekly nudge stays off
        "seed_gates": [           // first run only
            {"id": "ship-it", "title": "ship the thing", "due": "2026-09-01"}
        ]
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

_log = log.get("plugins.gates")

GATES_PATH = DATA / "gates.json"

DAY = 86400

# Deliberately empty: nobody's deadline list belongs in tracked source. Real
# gates arrive from config.json ("gates.seed_gates") on first run, and after
# that the state file owns them — changing config later touches nothing.
SEED_GATES: tuple[dict[str, Any], ...] = ()

# Empty by default: with no text there is no weekly nudge at all, rather than
# a blank message. Whoever owns the install writes their own line in config.
DEFAULT_CALL_TEXT = ""

# --------------------------------------------------------------------------- #
# storage
# --------------------------------------------------------------------------- #

_STATE_LOCK = threading.Lock()


def seed_gates_from_config(cfg: dict) -> tuple[dict[str, Any], ...]:
    """The optional first-run gate list from config.json ("seed_gates")."""
    raw = (cfg or {}).get("seed_gates")
    if not isinstance(raw, list):
        return SEED_GATES
    out: list[dict[str, Any]] = []
    for g in raw:
        if not isinstance(g, dict) or not (g.get("title") or g.get("id")):
            continue
        title = str(g.get("title") or g.get("id"))
        out.append({
            "id": str(g.get("id") or re.sub(r"\W+", "-", title.lower()).strip("-")[:40] or "gate"),
            "title": title,
            "due": str(g.get("due")) if g.get("due") else None,
        })
    return tuple(out)


def _blank_state(seed: tuple[dict[str, Any], ...] = SEED_GATES) -> dict[str, Any]:
    return {"gates": [dict(g, done=False, done_ts=None) for g in seed],
            "call_last_date": ""}


def _load(seed: tuple[dict[str, Any], ...] = SEED_GATES) -> dict[str, Any]:
    """Read state; seed from config on first run or a corrupt file."""
    try:
        raw = json.loads(GATES_PATH.read_text())
    except (OSError, ValueError):
        return _blank_state(seed)
    if not isinstance(raw, dict) or not isinstance(raw.get("gates"), list):
        return _blank_state(seed)
    raw.setdefault("call_last_date", "")
    raw["gates"] = [g for g in raw["gates"] if isinstance(g, dict)]
    return raw


def _save(state: dict[str, Any]) -> None:
    GATES_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(GATES_PATH.parent), prefix=".gates.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(state, f, indent=2, sort_keys=True)
        os.replace(tmp, str(GATES_PATH))
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


def _mutate(fn, seed: tuple[dict[str, Any], ...] = SEED_GATES) -> Any:
    """Serialized load-modify-save; fn(state) -> result."""
    with _STATE_LOCK:
        state = _load(seed)
        result = fn(state)
        _save(state)
        return result


# --------------------------------------------------------------------------- #
# dates
# --------------------------------------------------------------------------- #

def _parse_date(text: str, now: Optional[float] = None) -> Optional[str]:
    """Accept YYYY-MM-DD or M/D (current year, next year if already past)."""
    text = (text or "").strip()
    m = re.search(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b", text)
    if m:
        try:
            time.strptime(f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}", "%Y-%m-%d")
            return f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
        except ValueError:
            return None
    m = re.search(r"\b(\d{1,2})/(\d{1,2})\b", text)
    if m:
        now = time.time() if now is None else now
        year = time.localtime(now).tm_year
        mon, day = int(m.group(1)), int(m.group(2))
        try:
            due = time.mktime((year, mon, day, 23, 59, 0, 0, 0, -1))
        except (ValueError, OverflowError):
            return None
        if due < now:
            year += 1
        return f"{year}-{mon:02d}-{day:02d}"
    return None


def _days_left(due: str, now: float) -> Optional[int]:
    """Whole days until end of the due date; negative when overdue."""
    try:
        t = time.mktime(time.strptime(due, "%Y-%m-%d")) + DAY - 1
    except (ValueError, OverflowError):
        return None
    return int((t - now) // DAY)


# --------------------------------------------------------------------------- #
# rendering + nag policy
# --------------------------------------------------------------------------- #

def _fmt_gate(g: dict[str, Any], now: float) -> str:
    d = _days_left(str(g.get("due") or ""), now)
    if d is None:
        when = "no date on it"
    elif d < 0:
        when = f"overdue by {-d} day{'s' if -d != 1 else ''}"
    elif d == 0:
        when = "due today"
    elif d == 1:
        when = "due tomorrow"
    else:
        when = f"due in {d} days ({g.get('due')})"
    return f"{g.get('title')} - {when}"


def status_text(state: dict[str, Any], now: float) -> str:
    open_g = [g for g in state["gates"] if not g.get("done")]
    done_g = [g for g in state["gates"] if g.get("done")]
    if not open_g and not done_g:
        return "Nothing tracked right now. Add one like: gate add ship the blog by 2026-10-01."
    lines = ["Where the gates stand:"]
    for g in sorted(open_g, key=lambda x: str(x.get("due") or "9999")):
        lines.append("  " + _fmt_gate(g, now))
    if done_g:
        lines.append(f"  shipped so far: {len(done_g)} ({', '.join(str(g.get('id')) for g in done_g)})")
    return "\n".join(lines)


def build_nag(state: dict[str, Any], now: float) -> str:
    """The daily nag body, or "" for a quiet day.

    Policy: overdue and <=7 days out nag daily; 8-30 days out nag Mondays
    only; further out stays silent. Done gates never nag.
    """
    is_monday = time.localtime(now).tm_wday == 0
    urgent: list[str] = []
    weekly: list[str] = []
    for g in state["gates"]:
        if g.get("done"):
            continue
        d = _days_left(str(g.get("due") or ""), now)
        if d is None:
            continue
        if d <= 7:
            urgent.append(_fmt_gate(g, now))
        elif d <= 30 and is_monday:
            weekly.append(_fmt_gate(g, now))
    picked = urgent + weekly
    if not picked:
        return ""
    return "Heads up on deadlines:\n" + "\n".join("  " + p for p in picked) + \
        "\nSay 'gate done <name>' when one ships."


def _match_gate(state: dict[str, Any], words: str) -> Optional[dict[str, Any]]:
    """Find the open gate whose id or title contains all the given words."""
    tokens = [w for w in re.split(r"\W+", (words or "").lower()) if w]
    if not tokens:
        return None
    best = None
    for g in state["gates"]:
        if g.get("done"):
            continue
        hay = (str(g.get("id") or "") + " " + str(g.get("title") or "")).lower()
        if all(t in hay for t in tokens):
            if best is None or len(str(g.get("title"))) < len(str(best.get("title"))):
                best = g
    return best


# --------------------------------------------------------------------------- #
# plugin
# --------------------------------------------------------------------------- #

class GatesPlugin(Plugin):
    name = "gates"
    intents = ("gates",)
    description = (
        "Exposure-gate deadlines: 'gates' / 'gate status' lists work that is "
        "built but ungated, with days left; 'gate done <name>' marks one "
        "shipped, 'gate add <title> by 2026-09-01' adds one, 'gate push "
        "<name> to 9/15' moves a date."
    )
    timeout = 60.0

    async def handle(self, msg: Message, params: dict, ctx: Context) -> Reply:
        text = (msg.text or "").strip()
        now = time.time()
        low = text.lower()
        cfg = ctx.extras.get("gates", {})
        cfg = cfg if isinstance(cfg, dict) else {}
        seed = seed_gates_from_config(cfg)

        m = re.search(r"\bgates?\s+done\b(.*)|\bdone\s+gate\b(.*)", low)
        if m:
            words = (m.group(1) or m.group(2) or "").strip()

            def _done(state):
                g = _match_gate(state, words)
                if not g:
                    return None
                g["done"] = True
                g["done_ts"] = now
                return dict(g)

            g = await ctx.tasks.run_sync(_mutate, _done, seed)
            if not g:
                return Reply(text=f"Couldn't find an open gate matching '{words}'. Text 'gates' for the list.")
            return Reply(text=f"Shipped: {g.get('title')}. That's the whole point.")

        m = re.search(r"\bgates?\s+add\s+(.+?)\s+by\s+(.+)$", text, re.IGNORECASE)
        if m:
            title, due_raw = m.group(1).strip(), m.group(2).strip()
            due = _parse_date(due_raw, now)
            if not due:
                return Reply(text="Give me the date as YYYY-MM-DD or M/D, like 'gate add ship X by 2026-09-01'.")
            gid = re.sub(r"\W+", "-", title.lower()).strip("-")[:40] or "gate"

            def _add(state):
                state["gates"].append(
                    {"id": gid, "title": title, "due": due, "done": False, "done_ts": None}
                )

            await ctx.tasks.run_sync(_mutate, _add, seed)
            return Reply(text=f"Added: {title}, due {due}.")

        m = re.search(r"\bgates?\s+push\s+(.+?)\s+to\s+(.+)$", text, re.IGNORECASE)
        if m:
            words, due_raw = m.group(1).strip(), m.group(2).strip()
            due = _parse_date(due_raw, now)
            if not due:
                return Reply(text="Give me the new date as YYYY-MM-DD or M/D.")

            def _push(state):
                g = _match_gate(state, words)
                if not g:
                    return None
                g["due"] = due
                return dict(g)

            g = await ctx.tasks.run_sync(_mutate, _push, seed)
            if not g:
                return Reply(text=f"Couldn't find an open gate matching '{words}'.")
            return Reply(text=f"Moved {g.get('title')} to {due}. Pushing it twice deserves a reason.")

        state = await ctx.tasks.run_sync(_load, seed)
        return Reply(text=status_text(state, now))

    # -- scheduled jobs -------------------------------------------------------

    async def startup(self, ctx: Context) -> None:
        cfg = ctx.extras.get("gates", {})
        cfg = cfg if isinstance(cfg, dict) else {}
        if cfg.get("enabled") is False:
            _log.info("gates disabled - jobs not registered")
            return
        if ctx.scheduler is None:
            _log.info("gates: no scheduler - jobs not registered")
            return
        owner = ctx.config.imessage.chat_identifier
        seed = seed_gates_from_config(cfg)

        try:
            nag_hour = int(cfg.get("nag_hour", 9))
        except (TypeError, ValueError):
            nag_hour = 9

        async def _daily() -> None:
            try:
                state = await ctx.tasks.run_sync(_load, seed)
                body = build_nag(state, time.time())
                if body and owner:
                    await ctx.notify(owner, Reply(text=body))
            except Exception as e:  # noqa: BLE001 - a nag must never crash the loop
                _log.warning("gates daily job failed: %s", e)

        ctx.scheduler.register("gates_daily", _daily, at_hour=nag_hour)

        # The weekly nudge. The scheduler fires this daily at call_hour; the
        # body no-ops unless it is call_day, and a state stamp keeps a restart
        # from double-sending on the same date.
        if cfg.get("call_enabled") is False:
            _log.info("gates: weekly nudge disabled")
            return
        call_text = str(cfg.get("call_text") or DEFAULT_CALL_TEXT).strip()
        if not call_text:
            # No line to send, so no job at all. Better than a blank message.
            _log.info("gates: no call_text configured - weekly nudge not registered")
            return
        try:
            call_day = int(cfg.get("call_day", 6)) % 7
        except (TypeError, ValueError):
            call_day = 6
        try:
            call_hour = int(cfg.get("call_hour", 19))
        except (TypeError, ValueError):
            call_hour = 19

        async def _call_nudge() -> None:
            try:
                now = time.time()
                if time.localtime(now).tm_wday != call_day:
                    return
                today = time.strftime("%Y-%m-%d", time.localtime(now))

                def _stamp(state):
                    if state.get("call_last_date") == today:
                        return False
                    state["call_last_date"] = today
                    return True

                fresh = await ctx.tasks.run_sync(_mutate, _stamp, seed)
                if fresh and owner:
                    await ctx.notify(owner, Reply(text=call_text))
            except Exception as e:  # noqa: BLE001
                _log.warning("gates call nudge failed: %s", e)

        ctx.scheduler.register("gates_weekly_call", _call_nudge, at_hour=call_hour)
        _log.info(
            "gates jobs registered %s",
            log.kv(nag_hour=nag_hour, call_day=call_day, call_hour=call_hour),
        )
