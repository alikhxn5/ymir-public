"""valuewatch — Graham intrinsic-value monitor (research toy, not advice).

V = EPS_ttm * (8.5 + 2g) * 4.4 / Y, Benjamin Graham's 1974 revision. Fixes
the two flaws the source repo shipped with: growth g is capped at 15% and
floored at 0, and tickers with EPS_ttm <= 0 are skipped instead of producing
a negative "value". g comes from a log-linear fit on positive quarterly EPS
(annualized); fewer than 4 positive quarters means g = 0, conservative.

Data sources and failure modes:
  - EPS: Yahoo quoteSummary (defaultKeyStatistics + earnings), which needs
    the cookie+crumb handshake — fc.yahoo.com sets the A3 cookie (the 404
    body is expected), then /v1/test/getcrumb. Session+crumb cached at
    module level, rebuilt once on 401/403. Yahoo is unofficial and TLS-
    fingerprints clients, so everything goes through curl_cffi browser
    impersonation; a blocked fetch skips the ticker, never crashes the job.
    Manual fallback for when Yahoo escalates: extras valuewatch.eps.
  - Price: latest close via _pricecache (never plain urllib — 429s).
  - Y: latest 10-year Treasury yield, _pricecache.fred_series("DGS10").

Nightly job re-scores the watch set (extras valuewatch.tickers plus any
type=="ticker" watchlist items) and alerts ONLY on threshold crossings —
price newly under 0.5*V ("bargain zone") or back above 1.0*V. First sighting
of a ticker baselines silently. State (including bargain_count, read by
morningbrief as a market-temperature line) lives in
DATA/valuewatch_state.json via write_json_atomic, written before notify so
a failed send drops rather than repeats. No LLM calls anywhere in the job.
"""

from __future__ import annotations

import json
import math
import re
import time
from datetime import date

import numpy as np

from .. import log
from ..config import DATA
from ..events import Message, Reply
from ..util import write_json_atomic
from . import _pricecache as _pc
from . import watchlist as _watchlist
from .base import Context, Plugin

_log = log.get("valuewatch")

STATE = DATA / "valuewatch_state.json"
DISCLAIMER = "research toy, not advice — Graham 1974 formula"
GROWTH_CAP = 15.0
GROWTH_FLOOR = 0.0
BARGAIN_RATIO = 0.5
FAIR_RATIO = 1.0
DEFAULT_HOUR = 5  # pre-dawn: state is fresh when the 7am brief reads it
_SLEEP_S = 0.3  # courtesy pause between per-ticker fetches
_TIMEOUT = 20
_QS_URL = (
    "https://query1.finance.yahoo.com/v10/finance/quoteSummary/{sym}"
    "?modules=defaultKeyStatistics%2Cearnings&crumb={crumb}"
)
_TICKER_RE = re.compile(r"^[A-Za-z][A-Za-z.\-]{0,9}$")
# words that sit between "check" and the symbol in natural phrasing
_STOPWORDS = {"the", "value", "of", "on", "for", "price", "intrinsic"}

try:  # optional at import time, like _pricecache: pure logic works without it
    from curl_cffi import requests as _cr
except Exception:  # noqa: BLE001 — any import failure just disables fetches
    _cr = None


def _norm(ticker: str) -> str:
    """Yahoo symbology: upper-case, class dots to dashes (BRK.B -> BRK-B)."""
    return ticker.strip().upper().replace(".", "-")


# --------------------------------------------------------------------------- #
# pure logic (unit-tested, no network)
# --------------------------------------------------------------------------- #

def graham_value(
    eps_ttm: float | None, growth_pct: float, dgs10_pct: float | None
) -> float | None:
    """V = EPS * (8.5 + 2g) * 4.4 / Y. None when EPS or Y is non-positive
    (the formula is meaningless for loss-makers, and Y=0 divides by zero)."""
    if eps_ttm is None or eps_ttm <= 0 or dgs10_pct is None or dgs10_pct <= 0:
        return None
    g = min(GROWTH_CAP, max(GROWTH_FLOOR, float(growth_pct)))
    return float(eps_ttm) * (8.5 + 2.0 * g) * 4.4 / float(dgs10_pct)


def estimate_growth(quarterly_eps: list[tuple[str, float]]) -> float:
    """Annualized EPS growth in percent from a log-linear fit on positive
    quarters, capped at 15 and floored at 0. Fewer than 4 positive quarters
    (young/erratic earnings) returns 0 — conservative by construction."""
    pos = sorted(
        (d, e)
        for d, e in quarterly_eps
        if isinstance(e, (int, float)) and e > 0
    )
    if len(pos) < 4:
        return 0.0
    try:
        d0 = date.fromisoformat(pos[0][0][:10])
        x = np.array(
            [(date.fromisoformat(d[:10]) - d0).days / 365.25 for d, _ in pos]
        )
        if float(np.ptp(x)) <= 0.0:
            return 0.0
        y = np.log(np.array([e for _, e in pos], dtype=float))
        slope = float(np.polyfit(x, y, 1)[0])
        g = (math.exp(slope) - 1.0) * 100.0
    except (ValueError, OverflowError):
        return 0.0
    return min(GROWTH_CAP, max(GROWTH_FLOOR, g))


def parse_quote_summary(payload: dict) -> dict | None:
    """quoteSummary JSON -> {"eps_ttm": float, "quarterly_eps": [(iso, eps)]}.
    None when trailingEps is missing — that ticker cannot be scored."""
    try:
        node = payload["quoteSummary"]["result"][0]
        eps = node["defaultKeyStatistics"]["trailingEps"]["raw"]
        eps = float(eps)
    except (LookupError, TypeError, ValueError):
        return None
    quarterly: list[tuple[str, float]] = []
    try:
        rows = node["earnings"]["earningsChart"]["quarterly"] or []
    except (LookupError, TypeError):
        rows = []
    for row in rows:
        try:
            q_eps = float(row["actual"]["raw"])
            q_date = str(row["periodEndDate"]["fmt"])
        except (LookupError, TypeError, ValueError):
            continue
        quarterly.append((q_date, q_eps))
    quarterly.sort()
    return {"eps_ttm": eps, "quarterly_eps": quarterly}


def zone_of(price: float, value: float) -> str:
    """bargain (< 0.5*V) / watch / above (> 1.0*V)."""
    ratio = price / value
    if ratio < BARGAIN_RATIO:
        return "bargain"
    if ratio > FAIR_RATIO:
        return "above"
    return "watch"


def crossing(prev_zone: str | None, new_zone: str) -> str | None:
    """Alert kind for a zone transition, or None. Unknown/absent prev
    (first sighting) is a silent baseline — no alert flood on install."""
    if prev_zone not in ("bargain", "watch", "above"):
        return None
    if new_zone == "bargain" and prev_zone != "bargain":
        return "bargain"
    if new_zone == "above" and prev_zone != "above":
        return "above"
    return None


def discover_tickers(watch_items: list, extras_tickers: list) -> list[str]:
    """Watch set: type=="ticker" watchlist items first, then extras
    valuewatch.tickers. Loose on shape (the watchlist mixes movies/artists),
    strict on symbols, deduped in order."""
    out: list[str] = []
    seen: set[str] = set()
    candidates: list[str] = []
    for it in watch_items or []:
        if isinstance(it, dict) and it.get("type") == "ticker":
            candidates.append(str(it.get("query") or it.get("ticker") or ""))
    for t in extras_tickers or []:
        if isinstance(t, str):
            candidates.append(t)
    for raw in candidates:
        raw = raw.strip()
        if not _TICKER_RE.match(raw):
            continue
        sym = _norm(raw)
        if sym not in seen:
            seen.add(sym)
            out.append(sym)
    return out


def score_ticker(
    ticker: str,
    price: float | None,
    eps_ttm: float | None,
    quarterly_eps: list[tuple[str, float]],
    dgs10_pct: float | None,
    growth_override: float | None = None,
) -> dict | None:
    """Combine fundamentals + price + yield into one scored row, or None
    when the ticker cannot be scored (no price, EPS <= 0, no yield)."""
    if price is None or price <= 0:
        return None
    g = (
        min(GROWTH_CAP, max(GROWTH_FLOOR, float(growth_override)))
        if growth_override is not None
        else estimate_growth(quarterly_eps)
    )
    value = graham_value(eps_ttm, g, dgs10_pct)
    if value is None:
        return None
    return {
        "ticker": _norm(ticker),
        "price": float(price),
        "value": value,
        "ratio": float(price) / value,
        "zone": zone_of(price, value),
        "growth_pct": g,
        "eps_ttm": float(eps_ttm),
    }


def evaluate(
    prev: dict,
    scores: list[dict],
    requested: list[str] | None = None,
    now_ts: float | None = None,
) -> tuple[dict, list[str]]:
    """Crossing state machine: previous state + fresh scores -> (new state,
    alert lines). Requested-but-unscored tickers (fetch failed this round)
    keep their prior entry so a transient outage can't manufacture a fresh
    baseline and a spurious alert later; dropped tickers are pruned.

    Total outage honesty: when tickers were requested and NOTHING scored
    (Yahoo block, curl_cffi missing), the carried-forward state keeps the
    PREVIOUS 'updated' stamp — a frozen monitor must look frozen, so
    consumers (morningbrief's bargain line) can age it out instead of
    reading months-old zones as today's."""
    prev_tickers = prev.get("tickers", {}) if isinstance(prev, dict) else {}
    now_ts = time.time() if now_ts is None else now_ts
    new_tickers: dict[str, dict] = {}
    alerts: list[str] = []
    for s in scores:
        sym = s["ticker"]
        prev_entry = prev_tickers.get(sym)
        prev_zone = prev_entry.get("zone") if isinstance(prev_entry, dict) else None
        kind = crossing(prev_zone, s["zone"])
        if kind == "bargain":
            alerts.append(
                f"🟢 {sym} entered the bargain zone: ${s['price']:,.2f} is under "
                f"0.5× intrinsic ${s['value']:,.2f} ({s['ratio']:.2f}×)"
            )
        elif kind == "above":
            alerts.append(
                f"⚪ {sym} back above intrinsic ${s['value']:,.2f} "
                f"at ${s['price']:,.2f}"
            )
        new_tickers[sym] = {
            "zone": s["zone"],
            "price": s["price"],
            "value": s["value"],
            "ratio": s["ratio"],
            "growth_pct": s["growth_pct"],
            "eps_ttm": s["eps_ttm"],
            "ts": now_ts,
        }
    if requested is not None:
        keep = set(requested)
        for sym, entry in prev_tickers.items():
            if sym not in new_tickers and sym in keep and isinstance(entry, dict):
                new_tickers[sym] = entry
    bargain_count = sum(
        1 for e in new_tickers.values() if e.get("zone") == "bargain"
    )
    updated_ts = now_ts
    if requested and not scores:
        prev_updated = prev.get("updated") if isinstance(prev, dict) else None
        if isinstance(prev_updated, (int, float)):
            updated_ts = prev_updated  # nothing scored: don't pretend freshness
    state = {
        "tickers": new_tickers,
        "bargain_count": bargain_count,
        "updated": updated_ts,
    }
    return state, alerts


def _fmt_row(s: dict) -> str:
    return (
        f"{s['ticker']}: ${s['price']:,.2f} vs V ${s['value']:,.2f} — "
        f"{s['ratio']:.2f}×, {s['zone']} (g {s['growth_pct']:.1f}%, "
        f"EPS {s['eps_ttm']:.2f})"
    )


def format_table(scores: list[dict]) -> str:
    if not scores:
        body = (
            "No scoreable tickers — add extras valuewatch.tickers "
            "(loss-makers are skipped: Graham needs positive EPS)."
        )
    else:
        body = "📐 Graham value watch:\n" + "\n".join(
            _fmt_row(s) for s in sorted(scores, key=lambda s: s["ratio"])
        )
    return f"{body}\n{DISCLAIMER}"


def format_alerts(lines: list[str]) -> str:
    return "📐 Value watch:\n" + "\n".join(lines) + f"\n{DISCLAIMER}"


def format_check(s: dict | None, ticker: str = "") -> str:
    if s is None:
        return (
            f"Couldn't score {ticker or 'that ticker'}: it needs a positive "
            f"trailing EPS, a live price, and a fresh 10-year yield.\n{DISCLAIMER}"
        )
    return f"{_fmt_row(s)}\n{DISCLAIMER}"


def parse_command(text: str) -> tuple[str, str | None]:
    """("check", SYM) for 'value check NVDA' phrasings, else ("watch", None)."""
    tokens = re.findall(r"[A-Za-z.\-$]+", text or "")
    for i, tok in enumerate(tokens):
        if tok.lower() != "check":
            continue
        for cand in tokens[i + 1:]:
            cand = cand.lstrip("$")
            if cand.lower() in _STOPWORDS:
                continue
            if _TICKER_RE.match(cand):
                return "check", _norm(cand)
        break
    return "watch", None


# --------------------------------------------------------------------------- #
# network (thin, untested — parsing above is the tested part)
# --------------------------------------------------------------------------- #

_session = None
_crumb: str | None = None


def _crumb_session():
    """Cookie+crumb handshake, cached module-level. fc.yahoo.com answers 404
    but sets the A3 cookie the crumb endpoint requires."""
    global _session, _crumb
    if _cr is None:
        raise RuntimeError("curl_cffi not installed — fundamentals fetch disabled")
    if _session is not None and _crumb:
        return _session, _crumb
    s = _cr.Session(impersonate="chrome", timeout=_TIMEOUT)
    s.get("https://fc.yahoo.com")
    r = s.get("https://query1.finance.yahoo.com/v1/test/getcrumb")
    crumb = (r.text or "").strip()
    if r.status_code != 200 or not crumb or "<" in crumb:
        raise RuntimeError(f"yahoo crumb handshake failed ({r.status_code})")
    _session, _crumb = s, crumb
    return s, crumb


def _reset_crumb() -> None:
    global _session, _crumb
    _session, _crumb = None, None


def fetch_fundamentals(ticker: str) -> dict | None:
    """quoteSummary -> {"eps_ttm", "quarterly_eps"} or None. One retry with
    a fresh crumb on 401/403 (crumbs expire with the session cookie)."""
    sym = _norm(ticker)
    for attempt in (0, 1):
        try:
            s, crumb = _crumb_session()
            r = s.get(_QS_URL.format(sym=sym, crumb=crumb))
        except Exception as e:  # noqa: BLE001 — a dead session must not crash the job
            _log.warning("fundamentals %s: %s", sym, e)
            return None
        if r.status_code in (401, 403) and attempt == 0:
            _reset_crumb()
            continue
        if r.status_code != 200:
            _log.warning("quoteSummary %s -> %s", sym, r.status_code)
            return None
        try:
            return parse_quote_summary(r.json())
        except ValueError:
            return None
    return None


def _latest(bars: list[tuple[str, float]]) -> float | None:
    return bars[-1][1] if bars else None


def _score_set(tickers: list[str], overrides: dict) -> list[dict]:
    """Score a set of tickers. Blocking (network + file IO): call via
    ctx.tasks.run_sync. Per-ticker best-effort; raises RuntimeError only
    when DGS10 itself is unavailable (nothing can be scored without Y)."""
    y = _latest(_pc.fred_series("DGS10"))
    if y is None or y <= 0:
        raise RuntimeError("DGS10 unavailable — cannot compute intrinsic values")
    ov_map = {
        _norm(k): v
        for k, v in (overrides or {}).items()
        if isinstance(k, str) and isinstance(v, dict)
    }
    scores: list[dict] = []
    for i, sym in enumerate(tickers):
        try:
            ov = ov_map.get(sym)
            if ov is not None and "eps_ttm" in ov:
                eps = float(ov["eps_ttm"])
                quarters: list[tuple[str, float]] = []
                g_ov = ov.get("growth_pct")
                g_ov = float(g_ov) if g_ov is not None else 0.0
            else:
                fund = fetch_fundamentals(sym)
                if fund is None:
                    continue
                eps = fund["eps_ttm"]
                quarters = fund["quarterly_eps"]
                g_ov = None
            price = _latest(_pc.get_daily_closes(sym))
            s = score_ticker(sym, price, eps, quarters, y, growth_override=g_ov)
            if s is not None:
                scores.append(s)
        except Exception as e:  # noqa: BLE001 — one bad symbol must not stop the set
            _log.warning("score %s failed: %s", sym, e)
        if i + 1 < len(tickers):
            time.sleep(_SLEEP_S)
    return scores


# --------------------------------------------------------------------------- #
# plugin
# --------------------------------------------------------------------------- #

class ValueWatchPlugin(Plugin):
    name = "valuewatch"
    intents = ("value",)
    description = (
        "Graham intrinsic-value monitor: 'value check NVDA' scores one "
        "ticker, 'value watch' tables the watch set (research toy, not advice)."
    )

    async def handle(self, msg: Message, params: dict, ctx: Context) -> Reply:
        vw_cfg = ctx.extras.get("valuewatch", {}) or {}
        overrides = vw_cfg.get("eps", {}) or {}
        action, sym = parse_command(msg.text or "")
        p_ticker = str(params.get("ticker") or "").strip()
        if p_ticker and _TICKER_RE.match(p_ticker):
            action, sym = "check", _norm(p_ticker)
        try:
            if action == "check" and sym:
                scores = await ctx.tasks.run_sync(_score_set, [sym], overrides)
                return Reply(
                    text=format_check(scores[0] if scores else None, ticker=sym)
                )
            # watchlist read is blocking file IO — keep it off the event loop
            items = await ctx.tasks.run_sync(_watchlist._load)
            tickers = discover_tickers(items, vw_cfg.get("tickers") or [])
            if not tickers:
                return Reply(
                    text=(
                        "Nothing on the value watch set. Add tickers via extras "
                        f"valuewatch.tickers.\n{DISCLAIMER}"
                    )
                )
            scores = await ctx.tasks.run_sync(_score_set, tickers, overrides)
            return Reply(text=format_table(scores))
        except RuntimeError as e:
            return Reply(text=f"Value check unavailable: {e}.\n{DISCLAIMER}")

    @staticmethod
    def _tick(extras: dict) -> str | None:
        """One nightly re-score. Blocking: call via ctx.tasks.run_sync.
        Returns alert text or None. State is written BEFORE the caller
        notifies, so a failed send drops rather than repeats."""
        vw_cfg = extras.get("valuewatch", {}) or {}
        tickers = discover_tickers(_watchlist._load(), vw_cfg.get("tickers") or [])
        if not tickers:
            return None
        scores = _score_set(tickers, vw_cfg.get("eps") or {})
        try:
            prev = json.loads(STATE.read_text())
            if not isinstance(prev, dict):
                prev = {}
        except (OSError, ValueError):
            prev = {}
        state, alerts = evaluate(prev, scores, requested=tickers)
        write_json_atomic(STATE, state)
        if not alerts:
            return None
        return format_alerts(alerts)

    async def startup(self, ctx: Context) -> None:
        chat_id = ctx.config.imessage.chat_identifier
        if not chat_id or ctx.scheduler is None:
            return
        vw_cfg = ctx.extras.get("valuewatch", {}) or {}
        try:
            hour = int(vw_cfg.get("hour", DEFAULT_HOUR))
        except (TypeError, ValueError):
            hour = DEFAULT_HOUR

        async def _nightly() -> None:
            try:
                text = await ctx.tasks.run_sync(self._tick, ctx.extras)
            except Exception:  # noqa: BLE001 — never crash the loop
                _log.exception("valuewatch nightly tick failed")
                return
            if text:
                await ctx.notify(chat_id, Reply(text=text))

        ctx.scheduler.register("valuewatch_nightly", _nightly, at_hour=hour)
