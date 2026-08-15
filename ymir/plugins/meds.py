"""meds — daily medication check-in: dose adherence plus one watched symptom.

The medication's display name and the symptom to watch BOTH come from the
gitignored config, never from this file. That is deliberate. A plugin that
hardcodes which drug and which side effect discloses the owner's prescription
to anyone who reads the source, and this repository is published. The mechanism
is the reusable part; the particulars are one person's medical business.

The generic life-plugin nudge ("still to do today: health") gets ignored
because it isn't specific, so this plugin replaces that habit with one
concrete, twice-valuable check-in: did you take the dose, and has the watched
symptom appeared. This is TRACKING AND REMINDERS, not medical advice: no
diagnosis, no dosing suggestions, and the only escalation is "call your
prescriber".

Config (extras.meds, all optional):
    name            display name of the medication
    watch_for       the symptom to ask about, e.g. a skin change. Empty means
                    dose-only check-ins and no symptom question at all.
    watch_until     ISO date the watch period ends. Empty or unparseable means
                    "assume still watching", which is the failure direction
                    that keeps the question in rather than silently dropping it.
    hour            when the daily job fires (default 09:00)

One job ("meds_checkin"), owner-facing only:
  - "meds done" / "taken" / "yes"    -> log today's dose, reply with streak
  - "meds <symptom> <note>" / "note" -> log the note + calm prescriber line
  - "meds status" / "streak"         -> last 7 days from the log

State lives in DATA (atomic temp+replace under a lock),
{"log": [{date, dose, note, ts}], "last_sent_date": ""}; the log is capped.
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import re
import tempfile
import threading
import time
from typing import Any

from .. import log
from ..config import DATA
from ..events import Message, Reply
from .base import Context, Plugin

_log = log.get("plugins.meds")

MEDS_PATH = DATA / "meds_state.json"

DAY = 86400
LOG_CAP = 400  # ~13 months of daily entries; enough history, bounded file

# Display fallback only — the real name lives in gitignored config.json
# (extras.meds.name); never hardcode it here.
DEFAULT_NAME = "meds"

def safety_line(watch_for: str) -> str:
    """Acknowledge, then point at the prescriber. Never a diagnosis, never
    more dramatic than this. The symptom is named by config so this file
    carries no clue about which one it is."""
    what = (watch_for or "symptom").strip()
    return (
        f"A new {what} worth noting during a watch period is worth a same-day "
        "call to your prescriber. If it is worsening quickly or comes with "
        "fever, treat it as urgent care now."
    )

# --------------------------------------------------------------------------- #
# storage
# --------------------------------------------------------------------------- #

_STATE_LOCK = threading.Lock()


def _blank_state() -> dict[str, Any]:
    return {"log": [], "last_sent_date": ""}


def _load() -> dict[str, Any]:
    """Read state; blank on first run or corrupt file."""
    try:
        raw = json.loads(MEDS_PATH.read_text())
    except (OSError, ValueError):
        return _blank_state()
    if not isinstance(raw, dict) or not isinstance(raw.get("log"), list):
        return _blank_state()
    raw["log"] = [e for e in raw["log"] if isinstance(e, dict)]
    raw.setdefault("last_sent_date", "")
    return raw


def _save(state: dict[str, Any]) -> None:
    MEDS_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(MEDS_PATH.parent), prefix=".meds.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(state, f, indent=2, sort_keys=True)
        os.replace(tmp, str(MEDS_PATH))
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


def _mutate(fn) -> Any:
    """Serialized load-modify-save; fn(state) -> result."""
    with _STATE_LOCK:
        state = _load()
        result = fn(state)
        _save(state)
        return result


# --------------------------------------------------------------------------- #
# dates + log helpers
# --------------------------------------------------------------------------- #

def _today(now: float | None = None) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(time.time() if now is None else now))


#: Word ordinals people actually text ("the first", "the third"). Numeric
#: ordinals (28th) are handled by regex; this map covers the spoken forms.
_WORD_ORDINALS = {
    "first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5,
    "sixth": 6, "seventh": 7, "eighth": 8, "ninth": 9, "tenth": 10,
    "eleventh": 11, "twelfth": 12, "twentieth": 20, "thirtieth": 30,
    "thirty-first": 31,
}


def _recent_past_dom(today: _dt.date, dom: int) -> _dt.date | None:
    """Most recent strictly-past date with day-of-month `dom`, or None.

    Said on Aug 4, "the 28th" means July 28, never Aug 28: a day number at
    or past today's resolves backward. Scans up to three months back so a
    day a short month lacks (the 31st in February) still lands."""
    if not 1 <= dom <= 31:
        return None
    y, m = today.year, today.month
    for _ in range(3):
        try:
            d = _dt.date(y, m, dom)
        except ValueError:
            d = None
        if d is not None and d < today:
            return d
        m -= 1
        if m == 0:
            y, m = y - 1, 12
    return None


def _dates_named(text: str, now: float) -> list[str]:
    """Explicit PAST dates named in a dose message, sorted ISO strings.

    Understands ISO dates (2026-08-01), numeric ordinals (the 28th), the
    common word ordinals (the first), and "yesterday". Future dates never
    come back; today comes back as nothing (the caller's default already
    logs today). This is what lets "I took it on the 28th, the 31st and
    the first" backfill three days instead of logging today again."""
    low = text.lower()
    lt = time.localtime(now)
    today = _dt.date(lt.tm_year, lt.tm_mon, lt.tm_mday)
    found: set[_dt.date] = set()

    for m in re.finditer(r"\b(\d{4})-(\d{2})-(\d{2})\b", low):
        try:
            d = _dt.date(int(m[1]), int(m[2]), int(m[3]))
        except ValueError:
            continue
        if d < today:
            found.add(d)

    if re.search(r"\byesterday\b", low):
        found.add(today - _dt.timedelta(days=1))

    doms = [int(m[1]) for m in re.finditer(r"\b(\d{1,2})(?:st|nd|rd|th)\b", low)]
    doms += [
        n for w, n in _WORD_ORDINALS.items()
        if re.search(rf"\bthe {w}\b", low)
    ]
    for dom in doms:
        d = _recent_past_dom(today, dom)
        if d is not None:
            found.add(d)

    return sorted(d.isoformat() for d in found)


def _watch_active(until: str, today: str) -> bool:
    """Empty or unparseable means "assume still watching" — the failure
    direction that keeps the question in the check-in rather than silently
    dropping it."""
    until = (until or "").strip()
    if not until:
        return True
    try:
        time.strptime(until, "%Y-%m-%d")
    except ValueError:
        return True
    return today <= until  # ISO dates compare lexicographically


def _entry(state: dict[str, Any], date: str, now: float) -> dict[str, Any]:
    """Find or create the log entry for `date`, enforcing the log cap."""
    for e in state["log"]:
        if e.get("date") == date:
            return e
    e = {"date": date, "dose": False, "note": "", "ts": now}
    state["log"].append(e)
    del state["log"][:-LOG_CAP]
    return e


def _streak(entries: list[dict[str, Any]], now: float) -> int:
    """Consecutive dosed days ending today (or yesterday, so a not-yet-taken
    morning doesn't zero out a real streak)."""
    have = {e.get("date") for e in entries if e.get("dose")}
    if not have:
        return 0
    cursor = now
    if time.strftime("%Y-%m-%d", time.localtime(cursor)) not in have:
        cursor -= DAY
        if time.strftime("%Y-%m-%d", time.localtime(cursor)) not in have:
            return 0
    count = 0
    while time.strftime("%Y-%m-%d", time.localtime(cursor)) in have:
        count += 1
        cursor -= DAY
    return count


def build_checkin(name: str, watching: bool, watch_for: str = "") -> str:
    """The daily check-in text. While the watch period is active the symptom
    question rides along; otherwise it is the dose question only. With no
    symptom configured there is no question to add."""
    body = f"💊 {name} check-in — taken today? Reply 'meds done'."
    what = (watch_for or "").strip()
    if watching and what:
        body += (
            f" Any new {what}? Reply 'meds note <details>' or ignore if none."
        )
    return body


def status_text(state: dict[str, Any], name: str, now: float) -> str:
    """Last 7 days, oldest first, with dose marks and any skin notes."""
    by_date = {e.get("date"): e for e in state["log"]}
    lines = [f"{name}, last 7 days:"]
    taken = 0
    for i in range(6, -1, -1):
        d = time.strftime("%Y-%m-%d", time.localtime(now - i * DAY))
        e = by_date.get(d) or {}
        if e.get("dose"):
            taken += 1
        line = f"  [{'x' if e.get('dose') else ' '}] {d}"
        if e.get("note"):
            line += f" — note: {e.get('note')}"
        lines.append(line)
    streak = _streak(state["log"], now)
    lines.append(f"Taken {taken}/7. Streak: {streak} day{'s' if streak != 1 else ''}.")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# plugin
# --------------------------------------------------------------------------- #

class MedsPlugin(Plugin):
    name = "meds"
    intents = ("meds", "medication", "dose")
    description = (
        "Daily check-in for the configured medication: 'meds done' logs "
        "today's dose taken, 'meds note <details>' logs a symptom note during "
        "a watch period, 'meds status' shows the last 7 days and the streak. "
        "Tracking and reminders only."
    )
    timeout = 30.0

    def catalog_entries(self) -> list[dict]:
        # Advertise ONE line. `medication` and `dose` are pure aliases: the dose
        # log, the symptom note and the status summary are chosen by the words
        # in the message, never by which intent the router picked. Both stay in
        # `intents` and stay dispatchable.
        return [{"intent": "meds", "description": self.description}]

    @staticmethod
    def _mirror(ctx: Context, chat_id: str, text: str, meta: dict) -> None:
        """Best-effort copy of a log entry into long-term memory."""
        if ctx.memory is None or not chat_id:
            return
        try:
            ctx.memory.add(chat_id, "assistant", text, source="meds", meta=meta)
        except Exception as e:  # noqa: BLE001 — a mirror miss must not lose the reply
            _log.warning("meds memory mirror failed: %s", e)

    async def handle(self, msg: Message, params: dict, ctx: Context) -> Reply:
        text = (msg.text or "").strip()
        low = text.lower()
        cfg = ctx.extras.get("meds")
        cfg = cfg if isinstance(cfg, dict) else {}
        name = str(cfg.get("name") or DEFAULT_NAME)
        now = time.time()
        today = _today(now)

        # Symptom note first: "<symptom> yes, it's spreading" must not be
        # swallowed by the dose keywords below. The trigger words are the
        # generic ones plus whatever `watch_for` names, so the owner's own
        # vocabulary keeps working without this file recording what it is.
        watch_for = str(cfg.get("watch_for") or "").strip()
        words = ["note", "symptom", "side effect"]
        if watch_for:
            words.append(watch_for)
        pattern = r"\b(?:%s)\b[:,]?\s*(.*)$" % "|".join(
            re.escape(w) for w in words)
        m = re.search(pattern, text, re.IGNORECASE | re.DOTALL)
        if m:
            note = m.group(1).strip() or "reported, no details"

            def _log_note(state):
                e = _entry(state, today, now)
                e["note"] = note
                e["ts"] = now

            await ctx.tasks.run_sync(_mutate, _log_note)
            self._mirror(ctx, msg.chat_id,
                         f"[meds] symptom note logged {today}: {note}",
                         {"date": today, "note": note})
            return Reply(text=(
                f"Noted — logged for {today}: {note}. "
                + safety_line(watch_for)
            ))

        # Status / streak summary. "log" as a NOUN ("show my log") belongs
        # here, but "log" as a VERB ("log it", "log today") is a dose ask —
        # the bare word used to hijack this branch and answer a logging
        # request with the chart (owner-reported, 2026-08-03).
        if re.search(r"\b(status|streak|summary|week|history)\b", low) or re.search(
            r"\b(show|see|view|check)\b.{0,24}\blog\b", low
        ):
            state = await ctx.tasks.run_sync(_load)
            return Reply(text=status_text(state, name, now))

        # Dose taken.
        if re.search(r"\b(done|taken|took|yes|yep|yeah|log|logged)\b", low):
            # Named past dates ("the 28th", "yesterday", "2026-08-01")
            # backfill those days instead of stamping today again.
            dates = _dates_named(text, now)
            if dates:

                def _log_dates(state):
                    for dstr in dates:
                        e = _entry(state, dstr, now)
                        e["dose"] = True
                        e["ts"] = now
                    return _streak(state["log"], now)

                streak = await ctx.tasks.run_sync(_mutate, _log_dates)
                self._mirror(
                    ctx, msg.chat_id,
                    f"[meds] dose backfilled for {', '.join(dates)}"
                    f" (streak {streak})",
                    {"dates": dates, "dose": True, "streak": streak},
                )
                days = f"{streak} day{'s' if streak != 1 else ''}"
                return Reply(text=(
                    f"Logged {name} for {', '.join(dates)}. Streak: {days}."
                ))

            def _log_dose(state):
                e = _entry(state, today, now)
                already = bool(e.get("dose"))
                e["dose"] = True
                e["ts"] = now
                return already, _streak(state["log"], now)

            already, streak = await ctx.tasks.run_sync(_mutate, _log_dose)
            self._mirror(ctx, msg.chat_id,
                         f"[meds] dose logged {today} (streak {streak})",
                         {"date": today, "dose": True, "streak": streak})
            days = f"{streak} day{'s' if streak != 1 else ''}"
            if already:
                return Reply(text=f"Already logged for today. Streak: {days}.")
            return Reply(text=f"Logged {name} for today. Streak: {days}.")

        return Reply(text=(
            f"I track your {name}: 'meds done' logs today's dose, "
            "'meds note <details>' logs a symptom note, 'meds status' shows "
            "the last 7 days."
        ))

    # -- scheduled job --------------------------------------------------------

    async def startup(self, ctx: Context) -> None:
        cfg = ctx.extras.get("meds")
        cfg = cfg if isinstance(cfg, dict) else {}
        if not cfg.get("enabled"):  # missing block == disabled
            _log.info("meds disabled - job not registered")
            return
        if ctx.scheduler is None:
            _log.info("meds: no scheduler - job not registered")
            return
        owner = ctx.config.imessage.chat_identifier
        name = str(cfg.get("name") or DEFAULT_NAME)
        until = str(cfg.get("watch_until") or "")
        watch_for = str(cfg.get("watch_for") or "")
        quiet = cfg.get("quiet_after_logged", True) is not False
        try:
            hour = int(cfg.get("hour", 9))
        except (TypeError, ValueError):
            hour = 9

        async def _checkin() -> None:
            try:
                if not owner:
                    return
                now = time.time()
                today = _today(now)

                def _stamp(state):
                    if state.get("last_sent_date") == today:
                        return False  # never twice in one local day
                    e = next((x for x in state["log"] if x.get("date") == today), None)
                    if quiet and e and e.get("dose"):
                        return False  # dose already logged - stay silent
                    state["last_sent_date"] = today
                    return True

                fresh = await ctx.tasks.run_sync(_mutate, _stamp)
                if fresh:
                    await ctx.notify(owner, Reply(
                        text=build_checkin(
                            name, _watch_active(until, today), watch_for)
                    ))
            except Exception as e:  # noqa: BLE001 - a check-in must never crash the loop
                _log.warning("meds check-in failed: %s", e)

        ctx.scheduler.register("meds_checkin", _checkin, at_hour=hour)
        _log.info("meds check-in registered %s",
                  log.kv(hour=hour, name=name, watch_until=until or "open"))
