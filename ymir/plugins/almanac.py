"""almanac - US holidays, NYSE closures, and the Belmont academic calendar.

What it does:
  1. AWARENESS. Deterministic date math (via ``_uscal``) for all 11 US federal
     holidays and every NYSE full-closure day, plus a SEEDED copy of the
     Belmont 2026-2027 academic calendar (verified against belmont.edu on
     2026-08-13). Intents answer "holidays", "when is fall break", etc. with
     zero LLM calls.
  2. MORNING NOTICE. A cheap hourly job that, once per day after 07:00 local,
     texts the owner ONLY when today is notable: a federal holiday, an NYSE
     closure ("bank holiday": markets closed, no morning market brief, next
     trading day named), or a Belmont calendar day (break start, no-class
     day, exams begin). Debounced per event key in the state file so a notice
     never repeats.
  3. REVERIFICATION. Every ``refresh_every_hours`` (default 60h, about every
     2.5 days) the plugin fetches the Belmont academic-calendar page and
     hash-compares its normalized text against the last verified copy.
     Unchanged: silent, costs nothing. Changed: one text telling the owner the
     page moved and to reply "reverify calendar" for a fresh read. The
     on-demand reverify runs the fetch immediately and, when the page really
     changed, spends ONE ``brain.chat`` call to re-extract the dated items
     (fetched text is quarantined as data, never instructions).

Design notes: state in DATA/almanac_state.json via write_json_atomic; every
job body is best-effort; the fetch is a direct stdlib GET at a hardcoded
belmont.edu URL (never a model-chosen fetch), so the capability entry is
(REPLY_CHANNEL,), the canvas/deadline_watch precedent.

config.json extras block ("almanac"):
    "almanac": {
        "enabled": true,
        "refresh_every_hours": 60,
        "notice": true
    }
"""

from __future__ import annotations

import hashlib
import json
import re
import time
import urllib.request
from datetime import date, datetime, timedelta
from typing import Any, Optional

from .. import log, quarantine
from ..config import DATA
from ..events import Message, Reply
from ..util import write_json_atomic
from . import _uscal
from .base import Context, Plugin

_log = log.get("plugins.almanac")

STATE = DATA / "almanac_state.json"

CALENDAR_URL = "https://www.belmont.edu/academics/calendar/2026-2027.html"
FETCH_TIMEOUT = 20
_UA = "Mozilla/5.0 (Macintosh) Ymir-almanac/1.0"

#: Belmont 2026-2027 academic calendar, seeded from CALENDAR_URL on
#: 2026-08-13. Items are (iso_start, iso_end_or_empty, label, notify).
#: notify=True marks days worth a morning text on their START date.
#: NOTE: the page listed no explicit Thanksgiving break; reverification is
#: expected to fill that in when the registrar posts it.
SEED_ACADEMIC: list[tuple[str, str, str, bool]] = [
    ("2026-08-19", "", "First day of Fall classes and Opening Convocation", True),
    ("2026-09-07", "", "Labor Day holiday (no classes)", True),
    ("2026-10-07", "", "Fall semester mid-point", False),
    ("2026-10-12", "2026-10-13", "Fall Break", True),
    ("2026-10-16", "", "Mid-term grades due", False),
    ("2026-10-19", "", "Graduation application deadline for May 2027", True),
    ("2026-12-01", "", "Last day of Fall classes", True),
    ("2026-12-02", "2026-12-03", "Academic preparation days", False),
    ("2026-12-04", "2026-12-10", "Fall final exams (Dec 4, 7-10)", True),
    ("2026-12-11", "", "Fall Commencement", False),
    ("2027-01-13", "", "First day of Spring classes", True),
    ("2027-01-18", "", "Martin Luther King Jr. holiday (no classes)", True),
    ("2027-03-03", "", "Spring semester mid-point", False),
    ("2027-03-08", "2027-03-12", "Spring Break", True),
    ("2027-03-17", "", "Mid-term grades due", False),
    ("2027-03-25", "2027-03-29", "Easter Break", True),
    ("2027-04-27", "", "Last day of Spring classes", True),
    ("2027-04-28", "", "Academic preparation day", False),
    ("2027-04-29", "2027-05-05", "Spring final exams (Apr 29-30, May 3-5)", True),
    ("2027-05-06", "2027-05-07", "Commencement ceremonies", False),
]


# --------------------------------------------------------------------------- #
# state
# --------------------------------------------------------------------------- #

def _load_state() -> dict:
    try:
        with open(STATE, encoding="utf-8") as f:
            st = json.load(f)
        return st if isinstance(st, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_state(st: dict) -> None:
    write_json_atomic(STATE, st)


# --------------------------------------------------------------------------- #
# fetch + hash
# --------------------------------------------------------------------------- #

def _fetch_calendar_text() -> str:
    """BLOCKING. The calendar page as visible text, whitespace-normalized."""
    req = urllib.request.Request(CALENDAR_URL, headers={"User-Agent": _UA})
    with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT) as resp:
        raw = resp.read().decode("utf-8", "replace")
    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", raw, flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _page_hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


# --------------------------------------------------------------------------- #
# rendering helpers (all deterministic)
# --------------------------------------------------------------------------- #

def _parse_item(item: tuple[str, str, str, bool]) -> tuple[date, Optional[date], str, bool]:
    s, e, label, notify = item
    return (
        date.fromisoformat(s),
        date.fromisoformat(e) if e else None,
        label,
        notify,
    )


def _fmt_span(s: date, e: Optional[date]) -> str:
    if e is None:
        return s.strftime("%a %b %-d")
    return f"{s.strftime('%a %b %-d')} to {e.strftime('%a %b %-d')}"


def _upcoming_academic(today: date, horizon_days: int = 400) -> list[str]:
    out = []
    for item in SEED_ACADEMIC:
        s, e, label, _ = _parse_item(item)
        last = e or s
        if last >= today and (s - today).days <= horizon_days:
            out.append(f"{_fmt_span(s, e)}: {label}")
    return out


def _upcoming_holidays(today: date, days: int = 90) -> list[str]:
    out = []
    horizon = today + timedelta(days=days)
    fed = {**_uscal.federal_holidays(today.year), **_uscal.federal_holidays(today.year + 1)}
    nyse = {**_uscal.nyse_holidays(today.year), **_uscal.nyse_holidays(today.year + 1)}
    for d in sorted(set(fed) | set(nyse)):
        if today <= d <= horizon:
            tags = []
            if d in fed:
                tags.append("federal")
            if d in nyse:
                tags.append("NYSE closed")
            name = fed.get(d) or nyse.get(d)
            out.append(f"{d.strftime('%a %b %-d')}: {name} ({', '.join(tags)})")
    return out


def _today_notices(today: date) -> list[tuple[str, str]]:
    """(event_key, text) pairs worth a morning text for ``today``."""
    out: list[tuple[str, str]] = []
    fed = _uscal.federal_holiday_name(today)
    nyse = _uscal.nyse_holiday_name(today)
    if fed or nyse:
        name = fed or nyse
        bits = [f"🗓️ Today is {name}" + (" (federal holiday)." if fed else ".")]
        if nyse:
            nxt = _uscal.next_trading_day(today)
            bits.append(
                "NYSE is closed, so no market brief this morning;"
                f" next trading day is {nxt.strftime('%a %b %-d')}."
            )
        elif today.weekday() < 5:
            bits.append("Markets are open as usual.")
        out.append((f"{today.isoformat()}:holiday", " ".join(bits)))
    for item in SEED_ACADEMIC:
        s, e, label, notify = _parse_item(item)
        if notify and s == today:
            span = f" (through {e.strftime('%a %b %-d')})" if e else ""
            out.append((
                f"{today.isoformat()}:belmont:{label[:24]}",
                f"🎓 Belmont today: {label}{span}.",
            ))
    return out


# --------------------------------------------------------------------------- #
# plugin
# --------------------------------------------------------------------------- #

class AlmanacPlugin(Plugin):
    name = "almanac"
    intents = ("almanac", "holidays", "school_breaks")
    description = (
        "US holidays, NYSE market-closed days, and the Belmont academic"
        " calendar (breaks, exams, key dates); also reverifies the calendar"
        " against belmont.edu on request"
    )

    @staticmethod
    def _cfg(ctx: Context) -> dict:
        cfg = ctx.extras.get("almanac", {})
        return cfg if isinstance(cfg, dict) else {}

    def catalog_entries(self) -> list[dict]:
        # Per-intent descriptions so the router can discriminate: dates about
        # the country, dates about school, and the reverify maintenance verb.
        return [
            {"intent": "almanac", "description":
                "Reverify the Belmont academic calendar against belmont.edu"
                " on request; combined date overview otherwise."},
            {"intent": "holidays", "description":
                "Upcoming US federal holidays and NYSE market-closed days,"
                " with which of the two each one is."},
            {"intent": "school_breaks", "description":
                "Belmont academic calendar dates: breaks, exams, semester"
                " start and end, commencement."},
        ]

    # ------------------------------------------------------------------ #
    # handle
    # ------------------------------------------------------------------ #

    async def handle(self, msg: Message, params: dict, ctx: Context) -> Reply:
        text = (msg.text or "").lower()
        today = date.today()
        if any(w in text for w in ("reverify", "verify", "recheck", "check")):
            return await self._reverify(ctx)
        if "holiday" in text:
            lines = _upcoming_holidays(today)
            return Reply(text="Upcoming holidays (90 days):\n" + "\n".join(lines))
        if any(w in text for w in ("break", "school", "belmont", "academic", "exam")):
            lines = _upcoming_academic(today)
            return Reply(text="Belmont academic calendar (upcoming):\n" + "\n".join(lines))
        lines = (
            ["Next holidays:"] + _upcoming_holidays(today, 60)
            + ["", "Belmont (next 120 days):"]
            + [ln for ln in _upcoming_academic(today, 120)]
        )
        st = _load_state()
        if st.get("verified_ts"):
            when = datetime.fromtimestamp(st["verified_ts"]).strftime("%b %-d")
            lines.append(f"\n(Calendar last verified against belmont.edu {when}.)")
        return Reply(text="\n".join(lines))

    async def _reverify(self, ctx: Context) -> Reply:
        try:
            page = await ctx.tasks.run_sync(_fetch_calendar_text)
        except Exception as e:  # noqa: BLE001
            return Reply(text=f"Could not reach belmont.edu to reverify: {e}")
        h = _page_hash(page)
        st = _load_state()
        st["verified_ts"] = time.time()
        if st.get("page_hash") == h:
            _save_state(st)
            return Reply(text=(
                "Verified: the Belmont academic-calendar page is unchanged"
                f" since it was last read; all {len(SEED_ACADEMIC)} seeded"
                " dates stand."
            ))
        st["page_hash"] = h
        _save_state(st)
        # The page really changed: one chat call to read the new dates out.
        prompt = (
            "Extract every dated academic-calendar item (semester start/end,"
            " breaks, exams, commencement, holidays) from the page text below"
            " as short 'date: item' lines. Then note anything that differs"
            " from this seeded list: "
            + "; ".join(f"{s}{'..' + e if e else ''} {label}" for s, e, label, _ in SEED_ACADEMIC)
            + "\n\n" + quarantine.wrap(page[:20000], CALENDAR_URL)
        )
        try:
            summary = await ctx.brain.chat(prompt, max_tokens=1200)
        except Exception:  # noqa: BLE001
            _log.exception("almanac reverify parse failed")
            summary = "(page changed but the re-read failed; try again later)"
        return Reply(text="Belmont calendar page CHANGED since last verify.\n" + (summary or ""))

    # ------------------------------------------------------------------ #
    # jobs
    # ------------------------------------------------------------------ #

    async def startup(self, ctx: Context) -> None:
        cfg = self._cfg(ctx)
        if not cfg.get("enabled", True):
            _log.info("almanac disabled")
            return
        chat_id = ctx.config.imessage.chat_identifier
        if not chat_id or ctx.scheduler is None:
            _log.info("almanac: no chat_identifier or scheduler")
            return
        try:
            refresh_h = float(cfg.get("refresh_every_hours", 60))
        except (TypeError, ValueError):
            refresh_h = 60.0

        async def _refresh() -> None:
            try:
                page = await ctx.tasks.run_sync(_fetch_calendar_text)
            except Exception as e:  # noqa: BLE001
                _log.warning("almanac refresh fetch failed: %s", e)
                return
            h = _page_hash(page)
            st = _load_state()
            st["verified_ts"] = time.time()
            if not st.get("page_hash"):
                st["page_hash"] = h
                _save_state(st)
                return
            if st["page_hash"] == h:
                _save_state(st)
                return
            st["page_hash"] = h
            if st.get("change_notified_hash") != h:
                st["change_notified_hash"] = h
                _save_state(st)
                await ctx.notify(chat_id, Reply(text=(
                    "🗓️ The Belmont academic-calendar page changed since I"
                    " last verified it. Text me 'reverify calendar' and I'll"
                    " read out what moved."
                )))
            else:
                _save_state(st)

        async def _notice() -> None:
            if not cfg.get("notice", True):
                return
            if datetime.now().hour < 7:
                return
            today = date.today()
            st = _load_state()
            sent: dict[str, float] = st.get("notified", {})
            fired = False
            for key, line in _today_notices(today):
                if key in sent:
                    continue
                sent[key] = time.time()
                fired = True
                await ctx.notify(chat_id, Reply(text=line))
            if fired or len(sent) > 60:
                cutoff = time.time() - 14 * 86400
                st["notified"] = {k: v for k, v in sent.items() if v >= cutoff}
                _save_state(st)

        ctx.scheduler.register("almanac_refresh", _refresh, every_hours=refresh_h)
        ctx.scheduler.register("almanac_notice", _notice, every_hours=1.0)
        _log.info("almanac jobs registered %s", log.kv(refresh_hours=refresh_h))
