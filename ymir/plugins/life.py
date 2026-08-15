"""Life plugin — three tiny personal trackers.

Intents: "health", "reading", "habit". State persists to data/life.json:
    {"health": [ {ts, note} ],
     "reading": [ {title, added, done, done_ts} ],
     "habits": { "<name>": ["YYYY-MM-DD", ...] }}

  health:
    "logged a workout" / "ran 3 miles"   -> append a dated entry
    "workouts this week"                 -> weekly summary
  reading:
    "add Dune to my reading list"        -> append (unread)
    "reading list"                       -> list, unread first
    "finished Dune"                      -> mark done
  habit:
    "did meditation today"               -> mark the habit done for today
    "habit streak" / "meditation streak" -> current streaks

Optional morning nudge job registered in startup() when
ctx.extras["life"]["nudge_hour"] is set — it notifies about habits not yet
done today. All file IO runs through ctx.tasks.run_sync with atomic writes.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Any, Optional

from .. import log
from ..config import DATA
from ..events import Message, Reply
from ..util import write_json_atomic
from .base import Context, Plugin

_log = log.get("plugins.life")

LIFE_PATH = DATA / "life.json"
HEALTH_STATE = DATA / "health_monitor.json"
WORKOUTS_SEEN = DATA / "workouts_seen.json"

# Where a health-export app (e.g. "Health Auto Export") drops metric files in
# iCloud Drive. HealthKit itself is encrypted and not file-readable, so Ymir
# monitors the export folder instead. Overridable via config life.health_dir.
ICLOUD = Path.home() / "Library" / "Mobile Documents" / "com~apple~CloudDocs"
DEFAULT_HEALTH_DIR = ICLOUD / "HealthAutoExport"

_EMPTY = {"health": [], "reading": [], "habits": {}}


# --------------------------------------------------------------------------- #
# storage
# --------------------------------------------------------------------------- #

def _load() -> dict[str, Any]:
    try:
        raw = json.loads(LIFE_PATH.read_text())
    except (OSError, ValueError):
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    return {
        "health": raw.get("health") if isinstance(raw.get("health"), list) else [],
        "reading": raw.get("reading") if isinstance(raw.get("reading"), list) else [],
        "habits": raw.get("habits") if isinstance(raw.get("habits"), dict) else {},
    }


def _save(state: dict[str, Any]) -> None:
    LIFE_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(LIFE_PATH.parent), prefix=".life.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(state, f, indent=2, sort_keys=True)
        os.replace(tmp, str(LIFE_PATH))
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


# --------------------------------------------------------------------------- #
# dates
# --------------------------------------------------------------------------- #

def _today() -> str:
    return time.strftime("%Y-%m-%d", time.localtime())


def _week_start_ts() -> float:
    lt = time.localtime()
    midnight = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
    return midnight - lt.tm_wday * 86400


# --------------------------------------------------------------------------- #
# health
# --------------------------------------------------------------------------- #

def _health_text_summary(metrics: dict, act: dict) -> str:
    """A clean, natural text-message summary of vitals + activity + sleep,
    with a one-line takeaway — not a raw metric dump."""
    m = metrics or {}
    a = act or {}
    parts = []

    hr = m.get("heart_rate")
    rhr = m.get("resting_heart_rate")
    hrv = m.get("heart_rate_variability")
    spo2 = m.get("blood_oxygen_saturation")
    if hr:
        parts.append(f"heart rate ~{hr:.0f}")
    if rhr:
        parts.append(f"resting HR {rhr:.0f}")
    if hrv:
        parts.append(f"HRV {hrv:.0f}")
    if spo2:
        parts.append(f"blood O₂ {spo2:.0f}%")

    sleep = a.get("sleep_hours")
    steps = a.get("steps") or m.get("step_count")
    ex = a.get("exercise_min")
    move = a.get("move_kcal")
    life_parts = []
    if sleep:
        life_parts.append(f"slept {sleep:.1f}h")
    if steps:
        life_parts.append(f"{steps:,.0f} steps")
    if ex:
        life_parts.append(f"{ex:.0f} min exercise")
    if move:
        life_parts.append(f"{move:.0f} move cal")

    # one-line takeaway from the recovery signals
    take = "Looking solid."
    if hrv and hrv < 25:
        take = "HRV's low — recovery looks rough, take it easy."
    elif rhr and rhr > 75:
        take = "Resting HR's up — maybe an easy day."
    elif sleep and sleep < 6:
        take = f"Only {sleep:.1f}h of sleep — go gentle today."
    elif spo2 and spo2 < 94:
        take = "Blood O₂ a bit low — keep an eye on it."
    elif hrv and hrv >= 55 and (not sleep or sleep >= 7):
        take = "Recovery looks great — good to push."

    body = "🩺 "
    if parts:
        body += ", ".join(parts).capitalize() + "."
    if life_parts:
        body += (" " if parts else "") + " · ".join(life_parts) + "."
    if not parts and not life_parts:
        body += "no readings synced yet."
    body += "\n" + take
    return body


def _health_log(note: str) -> Reply:
    state = _load()
    note = note.strip() or "workout"
    state["health"].append({"ts": time.time(), "note": note})
    _save(state)
    return Reply(text=f"Logged: {note}.")


def _health_summary() -> Reply:
    state = _load()
    start = _week_start_ts()
    week = [e for e in state["health"] if float(e.get("ts") or 0) >= start]
    if not week:
        return Reply(text="No workouts logged this week yet. Go move a little.")
    lines = [f"Workouts this week: {len(week)}"]
    for e in week:
        day = time.strftime("%a", time.localtime(float(e.get("ts") or 0)))
        lines.append(f"  {day}: {e.get('note')}")
    return Reply(text="\n".join(lines))


# --------------------------------------------------------------------------- #
# reading
# --------------------------------------------------------------------------- #

def _reading_add(title: str) -> Reply:
    title = title.strip().strip('"').strip("'").strip()
    if not title:
        return Reply(text="What should I add to your reading list?")
    state = _load()
    for b in state["reading"]:
        if str(b.get("title") or "").lower() == title.lower():
            return Reply(text=f"'{title}' is already on your reading list.")
    state["reading"].append({"title": title, "added": time.time(), "done": False})
    _save(state)
    return Reply(text=f"Added '{title}' to your reading list.")


def _reading_list() -> Reply:
    state = _load()
    books = state["reading"]
    if not books:
        return Reply(text="Your reading list is empty. Try: add Dune to my reading list.")
    unread = [b for b in books if not b.get("done")]
    done = [b for b in books if b.get("done")]
    lines = ["Reading list:"]
    for b in unread:
        lines.append(f"  [ ] {b.get('title')}")
    for b in done:
        lines.append(f"  [x] {b.get('title')}")
    return Reply(text="\n".join(lines))


def _reading_done(title: str) -> Reply:
    title = title.strip().strip('"').strip("'").strip()
    state = _load()
    for b in state["reading"]:
        if str(b.get("title") or "").lower() == title.lower():
            if b.get("done"):
                return Reply(text=f"'{b['title']}' is already marked done.")
            b["done"] = True
            b["done_ts"] = time.time()
            _save(state)
            return Reply(text=f"Nice — marked '{b['title']}' as finished.")
    return Reply(text=f"'{title}' isn't on your reading list.")


# --------------------------------------------------------------------------- #
# habits
# --------------------------------------------------------------------------- #

def _habit_mark(name: str) -> Reply:
    name = name.strip().lower()
    if not name:
        return Reply(text="Which habit did you do?")
    state = _load()
    days = state["habits"].setdefault(name, [])
    today = _today()
    if today in days:
        return Reply(text=f"Already logged '{name}' today. Streak: {_streak(days)} days.")
    days.append(today)
    days.sort()
    _save(state)
    return Reply(text=f"Done: {name} for today. Streak: {_streak(days)} days.")


def _streak(days: list[str]) -> int:
    """Count consecutive days ending today (or yesterday) with a completion."""
    if not days:
        return 0
    have = set(days)
    # anchor: today if done, else yesterday (so a not-yet-done-today day
    # doesn't zero out a real streak).
    now = time.time()
    if _today() in have:
        cursor = now
    else:
        cursor = now - 86400
        if time.strftime("%Y-%m-%d", time.localtime(cursor)) not in have:
            return 0
    count = 0
    while time.strftime("%Y-%m-%d", time.localtime(cursor)) in have:
        count += 1
        cursor -= 86400
    return count


def _habit_streaks(name: Optional[str]) -> Reply:
    state = _load()
    habits = state["habits"]
    if not habits:
        return Reply(text="No habits tracked yet. Try: did meditation today.")
    if name:
        name = name.strip().lower()
        days = habits.get(name)
        if not days:
            return Reply(text=f"No '{name}' habit yet. Try: did {name} today.")
        return Reply(text=f"{name}: {_streak(days)} day streak ({len(days)} total).")
    lines = ["Habit streaks:"]
    for h, days in sorted(habits.items()):
        lines.append(f"  {h}: {_streak(days)} days ({len(days)} total)")
    return Reply(text="\n".join(lines))


def _habits_pending_today() -> list[str]:
    state = _load()
    today = _today()
    return sorted(h for h, days in state["habits"].items() if today not in (days or []))


# --------------------------------------------------------------------------- #
# routing
# --------------------------------------------------------------------------- #

_MILES_RE = re.compile(r"\bran\b|\bwalked\b|\bworkout\b|\bgym\b|\blift", re.IGNORECASE)


def _route(text: str, intent: str) -> tuple[str, str]:
    """Return (action, arg). action is namespaced, e.g. 'health.log'."""
    t = (text or "").strip()
    low = t.lower()

    # health
    if intent == "health" or _MILES_RE.search(low) or "workout" in low:
        if re.search(r"\bworkouts?\b.*\b(week|this week|summary)\b", low) or \
           re.search(r"\b(summary|how many workouts|workouts this week)\b", low):
            return "health.summary", ""
        return "health.log", t

    # reading
    if intent == "reading" or "reading list" in low or "read" in low:
        m = re.search(r"\b(?:finished|done with|read)\s+(.+)$", t, re.IGNORECASE)
        if m and "reading list" not in low:
            return "reading.done", m.group(1)
        m = re.search(r"\badd\s+(.+?)\s+to\s+(?:my\s+)?reading list\b", t, re.IGNORECASE)
        if m:
            return "reading.add", m.group(1)
        if re.search(r"\breading list\b|\bwhat.*reading\b|\bmy books\b", low):
            return "reading.list", ""
        # "add <x>" bare under reading intent
        m = re.search(r"\badd\s+(.+)$", t, re.IGNORECASE)
        if m:
            return "reading.add", m.group(1)
        return "reading.list", ""

    # habit
    m = re.search(r"\b(?:did|finished|completed)\s+(.+?)\s+today\b", t, re.IGNORECASE)
    if m:
        return "habit.mark", m.group(1)
    m = re.search(r"\b(.+?)\s+streak\b", t, re.IGNORECASE)
    if m and m.group(1).strip().lower() not in ("habit", "the", "my"):
        return "habit.streak", m.group(1)
    if re.search(r"\bhabit streaks?\b|\bstreaks?\b", low):
        return "habit.streak", ""
    m = re.search(r"\b(?:did|do)\s+(.+)$", t, re.IGNORECASE)
    if m:
        return "habit.mark", re.sub(r"\btoday\b", "", m.group(1), flags=re.IGNORECASE)
    return "habit.mark", t


# --------------------------------------------------------------------------- #
# plugin
# --------------------------------------------------------------------------- #

# --------------------------------------------------------------------------- #
# iCloud health monitoring — reads exported HealthKit metrics hourly
# --------------------------------------------------------------------------- #

def _health_dir(cfg: dict) -> Path:
    d = cfg.get("health_dir")
    return Path(d).expanduser() if d else DEFAULT_HEALTH_DIR


# Health Auto Export also produces per-metric CSVs (e.g. WHOOP source), named
# "<Workout>-<Metric>-<timestamp>.csv" with columns Date/Time, Min, Max, Avg.
# Map those metric names to Ymir's normalized keys used by _ALERTS.
_CSV_METRIC_MAP = {
    "heart rate": "heart_rate",
    "resting heart rate": "resting_heart_rate",
    "heart rate recovery": "heart_rate_recovery",
    "heart rate variability": "heart_rate_variability",
    "respiratory rate": "respiratory_rate",
    "blood oxygen saturation": "blood_oxygen_saturation",
    "body temperature": "body_temperature",
    "step count": "step_count",
    "active energy": "active_energy",
    "resting energy": "resting_energy",
    "walking + running distance": "walking_running_distance",
    "flights climbed": "flights_climbed",
}


def _read_health_csvs(directory: Path) -> dict[str, float]:
    """Read the newest CSV per metric type and return the latest value each.

    Handles the "<workout>-<Metric>-<ts>.csv" naming with Date/Time + Avg (or
    Min/Max/qty) columns. For each metric keeps the most recent row's average.
    """
    import csv
    import re as _re
    if not directory.exists():
        return {}
    # group CSVs by metric, newest file per metric
    newest: dict[str, Path] = {}
    for p in directory.rglob("*.csv"):
        if not p.is_file():
            continue
        m = _re.match(r".*?-(.+?)-\d{8}_\d{6}\.csv$", p.name)
        metric = (m.group(1) if m else p.stem).strip().lower()
        key = _CSV_METRIC_MAP.get(metric)
        if not key:
            continue
        if key not in newest or p.stat().st_mtime > newest[key].stat().st_mtime:
            newest[key] = p
    out: dict[str, float] = {}
    for key, p in newest.items():
        try:
            rows = list(csv.DictReader(p.read_text().splitlines()))
        except (OSError, ValueError):
            continue
        if not rows:
            continue
        last = rows[-1]  # newest sample in the file
        val = None
        for col in ("Avg (count/min)", "Avg", "qty", "Value"):
            if col in last and last[col]:
                try:
                    val = float(last[col])
                    break
                except ValueError:
                    continue
        if val is None:  # fall back to any numeric column
            for v in last.values():
                try:
                    val = float(v)
                    break
                except (TypeError, ValueError):
                    continue
        if val is not None:
            out[key] = val
    return out


# --------------------------------------------------------------------------- #
# Apple Watch: activity rings, sleep, and workout auto-logging
# --------------------------------------------------------------------------- #

# Apple Watch metric names (as they land in Health Auto Export CSV filenames /
# columns) mapped to Ymir's normalized activity keys. These accumulate over the
# day (summed) rather than being "latest reading" vitals like _CSV_METRIC_MAP.
_ACTIVITY_METRIC_MAP = {
    "active energy": "move_kcal",          # Move ring (kcal)
    "apple exercise time": "exercise_min",  # Exercise ring (min)
    "exercise time": "exercise_min",
    "apple stand hours": "stand_hours",     # Stand ring (hours)
    "stand hours": "stand_hours",
    "stand time": "stand_hours",            # some exports name it Stand Time
    "step count": "steps",
    "steps": "steps",
}

# Sleep metric names (hours; take last night's total).
_SLEEP_METRICS = {"sleep analysis", "sleep", "sleep asleep", "asleep"}

# Filename prefixes that are NOT real workouts: the generic "Other" bucket, and
# common export *source* tokens that precede a plain metric (so files like
# "HK-Active Energy-…" or "iPhone-Step Count-…" aren't mistaken for workouts).
_NON_WORKOUT_PREFIXES = {
    "other", "hk", "healthkit", "health", "iphone", "apple watch",
    "watch", "apple health", "export",
}


def _parse_row_date(row: dict) -> Optional[float]:
    """Best-effort epoch seconds from a CSV row's Date/Time-ish column."""
    for col in ("Date", "Date/Time", "Start", "Time", "startDate", "date"):
        raw = row.get(col)
        if not raw:
            continue
        s = str(raw).strip()
        # Health Auto Export dates look like "2026-07-15 08:30:00 -0500" or ISO.
        for fmt in ("%Y-%m-%d %H:%M:%S %z", "%Y-%m-%d %H:%M:%S",
                    "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
            try:
                t = time.strptime(s.split(".")[0].replace("Z", "+0000")
                                  if "T" in s else s, fmt)
                return time.mktime(t[:9])
            except (ValueError, OverflowError):
                continue
        # last resort: leading YYYY-MM-DD
        try:
            t = time.strptime(s[:10], "%Y-%m-%d")
            return time.mktime(t[:9])
        except (ValueError, OverflowError):
            continue
    return None


def _row_value(row: dict) -> Optional[float]:
    """Best-effort numeric quantity from a CSV row (qty/Avg/Value/etc.)."""
    for col in ("qty", "Qty", "Value", "value", "Total", "Sum",
                "Avg", "Avg (count/min)", "Min", "Max"):
        if col in row and row[col] not in (None, ""):
            try:
                return float(row[col])
            except (TypeError, ValueError):
                continue
    for v in row.values():
        try:
            return float(v)
        except (TypeError, ValueError):
            continue
    return None


def read_activity_and_sleep(directory: Path) -> dict[str, float]:
    """Return today's Apple Watch activity + last night's sleep.

    Keys (each present only if data exists): move_kcal, exercise_min,
    stand_hours, steps, sleep_hours. Activity is summed over TODAY's rows;
    sleep is the sum of last night's Sleep Analysis "asleep" hours. Fully
    best-effort — missing metrics are simply omitted. Blocking: call via
    ctx.tasks.run_sync.
    """
    import csv
    import re as _re
    if not directory or not directory.exists():
        return {}

    today = _today()
    # "last night" window: from 6pm yesterday to noon today, so an overnight
    # sleep block is captured regardless of when it started.
    now = time.time()
    lt = time.localtime(now)
    midnight = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
    night_start = midnight - 6 * 3600   # 6pm yesterday
    night_end = midnight + 12 * 3600    # noon today

    sums: dict[str, float] = {}
    sleep_total = 0.0
    saw_sleep = False

    # Newest non-workout export file per activity/sleep metric. We deliberately
    # skip per-workout files here (e.g. "Outdoor Walk-Active Energy-…") because
    # the daily metric export already includes workout energy/minutes — summing
    # the workout file on top would double-count.
    newest: dict[str, Path] = {}
    for p in directory.rglob("*.csv"):
        if not p.is_file():
            continue
        if _is_workout_file(p.name):
            continue
        m = _re.match(r".*?-(.+?)-\d{8}_\d{6}\.csv$", p.name)
        metric = (m.group(1) if m else p.stem).strip().lower()
        if metric in _ACTIVITY_METRIC_MAP or metric in _SLEEP_METRICS:
            if metric not in newest or p.stat().st_mtime > newest[metric].stat().st_mtime:
                newest[metric] = p

    for metric, p in newest.items():
        try:
            rows = list(csv.DictReader(p.read_text().splitlines()))
        except (OSError, ValueError):
            continue
        if metric in _SLEEP_METRICS:
            for row in rows:
                ts = _parse_row_date(row)
                if ts is None or not (night_start <= ts <= night_end):
                    continue
                val = _row_value(row)
                if val is None:
                    continue
                saw_sleep = True
                # Values may be minutes or hours; assume hours if small, else
                # treat >16 as minutes.
                sleep_total += val / 60.0 if val > 16 else val
            continue
        key = _ACTIVITY_METRIC_MAP[metric]
        for row in rows:
            ts = _parse_row_date(row)
            # If undated, count it (single daily-summary export); if dated, only
            # today's rows.
            if ts is not None:
                if time.strftime("%Y-%m-%d", time.localtime(ts)) != today:
                    continue
            val = _row_value(row)
            if val is None:
                continue
            sums[key] = sums.get(key, 0.0) + val

    if saw_sleep:
        sums["sleep_hours"] = round(sleep_total, 2)
    return sums


def _is_workout_file(name: str) -> Optional[tuple[str, str]]:
    """If `name` is a workout CSV, return (workout_type, metric); else None.

    Workout files look like "<WorkoutType>-<Metric>-<YYYYMMDD_HHMMSS>.csv",
    e.g. "Outdoor Walk-Active Energy-20260715_083000.csv". The prefix is the
    workout type. Generic "Other" prefixes and pure-metric files (whose prefix
    is a known non-workout metric) are ignored.
    """
    import re as _re
    m = _re.match(r"^(.+?)-(.+?)-\d{8}_\d{6}\.csv$", name)
    if not m:
        return None
    wtype = m.group(1).strip()
    metric = m.group(2).strip()
    low = wtype.lower()
    if low in _NON_WORKOUT_PREFIXES:
        return None
    # Prefix that is itself a known metric name (e.g. "Heart Rate-...") is a
    # plain metric export, not a workout.
    if low in _CSV_METRIC_MAP or low in _ACTIVITY_METRIC_MAP or low in _SLEEP_METRICS:
        return None
    return wtype, metric


def detect_new_workouts(directory: Path, seen: set) -> list[tuple[str, str]]:
    """Find workout CSVs not already in `seen`. Returns [(type, date)].

    Adds each newly-seen filename to `seen` (mutates it) so the caller can
    persist it. Date is derived from the filename timestamp. Best-effort;
    blocking — call via ctx.tasks.run_sync.
    """
    import re as _re
    if not directory or not directory.exists():
        return []
    out: list[tuple[str, str]] = []
    # De-dup: one workout produces several per-metric files sharing the same
    # "<Type>-...-<timestamp>" stem-ish. Group by (type, timestamp).
    grouped: dict[tuple[str, str], str] = {}
    for p in directory.rglob("*.csv"):
        if not p.is_file() or p.name in seen:
            continue
        parsed = _is_workout_file(p.name)
        if not parsed:
            continue
        seen.add(p.name)
        wtype, _metric = parsed
        m = _re.search(r"(\d{8})_\d{6}\.csv$", p.name)
        date = (f"{m.group(1)[:4]}-{m.group(1)[4:6]}-{m.group(1)[6:8]}"
                if m else _today())
        grouped[(wtype, m.group(1) if m else date)] = date
    for (wtype, _stamp), date in grouped.items():
        out.append((wtype, date))
    return out


def _load_workouts_seen() -> set:
    try:
        raw = json.loads(WORKOUTS_SEEN.read_text())
        return set(raw) if isinstance(raw, list) else set()
    except (OSError, ValueError):
        return set()


def _save_workouts_seen(seen: set) -> None:
    WORKOUTS_SEEN.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(WORKOUTS_SEEN.parent),
                               prefix=".workouts.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            # Cap to the newest ~500 filenames so the set can't grow unbounded.
            json.dump(sorted(seen)[-500:], f)
        os.replace(tmp, str(WORKOUTS_SEEN))
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


def _read_health_exports(directory: Path, max_files: int = 8) -> list[dict]:
    """Read the newest health-export JSON files from the iCloud folder.

    Handles the common "Health Auto Export" JSON shape plus generic
    {metric: value} dicts. Returns a list of the newest parsed payloads.
    Best-effort: unreadable/foreign files are skipped.
    """
    if not directory.exists():
        return []
    files = sorted(
        (p for p in directory.rglob("*.json") if p.is_file()),
        key=lambda p: p.stat().st_mtime, reverse=True,
    )[:max_files]
    out = []
    for p in files:
        try:
            data = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        out.append({"file": p.name, "mtime": p.stat().st_mtime, "data": data})
    return out


def _flatten_metrics(payloads: list[dict]) -> dict[str, float]:
    """Pull recognizable numeric health metrics out of assorted export shapes.

    Recognizes Health Auto Export's {"data":{"metrics":[{"name","units",
    "data":[{"qty","date"}]}]}} and flat {name: number} dicts. Returns the
    most-recent value seen per metric name.
    """
    latest: dict[str, tuple[float, float]] = {}  # name -> (ts, value)

    def consider(name: str, value, ts: float):
        try:
            v = float(value)
        except (TypeError, ValueError):
            return
        name = name.strip().lower().replace(" ", "_")
        if name not in latest or ts >= latest[name][0]:
            latest[name] = (ts, v)

    for pl in payloads:
        ts = pl.get("mtime", 0.0)
        d = pl.get("data", {})
        # Health Auto Export shape
        metrics = (d.get("data", {}) or {}).get("metrics") if isinstance(d, dict) else None
        if isinstance(metrics, list):
            for m in metrics:
                if not isinstance(m, dict):
                    continue
                name = m.get("name", "")
                pts = m.get("data") or []
                if isinstance(pts, list) and pts:
                    last = pts[-1]
                    consider(name, last.get("qty", last.get("value")), ts)
        # flat dict fallback
        if isinstance(d, dict):
            for k, v in d.items():
                if isinstance(v, (int, float)):
                    consider(k, v, ts)
    return {k: v for k, (_, v) in latest.items()}


# Simple anomaly thresholds for common metrics (resting/basics).
_ALERTS = {
    "heart_rate": lambda v: v > 120 or v < 40,
    "resting_heart_rate": lambda v: v > 100 or v < 40,
    "heart_rate_variability": lambda v: v < 15,
    "blood_oxygen_saturation": lambda v: v < 92,
    "respiratory_rate": lambda v: v > 25 or v < 8,
    "body_temperature": lambda v: v > 100.4 or v < 95,
}


class LifePlugin(Plugin):
    name = "life"
    intents = ("health", "reading", "habit")
    description = (
        "Personal trackers: health ('ran 3 miles', 'workouts this week'), "
        "reading list ('add Dune to my reading list', 'reading list', "
        "'finished Dune'), and habits ('did meditation today', 'habit streak')."
    )
    timeout = 30.0

    def catalog_entries(self) -> list[dict]:
        # Per-tracker descriptions so the router can discriminate. `_route`
        # branches on the intent first and only falls back to the wording, so
        # these three are the one place in this plugin where the router's pick
        # genuinely changes which tracker gets written.
        return [
            {"intent": "health", "description":
                "Health tracking: log a workout ('ran 3 miles'), summarise the "
                "week's workouts, or read your Apple Health/Watch vitals."},
            {"intent": "reading", "description":
                "Reading list: add a book, mark one finished, or show what is "
                "still on the list."},
            {"intent": "habit", "description":
                "Habit tracking: mark today's habit done ('did meditation "
                "today') or show a habit streak."},
        ]

    async def startup(self, ctx: Context) -> None:
        cfg = ctx.extras.get("life") if isinstance(ctx.extras.get("life"), dict) else {}
        if ctx.scheduler is None:
            return
        hour = cfg.get("nudge_hour")
        try:
            hour = int(hour) if hour is not None else None
        except (TypeError, ValueError):
            hour = None

        async def nudge() -> None:
            pending = await ctx.tasks.run_sync(_habits_pending_today)
            if not pending:
                return
            chat_id = ctx.config.imessage.chat_identifier
            if not chat_id:
                _log.warning("life nudge has pending habits but no chat_identifier")
                return
            names = ", ".join(pending)
            await ctx.notify(chat_id, Reply(
                text=f"Morning nudge — still to do today: {names}."
            ))

        if hour is not None:
            ctx.scheduler.register(name="life_nudge", run=nudge, at_hour=hour)

        # Hourly iCloud health monitor.
        if cfg.get("health_monitor") and ctx.scheduler is not None:
            every = float(cfg.get("health_every_hours", 1))
            directory = _health_dir(cfg)

            async def health_watch() -> None:
                metrics = await ctx.tasks.run_sync(
                    lambda: {**_flatten_metrics(_read_health_exports(directory)), **_read_health_csvs(directory)}
                )
                if not metrics:
                    return
                # alert on anomalies, but debounce so the same reading isn't
                # re-alerted every hour
                try:
                    prev = json.loads(HEALTH_STATE.read_text())
                except (OSError, ValueError):
                    prev = {}
                alerts = []
                for name, val in metrics.items():
                    test = _ALERTS.get(name)
                    if test and test(val) and prev.get(name) != val:
                        alerts.append(f"{name.replace('_',' ')}: {val:g}")
                await ctx.tasks.run_sync(write_json_atomic, HEALTH_STATE, metrics)
                chat_id = ctx.config.imessage.chat_identifier
                if alerts and chat_id:
                    await ctx.notify(chat_id, Reply(
                        text="🩺 Health check — worth a look:\n"
                             + "\n".join(f"  • {a}" for a in alerts)
                    ))

                # Auto-log any new Apple Watch workouts detected in the export
                # folder. Debounced via a persisted seen-file set in DATA.
                def _scan_workouts() -> list[tuple[str, str]]:
                    seen = _load_workouts_seen()
                    found = detect_new_workouts(directory, seen)
                    if found:
                        _save_workouts_seen(seen)
                    return found

                try:
                    new_workouts = await ctx.tasks.run_sync(_scan_workouts)
                except Exception:  # noqa: BLE001 — never sink the monitor
                    new_workouts = []
                for wtype, date in new_workouts:
                    await ctx.tasks.run_sync(_health_log, f"{wtype} (Apple Watch)")
                    if chat_id:
                        await ctx.notify(chat_id, Reply(
                            text=f"🏋️ Logged your {wtype} workout."
                        ))

            ctx.scheduler.register(
                name="health_monitor", run=health_watch, every_hours=every
            )
            _log.info("health monitor watching %s every %sh", directory, every)

    async def handle(self, msg: Message, params: dict, ctx: Context) -> Reply:
        params = params or {}
        intent = params.get("intent") or ""
        action = params.get("action")
        arg = params.get("arg") or params.get("title") or params.get("name") or ""

        if not action:
            action, arg = _route(msg.text or "", intent)

        arg = str(arg or "").strip()

        # "how's my health" / "vitals" / "health data" → read iCloud exports now
        low = (msg.text or "").lower()
        if intent == "health" and any(
            w in low for w in ("vitals", "health data", "how's my health",
                               "hows my health", "my health", "heart rate",
                               "blood oxygen", "hrv")
        ):
            cfg = ctx.extras.get("life") if isinstance(ctx.extras.get("life"), dict) else {}
            directory = _health_dir(cfg)
            metrics = await ctx.tasks.run_sync(
                lambda: {**_flatten_metrics(_read_health_exports(directory)), **_read_health_csvs(directory)}
            )
            act = await ctx.tasks.run_sync(read_activity_and_sleep, directory)
            if not metrics and not act:
                return Reply(text=(
                    "No health data yet — set up Health Auto Export to sync your "
                    "Apple Health/Watch metrics to iCloud/HealthAutoExport and I'll "
                    "read them."
                ))
            return Reply(text=_health_text_summary(metrics, act))

        if action == "health.log":
            return await ctx.tasks.run_sync(_health_log, arg)
        if action == "health.summary":
            return await ctx.tasks.run_sync(_health_summary)
        if action == "reading.add":
            return await ctx.tasks.run_sync(_reading_add, arg)
        if action == "reading.list":
            return await ctx.tasks.run_sync(_reading_list)
        if action == "reading.done":
            return await ctx.tasks.run_sync(_reading_done, arg)
        if action == "habit.mark":
            return await ctx.tasks.run_sync(_habit_mark, arg)
        if action == "habit.streak":
            return await ctx.tasks.run_sync(_habit_streaks, arg or None)

        return Reply(text=(
            "I track health, reading, and habits. Try: 'ran 3 miles', "
            "'add Dune to my reading list', or 'did meditation today'."
        ))
