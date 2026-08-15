"""_signalstore — the outcome ledger that scores every pick Ymir ever texts.

Not a plugin: markets.py logs each ACTIONABLE UPSIDE name (parsed from the
brief text at its one choke point) and mlsignals.py logs each buy_candidate.
A weekly job joins matured rows to realized forward returns via _pricecache
and texts a per-source scoreboard: n, hit rate, mean excess vs same-window
SPY, and calibration (did 80%-conviction calls hit ~80%?). Until this file,
the LLM's conviction numbers were never checked against anything.

Append-only JSONL at DATA/signals.jsonl, point-in-time by construction:
a row is written the day the pick is made and never edited. Dedupe key is
(source, as_of, ticker) so re-reads and re-briefs are harmless no-ops.
All IO is blocking — call via ctx.tasks.run_sync.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

from .. import log
from ..config import DATA

_log = log.get("signalstore")

STORE = DATA / "signals.jsonl"

# mlsignals horizon label -> trading days (mirrors backtest.HORIZON_DAYS)
_HORIZON_DAYS = {"1d": 1, "1w": 5, "1m": 21, "6m": 126}
_DEFAULT_HORIZON = 21

_SECTION = "ACTIONABLE UPSIDE"
# macro shorthand the brief bullets legitimately lead with — never tickers here
_NOT_TICKERS = {
    "AI", "ML", "ETF", "EV", "US", "UK", "EU", "FED", "GDP", "CPI", "PCE",
    "PPI", "FOMC", "IPO", "AGI", "GPU", "M2", "WTI", "OPEC", "NONE",
}
_TICKER = re.compile(r"^[\s•\-\*]*\$?([A-Z]{1,5})\b")
_BULLET_START = re.compile(r"^\s*(?:[•\-\*]\s*\$?[A-Z]{1,5}\b|\$?[A-Z]{1,5}\s*[—–:-])")
_PCT = re.compile(r"(\d{1,3})\s*%")
_CONVICTION = re.compile(r"conviction", re.IGNORECASE)
_CONV_NEAR = 20  # max chars between 'conviction' and its percent
# A NEW section opening while a bullet is still open (the brief omitted the
# blank line): a symbol/emoji lead (⚠️/🛑 headers are never bullet prose;
# bullet markers, $, quotes, parens, dashes and +/− excluded) or a SHOUTY
# header line ending in ':'.
_SECTION_END = re.compile(
    r"^[^\w\s•*$(\"'+—–-]"
    r"|^[A-Z][A-Z0-9 ,&/-]{3,}:\s*$"
)


# --------------------------------------------------------------------------- #
# parsing the brief's actionable section (pure)
# --------------------------------------------------------------------------- #

def parse_actionable(text: str) -> list[dict]:
    """Extract [{ticker, conviction}] from the 🎯 ACTIONABLE UPSIDE section of
    a market brief. Bullets may wrap across lines (the conviction often lands
    on a continuation line), so lines are accumulated per bullet; a bullet
    must yield BOTH a plausible ticker and a percent, so the NONE case and
    prose fall through naturally."""
    in_section = False
    bullets: list[str] = []
    current: str | None = None
    for raw in (text or "").splitlines():
        if _SECTION in raw.upper():
            in_section = True
            continue
        if not in_section:
            continue
        s = raw.strip()
        if not s:
            if current is not None:
                bullets.append(current)
                current = None
            continue
        if _BULLET_START.match(s):
            if current is not None:
                bullets.append(current)
            current = s
        elif _SECTION_END.match(s):
            break  # next section's header — ends this one even mid-bullet
        elif current is not None:
            current += " " + s  # wrapped continuation of the open bullet
        elif bullets:
            break  # a non-bullet paragraph after bullets ends the section
    if current is not None:
        bullets.append(current)

    picks: list[dict] = []
    for b in bullets:
        m = _TICKER.match(b)
        conviction = _conviction_pct(b)
        if not m or conviction is None:
            continue
        sym = m.group(1)
        if sym in _NOT_TICKERS or not 1 <= conviction <= 100:
            continue
        picks.append({"ticker": sym, "conviction": conviction})
    return picks


def _conviction_pct(bullet: str) -> int | None:
    """The bullet's conviction percent. Prefer a percent ANCHORED to the word
    'conviction' (within _CONV_NEAR chars, either order — the brief format
    puts setup percents first: 'up 8% premarket … conviction 80%'). With no
    anchor, accept a percent only when it is the bullet's SOLE percent (the
    legacy shape); otherwise None — never log a guessed number into the
    accountability ledger."""
    pcts = list(_PCT.finditer(bullet))
    if not pcts:
        return None
    for anchor in _CONVICTION.finditer(bullet):
        for p in pcts:
            if p.start() >= anchor.end():
                gap = p.start() - anchor.end()
            elif anchor.start() >= p.end():
                gap = anchor.start() - p.end()
            else:
                gap = 0
            if gap <= _CONV_NEAR:
                return int(p.group(1))
    if len(pcts) == 1:
        return int(pcts[0].group(1))
    return None


# --------------------------------------------------------------------------- #
# append-only store
# --------------------------------------------------------------------------- #

def load_rows(store: Path = STORE) -> list[dict]:
    rows: list[dict] = []
    try:
        with Path(store).open() as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue  # a torn write must not poison the ledger
                if isinstance(row, dict):
                    rows.append(row)
    except OSError:
        return []
    return rows


def _key(row: dict) -> tuple:
    return (row.get("source"), row.get("as_of"), row.get("ticker"))


def log_pick(
    source: str,
    ticker: str,
    score: float,
    as_of: str,
    horizon_days: int = _DEFAULT_HORIZON,
    direction: str = "long",
    note: str = "",
    store: Path = STORE,
) -> bool:
    """Append one pick unless (source, as_of, ticker) already exists.
    Append-only: rows are never edited, the ledger is point-in-time."""
    row = {
        "ts": int(time.time()),
        "as_of": as_of[:10],
        "ticker": ticker.strip().upper(),
        "source": source,
        "score": float(score),
        "direction": direction,
        "horizon_days": int(horizon_days),
        "note": note,
    }
    existing = {_key(r) for r in load_rows(store)}
    if _key(row) in existing:
        return False
    store = Path(store)
    store.parent.mkdir(parents=True, exist_ok=True)
    with store.open("a") as f:
        f.write(json.dumps(row) + "\n")
    return True


def log_actionable(brief_text: str, as_of: str, store: Path = STORE) -> int:
    """Log every parsed ACTIONABLE UPSIDE pick from a brief. Returns rows
    written (0 on re-log — dedupe makes the hook idempotent)."""
    n = 0
    for p in parse_actionable(brief_text):
        if log_pick("markets", p["ticker"], p["conviction"], as_of, store=store):
            n += 1
    return n


def log_ml_buys(sig: dict, store: Path = STORE) -> int:
    """Log mlsignals buy_candidates from a read_latest_signals() dict."""
    as_of = str(sig.get("as_of_date") or "")[:10]
    if not as_of:
        return 0
    n = 0
    for b in sig.get("buys") or []:
        try:
            score = float(b.get("adj_prob", 0.0)) * 100.0
        except (TypeError, ValueError):
            continue
        horizon = _HORIZON_DAYS.get(str(b.get("horizon") or ""), _DEFAULT_HORIZON)
        if log_pick(
            "mlsignals", str(b.get("ticker") or ""), score, as_of,
            horizon_days=horizon, store=store,
        ):
            n += 1
    return n


def outcome_from_bars(row: dict, bars: list, spy_bars: list) -> tuple | None:
    """(ret, spy_ret) for a matured pick, entering the first bar STRICTLY
    after as_of — we hold our own picks to the knowable+1 discipline we
    demand of congress data. None while immature, when the entry gap exceeds
    7 days (no nearby price data), or when SPY can't be matched — including
    a sparse SPY cache whose bars gap over the trade window (inverted or
    far-from-entry benchmark legs are nonsense, not benchmarks)."""
    as_of = str(row.get("as_of") or "")[:10]
    if not as_of:
        return None
    from datetime import date as _date, timedelta as _td

    target = (_date.fromisoformat(as_of) + _td(days=1)).isoformat()
    i0 = None
    for i, (d, _c) in enumerate(bars):
        if d >= target:
            gap = (_date.fromisoformat(d) - _date.fromisoformat(target)).days
            i0 = i if gap <= 7 else None
            break
    if i0 is None:
        return None
    i1 = i0 + int(row.get("horizon_days") or _DEFAULT_HORIZON)
    if i1 >= len(bars) or bars[i0][1] <= 0:
        return None
    ret = bars[i1][1] / bars[i0][1] - 1.0
    entry_d, exit_d = bars[i0][0], bars[i1][0]
    j0, j0_d = next(((c, d) for d, c in spy_bars if d >= entry_d), (None, None))
    j1 = j1_d = None
    for d, c in spy_bars:
        if d <= exit_d:
            j1, j1_d = c, d
        else:
            break
    if j0 is None or j1 is None or j0 <= 0 or j0_d > j1_d:
        return None  # sparse SPY: window inverted (entry bar after exit bar)
    # same 7-day entry-gap discipline as the ticker leg
    if (_date.fromisoformat(j0_d) - _date.fromisoformat(entry_d)).days > 7:
        return None
    return ret, j1 / j0 - 1.0


# --------------------------------------------------------------------------- #
# scoreboard (outcome_fn injectable: tests pass a table, live passes
# a _pricecache-backed closure)
# --------------------------------------------------------------------------- #

def scoreboard(rows: list[dict], outcome_fn) -> dict:
    """Per-source accountability. outcome_fn(row) -> (ret, spy_ret) for a
    matured pick, None for one still inside its horizon. Calibration buckets
    picks by score decade and reports the realized hit rate per bucket."""
    board: dict[str, dict] = {}
    for row in rows:
        src = str(row.get("source") or "?")
        b = board.setdefault(
            src,
            {"n": 0, "matured": 0, "hit_rate": None, "avg_ret": None,
             "avg_excess": None, "_rets": [], "_exc": [], "_cal": {}},
        )
        b["n"] += 1
        outcome = outcome_fn(row)
        if outcome is None:
            continue
        ret, spy_ret = outcome
        b["matured"] += 1
        b["_rets"].append(ret)
        b["_exc"].append(ret - spy_ret)
        try:
            decade = f"{int(float(row.get('score', 0)) // 10 * 10)}s"
        except (TypeError, ValueError):
            decade = "?"
        cal = b["_cal"].setdefault(decade, {"n": 0, "hits": 0})
        cal["n"] += 1
        cal["hits"] += 1 if ret > 0 else 0
    for b in board.values():
        rets, exc = b.pop("_rets"), b.pop("_exc")
        cal = b.pop("_cal")
        if rets:
            b["hit_rate"] = sum(1 for r in rets if r > 0) / len(rets)
            b["avg_ret"] = sum(rets) / len(rets)
            b["avg_excess"] = sum(exc) / len(exc)
        b["calibration"] = {
            k: {"n": v["n"], "hit_rate": v["hits"] / v["n"]} for k, v in cal.items()
        }
    return board


def format_scoreboard(board: dict) -> str:
    lines = ["🧾 Signal scoreboard — every pick, checked against reality"]
    for src in sorted(board):
        b = board[src]
        if not b["matured"]:
            lines.append(f"\n[{src}] {b['n']} picks, none matured yet")
            continue
        lines.append(
            f"\n[{src}] {b['n']} picks, {b['matured']} matured"
            f"\n  hit rate {b['hit_rate'] * 100:.0f}%"
            f" | avg return {b['avg_ret'] * 100:+.1f}%"
            f" | avg excess vs SPY {b['avg_excess'] * 100:+.1f}%"
        )
        for decade in sorted(b["calibration"]):
            c = b["calibration"][decade]
            lines.append(
                f"  said {decade}: hit {c['hit_rate'] * 100:.0f}% of {c['n']}"
            )
    lines.append(
        "\nNot advice — a hit is any positive return over the pick's horizon."
    )
    return "\n".join(lines)
