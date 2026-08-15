"""_pricecache — shared free price data for every markets-stack plugin.

Not a plugin: no Plugin subclass, discovery imports and skips it. Sibling
plugins (backtest, watchlist, valuewatch, congress, insiders, morningbrief)
import it for daily closes, forward returns, FRED series, and intraday
event studies. All fetch/IO here is blocking — call via ctx.tasks.run_sync.

Transport: Yahoo's v8 chart endpoint is keyless but rejects plain-urllib
clients by TLS fingerprint (curl/urllib get 429 even with a browser UA), so
fetches go through curl_cffi browser impersonation. The import is guarded:
without curl_cffi the cache still reads, only live fetches are disabled.
Yahoo is unofficial and has broken clients before — every parse lives in
parse_chart() so a reshape is a one-function fix.

FRED uses the keyless fredgraph.csv convenience endpoint; if it is ever
restricted, the durable swap is the official FRED API with a free key.

Cache: one CSV per ticker (date,close) under DATA/prices/, written
temp+os.replace so a crashed write never truncates history. The cache holds
FINAL closes only: a bar dated on a still-open US/Eastern session is a live
quote Yahoo keeps rewriting and is dropped before merging — intraday reads
come from event_study()/minute bars, never the daily cache. Refresh fetches
from the last cached date INCLUSIVE; the overlapping bar doubles as a basis
probe (Yahoo re-bases the WHOLE adjusted history on splits/dividends, so a
mismatch discards the cache and refetches full history instead of merging a
phantom cliff). price_on_or_after() enforces a 7-day max entry gap — a
symbol whose vendor history starts years after a queried date returns None
instead of a fake near-zero-return entry (reused-ticker guard, learned from
the congress-trading repo's BAD_PRICE_HISTORY list).
"""

from __future__ import annotations

import csv
import os
import tempfile
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from .. import log
from ..config import DATA

_log = log.get("pricecache")

try:  # optional at import time: cache reads must work without it
    from curl_cffi import requests as _cr
except Exception:  # noqa: BLE001 — any import failure just disables fetches
    _cr = None

CACHE_DIR = DATA / "prices"
MAX_GAP_DAYS = 7
_YAHOO = "https://query1.finance.yahoo.com/v8/finance/chart/"
_FRED = "https://fred.stlouisfed.org/graph/fredgraph.csv?id="
_SLEEP_S = 0.2  # courtesy pause between warm() fetches
_TIMEOUT = 20
_REBASE_TOL = 0.005  # >0.5% overlap-bar mismatch = new adjustment basis
_EASTERN = ZoneInfo("America/New_York")
_SESSION_CLOSE = (16, 5)  # >= 16:05 ET counts as closed (daily bar is final)

Bars = list[tuple[str, float]]


def _norm(ticker: str) -> str:
    """Cache/Yahoo symbology: upper-case, class dots to dashes (BRK.B→BRK-B)."""
    return ticker.strip().upper().replace(".", "-")


# --------------------------------------------------------------------------- #
# pure parsing / series math (unit-tested, no network)
# --------------------------------------------------------------------------- #

def parse_chart(payload: dict) -> Bars:
    """Yahoo v8 chart JSON → sorted [(iso_date, close)]. Prefers adjclose,
    falls back to raw close; bars with a null price are dropped."""
    try:
        result = (payload.get("chart") or {}).get("result") or []
        node = result[0]
        ts = node.get("timestamp") or []
        ind = node.get("indicators") or {}
        adj = (ind.get("adjclose") or [{}])[0].get("adjclose")
        raw = (ind.get("quote") or [{}])[0].get("close")
        closes = adj if adj is not None else raw
        if closes is None:
            return []
    except (LookupError, AttributeError, TypeError):
        return []
    bars: Bars = []
    for t, c in zip(ts, closes):
        if c is None:
            continue
        try:
            d = datetime.fromtimestamp(int(t), tz=timezone.utc).date().isoformat()
            bars.append((d, float(c)))
        except (TypeError, ValueError, OSError):
            continue
    bars.sort()
    return bars


def merge_bars(old: Bars, new: Bars) -> Bars:
    """Union by date, newer fetch wins, sorted ascending."""
    by_date = dict(old)
    by_date.update(dict(new))
    return sorted(by_date.items())


def parse_fred_csv(text: str) -> Bars:
    """fredgraph.csv → [(iso_date, value)]; '.' means missing, skipped."""
    out: Bars = []
    for row in csv.reader(text.splitlines()):
        if len(row) != 2:
            continue
        d, v = row[0].strip(), row[1].strip()
        if len(d) != 10 or d[4] != "-":
            continue  # header or garbage
        try:
            out.append((d, float(v)))
        except ValueError:
            continue  # '.' missing marker
    return out


def price_on_or_after(bars: Bars, date_iso: str, max_gap_days: int = MAX_GAP_DAYS) -> float | None:
    """Close on the first bar at/after date_iso, or None when the first
    available mark is more than max_gap_days later (reused-symbol guard)."""
    i = _entry_index(bars, date_iso, max_gap_days)
    return bars[i][1] if i is not None else None


def forward_return_from(bars: Bars, date_iso: str, trading_days: int) -> float | None:
    """Simple return from the gap-guarded entry bar to the bar trading_days
    POSITIONS later. None past the series end — no peeking, no clamping."""
    i = _entry_index(bars, date_iso, MAX_GAP_DAYS)
    if i is None:
        return None
    j = i + trading_days
    if j >= len(bars):
        return None
    entry = bars[i][1]
    if entry <= 0:
        return None
    return bars[j][1] / entry - 1.0


def _entry_index(bars: Bars, date_iso: str, max_gap_days: int) -> int | None:
    target = date_iso[:10]
    for i, (d, _c) in enumerate(bars):
        if d >= target:
            gap = (date.fromisoformat(d) - date.fromisoformat(target)).days
            return i if gap <= max_gap_days else None
    return None


def pct_move(bars: list[tuple[int, float]], t0: int, t1: int) -> float | None:
    """Move from the first bar at/after t0 to the last bar at/before t1,
    over (unix_ts, price) bars. None when the window holds no bars."""
    window = [(ts, p) for ts, p in bars if t0 <= ts <= t1]
    if not window:
        return None
    p0, p1 = window[0][1], window[-1][1]
    if p0 <= 0:
        return None
    return p1 / p0 - 1.0


def _utcnow() -> datetime:
    """Clock seam — tests monkeypatch this to pin the session-open check."""
    return datetime.now(timezone.utc)


def _open_session_date(now: datetime | None = None) -> str | None:
    """ISO date of a US equity session still in progress (weekday before
    16:05 ET), else None. Weekends always count as closed; a holiday just
    costs one dropped bar that comes back after 16:05 ET."""
    t = (now or _utcnow()).astimezone(_EASTERN)
    if t.weekday() >= 5 or (t.hour, t.minute) >= _SESSION_CLOSE:
        return None
    return t.date().isoformat()


def drop_partial_today(bars: Bars, now: datetime | None = None) -> Bars:
    """FINAL closes only: drop a bar dated on a still-open ET session — it is
    a live quote Yahoo keeps rewriting until the close, not a close."""
    d = _open_session_date(now)
    if d is None:
        return bars
    return [b for b in bars if b[0] != d]


def needs_refresh(last_date_iso: str | None, today: str | None = None) -> bool:
    """True when the cache is missing the most recent weekday strictly before
    today. Weekend-aware, holiday-approximate: a market holiday just costs one
    no-op fetch, never a stale read."""
    if not last_date_iso:
        return True
    t = date.fromisoformat(today) if today else datetime.now(timezone.utc).date()
    prev = t - timedelta(days=1)
    while prev.weekday() >= 5:  # Sat/Sun
        prev -= timedelta(days=1)
    return date.fromisoformat(last_date_iso) < prev


# --------------------------------------------------------------------------- #
# cache IO (dir injectable for tests)
# --------------------------------------------------------------------------- #

def load_closes(ticker: str, cache_dir: Path = CACHE_DIR) -> Bars:
    path = Path(cache_dir) / f"{_norm(ticker)}.csv"
    bars: Bars = []
    try:
        with path.open(newline="") as f:
            for row in csv.reader(f):
                if len(row) != 2:
                    continue
                d = row[0].strip()
                if len(d) != 10 or d[4] != "-":
                    continue
                try:
                    bars.append((d, float(row[1])))
                except ValueError:
                    continue
    except OSError:
        return []
    return bars


def save_closes(ticker: str, bars: Bars, cache_dir: Path = CACHE_DIR) -> None:
    cache_dir = Path(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=cache_dir, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["date", "close"])
            w.writerows(bars)
        os.replace(tmp, cache_dir / f"{_norm(ticker)}.csv")
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# --------------------------------------------------------------------------- #
# network (curl_cffi seam — everything above stays testable offline)
# --------------------------------------------------------------------------- #

def _get(url: str):
    if _cr is None:
        raise RuntimeError("curl_cffi not installed — live price fetches disabled")
    return _cr.get(url, impersonate="chrome", timeout=_TIMEOUT)


def _daily_url(ticker: str, start_iso: str | None, now: int | None = None) -> str:
    """Always explicit period1/period2: range=max silently downgrades
    interval=1d to quarterly bars (dataGranularity 3mo, observed live)."""
    if start_iso:
        p1 = int(datetime.fromisoformat(start_iso).replace(tzinfo=timezone.utc).timestamp())
    else:
        p1 = 0
    p2 = now if now is not None else int(time.time())
    return f"{_YAHOO}{_norm(ticker)}?period1={p1}&period2={p2}&interval=1d&events=div%2Csplit"


def fetch_daily(ticker: str, start_iso: str | None = None) -> Bars:
    """Daily adjusted closes from Yahoo. Full history when start_iso is None,
    else bars from start_iso forward (incremental refresh)."""
    sym = _norm(ticker)
    r = _get(_daily_url(sym, start_iso))
    if r.status_code != 200:
        _log.warning("yahoo %s -> %s", sym, r.status_code)
        return []
    return parse_chart(r.json())


def refresh(ticker: str, cache_dir: Path = CACHE_DIR) -> Bars:
    """Load the cache, fetch only what's missing, persist, return the series.

    Two data-honesty guards on the fetch:
      * FINAL closes only — a bar for the still-open ET session is a live
        quote, not a close, and is dropped (intraday questions are served by
        event_study()/minute bars, never this cache).
      * Basis probe — the incremental fetch starts AT the last cached date
        (fetch_daily's period1 is inclusive) and the overlapping bar is
        compared to the cached close. Yahoo re-bases the whole adjusted
        history on every split/dividend, so a >_REBASE_TOL mismatch means
        the cache sits on a stale basis: discard it and refetch full history
        rather than merge a phantom cliff into every consumer.
    """
    bars = load_closes(ticker, cache_dir)
    last = bars[-1][0] if bars else None
    now = _utcnow()
    if not needs_refresh(last, today=now.date().isoformat()):
        return bars
    fetched = drop_partial_today(fetch_daily(ticker, start_iso=last), now)
    if bars and fetched and fetched[0][0] == last:
        prev = bars[-1][1]
        if prev > 0 and abs(fetched[0][1] / prev - 1.0) > _REBASE_TOL:
            _log.info("%s adjusted-close basis changed — refetching full history",
                      _norm(ticker))
            bars = []
            fetched = drop_partial_today(fetch_daily(ticker), now)
    if fetched:
        bars = merge_bars(bars, fetched)
        save_closes(ticker, bars, cache_dir)
    return bars


def get_daily_closes(
    ticker: str,
    start: str | None = None,
    end: str | None = None,
    cache_dir: Path = CACHE_DIR,
) -> Bars:
    bars = refresh(ticker, cache_dir)
    if start:
        bars = [b for b in bars if b[0] >= start[:10]]
    if end:
        bars = [b for b in bars if b[0] <= end[:10]]
    return bars


def get_price_on_or_after(
    ticker: str,
    date_iso: str,
    max_gap_days: int = MAX_GAP_DAYS,
    cache_dir: Path = CACHE_DIR,
) -> float | None:
    return price_on_or_after(refresh(ticker, cache_dir), date_iso, max_gap_days)


def forward_return(
    ticker: str,
    date_iso: str,
    trading_days: int,
    cache_dir: Path = CACHE_DIR,
) -> float | None:
    return forward_return_from(refresh(ticker, cache_dir), date_iso, trading_days)


def warm(tickers: list[str], cache_dir: Path = CACHE_DIR) -> dict:
    """Refresh a set of tickers plus SPY (every consumer benchmarks against
    it). Best-effort per symbol; returns {ticker: bar_count}."""
    out: dict[str, int] = {}
    todo = list(dict.fromkeys([_norm(t) for t in tickers] + ["SPY"]))
    for i, sym in enumerate(todo):
        try:
            out[sym] = len(refresh(sym, cache_dir))
        except Exception as e:  # noqa: BLE001 — one bad symbol must not stop the warm
            _log.warning("warm %s failed: %s", sym, e)
            out[sym] = 0
        if i + 1 < len(todo):
            time.sleep(_SLEEP_S)
    return out


def fred_series(series_id: str, cache_dir: Path = CACHE_DIR) -> Bars:
    """Keyless FRED series (e.g. DGS10), cached like a ticker under FRED-<id>."""
    key = f"FRED-{series_id.upper()}"
    bars = load_closes(key, cache_dir)
    if bars and not needs_refresh(bars[-1][0]):
        return bars
    r = _get(_FRED + series_id.upper())
    if r.status_code != 200:
        _log.warning("fred %s -> %s", series_id, r.status_code)
        return bars
    fetched = parse_fred_csv(r.text)
    if fetched:
        bars = merge_bars(bars, fetched)
        save_closes(key, bars, cache_dir)
    return bars


def _minute_url(ticker: str) -> str:
    """period1/period2 with interval=1m 422s ('1m data not available for
    startTime=...'); range=5d is the working form and keeps 1m granularity."""
    return f"{_YAHOO}{_norm(ticker)}?range=5d&interval=1m"


def fetch_minute_bars(ticker: str, day_iso: str) -> list[tuple[int, float]]:
    """1-minute bars for one recent day (range=5d lookback), [(unix_ts, price)].
    Days older than ~5 trading days return [] — event studies are for fresh
    events, not history."""
    d0 = datetime.fromisoformat(day_iso[:10]).replace(tzinfo=timezone.utc)
    p1, p2 = int(d0.timestamp()), int((d0 + timedelta(days=1)).timestamp())
    r = _get(_minute_url(ticker))
    if r.status_code != 200:
        _log.warning("yahoo 1m %s -> %s", ticker, r.status_code)
        return []
    try:
        node = r.json()["chart"]["result"][0]
        ts = node.get("timestamp") or []
        closes = (node["indicators"]["quote"][0]).get("close") or []
    except (LookupError, TypeError, ValueError):
        return []
    return [
        (int(t), float(c))
        for t, c in zip(ts, closes)
        if c is not None and p1 <= int(t) < p2
    ]


def event_study(ticker: str, t0: int, t1: int) -> dict | None:
    """Intraday move between two unix timestamps on the same day — 'what did
    SPY do between the statement and the close'. None when bars are missing."""
    day = datetime.fromtimestamp(t0, tz=timezone.utc).date().isoformat()
    bars = fetch_minute_bars(ticker, day)
    move = pct_move(bars, t0, t1)
    if move is None:
        return None
    window = [(ts, p) for ts, p in bars if t0 <= ts <= t1]
    return {
        "ticker": _norm(ticker),
        "pct": move,
        "p0": window[0][1],
        "p1": window[-1][1],
        "n_bars": len(window),
    }
