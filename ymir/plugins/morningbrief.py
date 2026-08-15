"""morningbrief — one fused good-morning text from every source Ymir tracks.

Intent "morningbrief". Gathers, each source best-effort (a failure in one is
dropped, never fatal), all blocking work off the event loop via
ctx.tasks.run_sync:

  - Canvas deadlines (reuses canvas.build_briefing when creds are configured)
  - Apple Calendar today's events + incomplete Reminders (reuses icloud's
    AppleScript helpers)
  - SoundCloud tracks ported overnight (diffs data/soundcloud_seen.json
    against the snapshot kept in data/morningbrief_state.json)
  - Watchlist contents (watchlist._load / _fmt_item)
  - Nashville weather via Open-Meteo (keyless, urllib)

The raw material is then fused by ctx.brain.chat into ONE plain-text
iMessage (no markdown), ordered weather+top-thing, schedule, due&todo,
overnight music, bottom line, under ~180 words.

This brief cannot produce the "finished event reported as live" failure the
city-section briefs did: it has no place section and its system prompt already
forbids anything not in the notes. The one carve-out is the optional persona
good-news line, which is allowed to come from a bare WebSearch. That line must
now carry its source and publication date, and _build_brief deletes it if it
comes back undated or stale.

startup(): if enabled and an imessage chat_identifier + scheduler exist, a
daily job runs at the configured hour, builds the brief, and notifies the
self-chat. The same brief is available on demand via the "morningbrief"
intent.

config.json extras block ("morningbrief"):
    "morningbrief": {
        "enabled": true,
        "hour": 7,
        "weather_lat": 36.1627,
        "weather_lon": -86.7816,
        "canvas_days": 7,
        "include": ["weather", "schedule", "canvas", "music", "watchlist"]
    }
"""

from __future__ import annotations

import json
import time
import urllib.parse
import urllib.request
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Optional

from .. import log, persona
from ..config import DATA
from ..events import Message, Reply
from ..util import write_json_atomic
from .base import Context, Plugin

# Reused, unmodified, from sibling plugins.
from . import _recency
from . import canvas as _canvas
from . import lifeplan as _lifeplan
from . import watchlist as _watchlist
from .icloud import _CAL_EVENTS, _REMINDERS, AutomationDenied, _osa_app
from .soundcloud_watch import STATE as _SC_SEEN

_log = log.get("plugins.morningbrief")

STATE = DATA / "morningbrief_state.json"

# Nashville, TN.
DEFAULT_LAT = 36.1627
DEFAULT_LON = -86.7816
WEATHER_TIMEZONE = "America/Chicago"
WEATHER_TIMEOUT = 12

# All the sources we know how to gather; the include list filters this.
ALL_SOURCES = ("weather", "schedule", "canvas", "plan", "music", "watchlist", "quant")


# --------------------------------------------------------------------------- #
# state — the overnight SoundCloud snapshot
# --------------------------------------------------------------------------- #

def _load_state() -> dict[str, Any]:
    """Read morningbrief_state.json; {} on any error (missing/corrupt)."""
    try:
        raw = json.loads(STATE.read_text())
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _save_state(state: dict[str, Any]) -> None:
    try:
        write_json_atomic(STATE, state)
    except OSError:
        _log.exception("could not persist morningbrief state")


def _sc_seen() -> set[str]:
    """The set of SoundCloud like-URLs the watcher has ported so far."""
    try:
        raw = json.loads(_SC_SEEN.read_text())
    except (OSError, ValueError):
        return set()
    return set(raw) if isinstance(raw, list) else set()


def _overnight_music() -> str:
    """New SoundCloud tracks since the last brief. Blocking-free but disk I/O.

    Diffs the current soundcloud_seen.json against the snapshot stored in
    morningbrief_state.json, then advances the snapshot. First run baselines
    silently (never claims tracks landed on the very first brief).
    """
    seen = _sc_seen()
    state = _load_state()
    prev = state.get("sc_seen")

    if not isinstance(prev, list):
        # First brief: baseline, don't invent overnight ports.
        state["sc_seen"] = sorted(seen)
        _save_state(state)
        return ""

    new = sorted(seen - set(prev))
    state["sc_seen"] = sorted(seen)
    _save_state(state)

    if not new:
        return ""
    n = len(new)
    plural = "track" if n == 1 else "tracks"
    return f"{n} new {plural} ported overnight into Apple Music (PortedByYmir)."


# --------------------------------------------------------------------------- #
# weather — Open-Meteo, keyless, stdlib urllib
# --------------------------------------------------------------------------- #

def _weather(lat: float, lon: float) -> str:
    """Today's Nashville forecast in Fahrenheit. Blocking — run via run_sync."""
    params = {
        "latitude": lat,
        "longitude": lon,
        "current": "temperature_2m,weather_code",
        "daily": "temperature_2m_max,temperature_2m_min,precipitation_probability_max,weather_code",
        "temperature_unit": "fahrenheit",
        "timezone": WEATHER_TIMEZONE,
        "forecast_days": 1,
    }
    url = "https://api.open-meteo.com/v1/forecast?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=WEATHER_TIMEOUT) as r:
        data = json.loads(r.read().decode("utf-8"))

    cur = data.get("current") or {}
    daily = data.get("daily") or {}

    def _first(seq):
        return seq[0] if isinstance(seq, list) and seq else None

    now_t = cur.get("temperature_2m")
    hi = _first(daily.get("temperature_2m_max"))
    lo = _first(daily.get("temperature_2m_min"))
    pop = _first(daily.get("precipitation_probability_max"))
    code = cur.get("weather_code")
    if code is None:
        code = _first(daily.get("weather_code"))

    bits = []
    desc = _WEATHER_CODES.get(code)
    if desc:
        bits.append(desc)
    if now_t is not None:
        bits.append(f"now {round(now_t)}F")
    if hi is not None and lo is not None:
        bits.append(f"high {round(hi)}F / low {round(lo)}F")
    if pop is not None:
        bits.append(f"{round(pop)}% chance of precip")
    return "Nashville: " + ", ".join(bits) + "." if bits else ""


# WMO weather-code -> short phrase (only the buckets we care to name).
_WEATHER_CODES = {
    0: "clear",
    1: "mostly clear",
    2: "partly cloudy",
    3: "overcast",
    45: "foggy",
    48: "foggy",
    51: "light drizzle",
    53: "drizzle",
    55: "heavy drizzle",
    61: "light rain",
    63: "rain",
    65: "heavy rain",
    66: "freezing rain",
    67: "freezing rain",
    71: "light snow",
    73: "snow",
    75: "heavy snow",
    77: "snow grains",
    80: "rain showers",
    81: "rain showers",
    82: "heavy rain showers",
    85: "snow showers",
    86: "snow showers",
    95: "thunderstorms",
    96: "thunderstorms with hail",
    99: "thunderstorms with hail",
}


# --------------------------------------------------------------------------- #
# schedule — today's Calendar events + incomplete Reminders (icloud helpers)
# --------------------------------------------------------------------------- #

def _todays_events() -> str:
    """Today's Apple Calendar events via icloud's _CAL_EVENTS AppleScript.

    _CAL_EVENTS returns events for the next N days ("cal | summary | start");
    with days=1 the window is roughly today, which is what we want for a
    morning brief. Blocking — run via run_sync. Raises AutomationDenied /
    RuntimeError, which the caller treats as best-effort.
    """
    return (_osa_app("Calendar", _CAL_EVENTS, "1") or "").strip()


def _reminders() -> str:
    """Incomplete Apple Reminders via icloud's _REMINDERS AppleScript."""
    return (_osa_app("Reminders", _REMINDERS) or "").strip()


# --------------------------------------------------------------------------- #
# watchlist
# --------------------------------------------------------------------------- #

# --------------------------------------------------------------------------- #
# plan — the standing operating plan (lifeplan.py owns the parsing)
# --------------------------------------------------------------------------- #

def _plan_text(extras: dict) -> str:
    """The plan block for the brief. Blocking (disk) — run via run_sync.

    The plan lives in iCloud, so a missing/not-yet-downloaded file is an
    ordinary outcome: lifeplan.read_plan returns '' and this source drops
    out of the brief like any other.
    """
    return _lifeplan.plan_material(_lifeplan.read_plan(_lifeplan.plan_path(extras)))


def _watchlist_text() -> str:
    """A compact rendering of the current watchlist, reusing watchlist helpers."""
    items = _watchlist._load()
    if not items:
        return ""
    return "\n".join(_watchlist._fmt_item(it) for it in items)


# --------------------------------------------------------------------------- #
# quant — compact market numbers from local caches (zero LLM calls; the only
# network is _pricecache incremental refreshes and one keyless F&G fetch)
# --------------------------------------------------------------------------- #

FEAR_GREED_URL = "https://production.dataviz.cnn.io/index/fearandgreed/graphdata"

# CNN's five known rating labels. The rating is the one remote free-text
# string that would otherwise land verbatim in the LLM fuse prompt (whose
# system prompt says "quote market numbers exactly as provided"), so it is
# whitelisted here — never passed through raw.
_FG_RATINGS = frozenset(
    {"extreme fear", "fear", "neutral", "greed", "extreme greed"}
)


def parse_fear_greed(raw: str) -> Optional[tuple]:
    """CNN graphdata JSON -> (score:int, rating:str), None on any surprise.
    The rating is normalized and whitelisted to CNN's five labels; anything
    off-vocabulary keeps the numeric score with rating 'n/a'."""
    try:
        node = json.loads(raw)["fear_and_greed"]
        score = int(round(float(node["score"])))
        rating = str(node["rating"]).strip().lower()
    except (ValueError, TypeError, KeyError):
        return None
    if rating not in _FG_RATINGS:
        rating = "n/a"
    return score, rating


def insider_recent_total(state: Any, days: int, today: date) -> int:
    """Count insider P/S rows within `days` across insiders.py's state file
    ({SYM: {rows: [{date,...}]}}), tolerantly — schema drift returns 0."""
    if not isinstance(state, dict):
        return 0
    cutoff = (today - timedelta(days=days)).isoformat()
    n = 0
    for entry in state.values():
        if not isinstance(entry, dict):
            continue
        for row in entry.get("rows") or []:
            if isinstance(row, dict) and str(row.get("date") or "")[:10] >= cutoff:
                n += 1
    return n


def congress_recent_total(state: Any, days: int, today: date) -> int:
    """Count congress filings within `days` from congress.py's state file —
    the REAL persisted shape: {'docs': {doc_id: {'filing_date': ...}}}.
    (An earlier reader consumed a 'filings' list no producer ever wrote, so
    the congress line could never render.) Schema drift returns 0."""
    if not isinstance(state, dict) or not isinstance(state.get("docs"), dict):
        return 0
    cutoff = (today - timedelta(days=days)).isoformat()
    n = 0
    for doc in state["docs"].values():
        if isinstance(doc, dict) and str(doc.get("filing_date") or "")[:10] >= cutoff:
            n += 1
    return n


VALUEWATCH_MAX_AGE_S = 3 * 86_400


def bargain_count_fresh(state: Any, now: float | None = None) -> int:
    """valuewatch's bargain_count, but only while its 'updated' stamp is
    under 3 days old. A total scoring outage preserves the old stamp
    (valuewatch.evaluate), so a frozen monitor ages out of the brief here
    instead of serving a months-old count as today's market temperature."""
    if not isinstance(state, dict):
        return 0
    updated = state.get("updated")
    if not isinstance(updated, (int, float)):
        return 0
    try:
        bc = int(state.get("bargain_count") or 0)
    except (TypeError, ValueError):
        return 0
    now = time.time() if now is None else now
    if bc <= 0 or now - float(updated) > VALUEWATCH_MAX_AGE_S:
        return 0
    return bc


def format_quant(parts: dict) -> str:
    """Render the numeric block. Every key optional; empty input -> ''."""
    lines: list[str] = []
    for sym, close, pct in parts.get("moves") or []:
        lines.append(f"{sym} {close:.2f} ({pct:+.1f}%)")
    fg = parts.get("fear_greed")
    if fg:
        lines.append(f"Fear&Greed {fg[0]} ({fg[1]})")
    bc = parts.get("bargain_count")
    if bc:
        plural = "name" if bc == 1 else "names"
        lines.append(f"{bc} watchlist {plural} in the Graham bargain zone")
    ins = parts.get("insider_7d")
    if ins:
        lines.append(f"{ins} insider filings this week on watched names")
    cg = parts.get("congress_7d")
    if cg:
        lines.append(f"{cg} congress filings this week on watched names")
    ml = parts.get("ml")
    if ml and ml.get("n_buys"):
        stale = " STALE" if ml.get("stale") else ""
        lines.append(
            f"{ml['n_buys']} model buy-candidates (as of {ml.get('as_of')}){stale}"
        )
    ledger = parts.get("ledger_n")
    if ledger:
        lines.append(f"{ledger} picks on the ledger awaiting their scoreboard")
    return "\n".join(lines)


def _quant_material(extras: dict) -> str:
    """Assemble the quant block. Blocking — run via run_sync. Each input is
    best-effort; a missing sibling plugin or a dead endpoint just drops its
    line, mirroring how every other morningbrief source degrades."""
    from . import _pricecache, _signalstore
    from . import watchlist as _wl

    parts: dict = {}

    syms = ["SPY"]
    try:
        syms += [
            str(it.get("query") or "").upper()
            for it in _wl._load()
            if it.get("type") == "ticker"
        ]
    except Exception:  # noqa: BLE001
        pass
    moves = []
    for sym in dict.fromkeys(s for s in syms if s):
        try:
            bars = _pricecache.refresh(sym)
            if len(bars) >= 2 and bars[-2][1] > 0:
                moves.append(
                    (sym, bars[-1][1], (bars[-1][1] / bars[-2][1] - 1.0) * 100.0)
                )
        except Exception:  # noqa: BLE001
            continue
    if moves:
        parts["moves"] = moves

    try:
        # CNN 418s plain HTTP clients ("I'm a teapot. You're a bot.") — ride
        # _pricecache's curl_cffi browser impersonation like the Yahoo fetches.
        r = _pricecache._get(FEAR_GREED_URL)
        if r.status_code == 200:
            parts["fear_greed"] = parse_fear_greed(r.text)
    except Exception:  # noqa: BLE001
        pass

    def _read(path: Path) -> Any:
        try:
            return json.loads(path.read_text())
        except (OSError, ValueError):
            return None

    bc = bargain_count_fresh(_read(DATA / "valuewatch_state.json"))
    if bc:
        parts["bargain_count"] = bc

    ins = insider_recent_total(_read(DATA / "insiders_state.json"), 7, date.today())
    if ins:
        parts["insider_7d"] = ins

    cg = congress_recent_total(_read(DATA / "congress_state.json"), 7, date.today())
    if cg:
        parts["congress_7d"] = cg

    mlcfg = extras.get("mlsignals", {}) or {}
    repo = str(mlcfg.get("repo") or "").strip()
    if repo:
        try:
            from . import mlsignals as _ml

            sig = _ml.read_latest_signals(Path(repo).expanduser())
            if sig:
                parts["ml"] = {
                    "as_of": str(sig.get("as_of_date")),
                    "stale": bool(sig.get("stale")),
                    "n_buys": len(sig.get("buys") or []),
                }
        except Exception:  # noqa: BLE001
            pass

    try:
        n = len(_signalstore.load_rows())
        if n:
            parts["ledger_n"] = n
    except Exception:  # noqa: BLE001
        pass

    return format_quant(parts)


# --------------------------------------------------------------------------- #
# gather — every source, each wrapped so one failure never sinks the brief
# --------------------------------------------------------------------------- #

async def _gather(ctx: Context, include: tuple[str, ...]) -> dict[str, str]:
    """Collect raw material from each enabled source. Best-effort throughout."""
    run = ctx.tasks.run_sync
    mb = ctx.extras.get("morningbrief", {}) or {}
    out: dict[str, str] = {}

    async def _safe(key: str, coro):
        try:
            val = await coro
        except AutomationDenied as e:
            _log.info("morningbrief: %s skipped — automation denied (%s)", key, e.app)
            return
        except Exception as e:  # noqa: BLE001 — a dead source is dropped, not fatal
            _log.info("morningbrief: %s failed: %s", key, e)
            return
        if val and str(val).strip():
            out[key] = str(val).strip()

    if "weather" in include:
        try:
            lat = float(mb.get("weather_lat", DEFAULT_LAT))
            lon = float(mb.get("weather_lon", DEFAULT_LON))
        except (TypeError, ValueError):
            lat, lon = DEFAULT_LAT, DEFAULT_LON
        await _safe("weather", run(_weather, lat, lon))

    if "schedule" in include:
        await _safe("calendar", run(_todays_events))
        await _safe("reminders", run(_reminders))

    if "canvas" in include:
        ccfg = ctx.extras.get("canvas", {})
        ccfg = ccfg if isinstance(ccfg, dict) else {}
        base = str(ccfg.get("base_url") or "").strip()
        token = str(ccfg.get("token") or "").strip()
        if base and token:
            try:
                days = int(mb.get("canvas_days") or ccfg.get("days") or 7)
            except (TypeError, ValueError):
                days = 7
            # build_briefing never raises and returns ENABLE_MESSAGE when
            # unconfigured; we've already gated on creds so that won't happen.
            await _safe("canvas", run(_canvas.build_briefing, ccfg, days))

    if "plan" in include and _lifeplan.enabled(ctx.extras):
        await _safe("plan", run(_plan_text, ctx.extras))

    if "music" in include:
        await _safe("music", run(_overnight_music))

    if "watchlist" in include:
        await _safe("watchlist", run(_watchlist_text))

    if "quant" in include:
        await _safe("quant", run(_quant_material, ctx.extras))

    return out


# --------------------------------------------------------------------------- #
# fuse — one plain-text message via the brain
# --------------------------------------------------------------------------- #

_SYSTEM = (
    "You are Ymir writing a single good-morning text message to your user. "
    "You are given raw notes from several sources. Fuse them into ONE concise "
    "plain-text message — no markdown, no bullet symbols, no headers, no emoji "
    "spam. Under ~180 words. Order it: (1) one line with the weather and the "
    "single most important thing today, (2) today's schedule, (3) what's due "
    "and to-do, (4) any music ported overnight, then market numbers if given "
    "(quote them exactly as provided — never recompute or embellish), "
    "(5) a one-line bottom line. "
    "Skip any section that has no material — do not mention missing data or "
    "that a source was empty. Warm but brief; write like a sharp assistant, "
    "not a report. Do not invent anything not in the notes."
    "\n\n"
    "If the notes include his standing operating plan, it is the spine of "
    "the message, not another section. Name the current milestone and how "
    "long is left in the opening line, and make the bottom line ONE specific "
    "action that moves it — small enough to finish today, and realistic for "
    "the day his schedule shows. Quote the milestone and its timing exactly "
    "as given; never invent a milestone, a date, or a day count. If it says "
    "a milestone is overdue, say so once, plainly, and move on."
)

# Optional persona good-news line — folded into the SAME fuse call (never a
# new one). The fuse call already has WebSearch on the cc backend, so the one
# permitted exception to the no-invention rule stays web-grounded.
#
# It is the ONLY line in this brief that is not drawn from the gathered notes,
# so it is the only place the fabricated-as-current failure can enter here.
# It therefore carries the dating requirement, and _build_brief drops the line
# outright if it comes back without a current date: the marker makes it the one
# line a filter can find without guessing at the shape of the rest.
_GOOD_NEWS_ADDON = (
    "One exception to the no-invention rule, just before the bottom line: "
    + persona.GOOD_NEWS_INSTRUCTION
    + " You may use WebSearch for this one line; if the search fails, skip"
    " the line silently. "
    + _recency.GOOD_NEWS_DATING + " " + _recency.TENSE_RULE
)

#: The marker persona.GOOD_NEWS_INSTRUCTION tells the model to start that line
#: with. Kept here as a constant because the filter below keys on it.
GOOD_NEWS_MARKER = "🌤"


def _system_for(extras: dict) -> str:
    """The fuse system prompt, with the good-news addon when config-gated on."""
    if persona.good_news_enabled(extras):
        return _SYSTEM + "\n\n" + _GOOD_NEWS_ADDON
    return _SYSTEM


async def _build_brief(ctx: Context) -> str:
    include = _include(ctx)
    material = await _gather(ctx, include)
    if not material:
        return "Good morning. Nothing on the radar right now — quiet day."

    order = ["weather", "calendar", "reminders", "canvas", "plan", "music", "watchlist", "quant"]
    labels = {
        "plan": "His standing operating plan (repeat the milestone every morning)",
        "weather": "Weather",
        "calendar": "Today's calendar events",
        "reminders": "Open reminders",
        "canvas": "Canvas deadlines",
        "music": "Music ported overnight",
        "watchlist": "Watchlist",
        "quant": "Market numbers (already verified — quote as given)",
    }
    parts = []
    for key in order:
        if key in material:
            parts.append(f"[{labels[key]}]\n{material[key]}")
    notes = "\n\n".join(parts)

    today = time.strftime("%A, %B %d")
    prompt = (
        f"Today is {today}. Write the morning brief from these notes:\n\n{notes}"
    )
    text = await ctx.brain.chat(prompt, system=_system_for(ctx.extras), max_tokens=600)
    text = (text or "").strip() or "Good morning."
    # Everything else in this brief comes from the gathered notes, so the
    # good-news line is the only one that can be an undated web recollection.
    # The prompt asks it to carry a date; this is the layer that holds when it
    # does not (the same reason kinbrief._strip_meta exists).
    text = _recency.strip_marked_undated(text, GOOD_NEWS_MARKER) or "Good morning."

    # Auto-file the brief to iCloud Briefs/<date>.txt (best-effort; never fatal).
    try:
        from .. import icloudfiler
        if icloudfiler.enabled(ctx.extras):
            date = time.strftime("%Y-%m-%d")
            await ctx.tasks.run_sync(icloudfiler.file_brief, text, date)
    except Exception as e:  # noqa: BLE001 — iCloud must never sink the brief
        _log.info("morningbrief: icloud file_brief failed: %s", e)

    return text


def _include(ctx: Context) -> tuple[str, ...]:
    mb = ctx.extras.get("morningbrief", {}) or {}
    raw = mb.get("include")
    if isinstance(raw, list) and raw:
        chosen = tuple(s for s in raw if s in ALL_SOURCES)
        if chosen:
            return chosen
    return ALL_SOURCES


# --------------------------------------------------------------------------- #
# plugin
# --------------------------------------------------------------------------- #

class MorningBriefPlugin(Plugin):
    name = "morningbrief"
    intents = ("morningbrief",)
    description = (
        "Morning brief — one fused good-morning summary of weather, today's"
        " calendar/reminders, Canvas deadlines, overnight-ported music, and"
        " your watchlist (\"morning brief\", \"what's my day look like\")."
    )
    timeout = 300.0

    @staticmethod
    def _cfg(ctx: Context) -> dict:
        cfg = ctx.extras.get("morningbrief", {})
        return cfg if isinstance(cfg, dict) else {}

    async def handle(self, msg: Message, params: dict, ctx: Context) -> Reply:
        text = await _build_brief(ctx)
        return Reply(text=text)

    async def startup(self, ctx: Context) -> None:
        cfg = self._cfg(ctx)
        if not cfg.get("enabled"):
            _log.info("morningbrief disabled — daily job not registered")
            return
        chat_id = ctx.config.imessage.chat_identifier
        if not chat_id or ctx.scheduler is None:
            _log.info("morningbrief: no chat_identifier or scheduler — daily job not registered")
            return
        try:
            hour = int(cfg.get("hour", 7))
        except (TypeError, ValueError):
            hour = 7

        async def _daily() -> None:
            text = await _build_brief(ctx)
            if text:
                await ctx.notify(chat_id, Reply(text=text))

        ctx.scheduler.register("morningbrief_daily", _daily, at_hour=hour)
        _log.info("morningbrief daily job registered %s", log.kv(hour=hour))
