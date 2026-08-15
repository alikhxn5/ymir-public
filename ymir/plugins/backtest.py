"""backtest — measure whether the external LSTM model's signals have real edge.

Joins the model's per-ticker probability signals (from mlsignals / the predictor's
signals/live_scores_*.csv) to REALIZED forward returns computed from the same
processed price history, and reports edge metrics per horizon: rank IC (does a
higher predicted probability actually correspond to a higher forward return?),
the buy-candidate hit rate vs the universe base rate, and the buy-vs-universe
mean-forward-return spread.

HONESTY CAVEATS baked into the report — this is not a green light to trade:
  1. LEAKAGE: the shipped model records no train/test split (meta has only
     feature_cols/window_size/horizons), so historical as-of dates may be dates
     the model TRAINED on. In-sample evaluation OVERSTATES edge. The only clean
     read is signals generated GOING FORWARD (dates after the model was frozen).
  2. Overlapping horizons and no transaction costs/slippage — the spread is a
     raw signal-quality read, not a tradeable P&L.
  3. Survivorship / point-in-time: uses whatever tickers are in the processed
     data now, not the historical index membership.

So: strong edge here is INCONCLUSIVE (could be leakage); weak edge even here is a
genuine red flag. The tool's real value is re-running it on forward signals as
they accumulate. Intent: "backtest" — "model edge", "signal backtest".

Pure functions (evaluate / forward_return / _spearman) are dependency-light
(numpy only) and unit-tested with synthetic data — no TF, no model load.
"""

from __future__ import annotations

import csv
from datetime import date as _date, timedelta as _td
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np

from .. import log
from ..config import WORK
from ..events import Message, Reply
from .base import Context, Plugin

_log = log.get("backtest")

# horizon label -> trading days forward (5-day week, ~21/mo, ~126/6mo)
HORIZON_DAYS = {"1d": 1, "1w": 5, "1m": 21, "6m": 126}

_BUY = "buy_candidate"


# --------------------------------------------------------------------------- #
# price history (processed CSVs) — pure stdlib
# --------------------------------------------------------------------------- #

def load_prices(proc_dir: Path, tickers: Optional[set] = None) -> Dict[str, dict]:
    """Load {ticker: {"closes": np.ndarray, "idx": {date_str: i}}} from the
    processed *_daily_processed.csv files. Only `tickers` if given."""
    out: Dict[str, dict] = {}
    if not proc_dir.is_dir():
        return out
    for path in proc_dir.glob("*_daily_processed.csv"):
        ticker = path.name.replace("_daily_processed.csv", "").upper()
        if tickers is not None and ticker not in tickers:
            continue
        dates: List[str] = []
        closes: List[float] = []
        try:
            with path.open(newline="") as f:
                for r in csv.DictReader(f):
                    d = (r.get("date") or "").strip()[:10]
                    try:
                        c = float(r.get("close"))
                    except (TypeError, ValueError):
                        continue
                    if d:
                        dates.append(d)
                        closes.append(c)
        except (OSError, csv.Error):
            continue
        if dates:
            out[ticker] = {
                "closes": np.asarray(closes, dtype=float),
                "idx": {d: i for i, d in enumerate(dates)},
            }
    return out


def forward_return(
    prices: Dict[str, dict], ticker: str, as_of: str, horizon_days: int
) -> Optional[float]:
    """Realized simple return from as_of close to the close `horizon_days`
    trading days later. None if the ticker/date is unknown or the forward bar
    is beyond the available data (no peeking past the series end)."""
    p = prices.get(ticker.upper())
    if not p:
        return None
    i = p["idx"].get(as_of[:10])
    if i is None:
        return None
    j = i + horizon_days
    closes = p["closes"]
    if j >= len(closes):
        return None
    c0 = closes[i]
    if not c0 or c0 <= 0:
        return None
    return float(closes[j] / c0 - 1.0)


# --------------------------------------------------------------------------- #
# signal rows (live_scores_*.csv)
# --------------------------------------------------------------------------- #

def load_signal_rows(scores_dir: Path) -> List[dict]:
    """Read every live_scores_*.csv under scores_dir (RECURSIVELY, so a
    signals/history/ walk-forward archive is included) into flat rows. Each
    row's as_of_close_date is the last bar the model saw, so many as-of runs
    coexist as a walk-forward history. rglob (not glob) is deliberate: it keeps
    the archive out of mlsignals' top-level 'latest signal' read while still
    feeding the backtest."""
    rows: List[dict] = []
    if not scores_dir.is_dir():
        return rows
    for path in sorted(scores_dir.rglob("live_scores_*.csv")):
        try:
            with path.open(newline="") as f:
                for r in csv.DictReader(f):
                    rows.append(r)
        except (OSError, csv.Error):
            continue
    return rows


# --------------------------------------------------------------------------- #
# metrics — pure
# --------------------------------------------------------------------------- #

def _spearman(x: np.ndarray, y: np.ndarray) -> Optional[float]:
    """Spearman rank correlation via Pearson on ranks (no scipy needed). Returns
    None when undefined (fewer than 3 points, or either input constant). Ties get
    ordinal ranks — a fine approximation for continuous probs/returns."""
    if len(x) < 3:
        return None
    # guard on the ORIGINAL arrays: a constant input has no rank correlation.
    # (argsort would hand even all-equal values distinct ordinal ranks.)
    if np.std(x) == 0 or np.std(y) == 0:
        return None
    rx = np.argsort(np.argsort(x)).astype(float)
    ry = np.argsort(np.argsort(y)).astype(float)
    return float(np.corrcoef(rx, ry)[0, 1])


def evaluate(rows: List[dict], prices: Dict[str, dict]) -> Dict[str, Any]:
    """Per-horizon edge metrics joining signal probabilities to realized forward
    returns. Returns {"horizons": {h: {...}}, "n_rows": N, "n_evaluated": M}."""
    per: Dict[str, dict] = {}
    n_eval = 0
    for h, hdays in HORIZON_DAYS.items():
        probs, fwds, is_buy = [], [], []
        for r in rows:
            if (r.get("best_horizon") or "").strip() != h:
                continue
            try:
                prob = float(r.get("best_pred_prob"))
            except (TypeError, ValueError):
                continue
            if prob != prob:  # NaN
                continue
            fr = forward_return(
                prices, (r.get("ticker") or "").strip(),
                (r.get("as_of_close_date") or "").strip(), hdays,
            )
            if fr is None:
                continue
            probs.append(prob)
            fwds.append(fr)
            is_buy.append((r.get("status") or "").strip() == _BUY)
        if not probs:
            continue
        probs_a = np.asarray(probs)
        fwds_a = np.asarray(fwds)
        buy_mask = np.asarray(is_buy, dtype=bool)
        n_eval += len(probs)
        buys = fwds_a[buy_mask]
        per[h] = {
            "n": int(len(probs)),
            "n_buys": int(buy_mask.sum()),
            "rank_ic": _spearman(probs_a, fwds_a),
            "universe_mean_fwd": float(fwds_a.mean()),
            "universe_hit_rate": float((fwds_a > 0).mean()),
            "buy_mean_fwd": float(buys.mean()) if buys.size else None,
            "buy_hit_rate": float((buys > 0).mean()) if buys.size else None,
            "edge_vs_universe": (float(buys.mean() - fwds_a.mean()) if buys.size else None),
        }
    return {"horizons": per, "n_rows": len(rows), "n_evaluated": n_eval}


# --------------------------------------------------------------------------- #
# engine (honesty kit) — portfolio curves, entry-mode guard, control arms,
# factor harness. Pure numpy; price series come from _pricecache bars via
# bars_to_series. Ported from the LosingLoonies congress-trading engine:
# the design decisions that keep a hobby backtest from lying.
# --------------------------------------------------------------------------- #

MAX_ENTRY_GAP_DAYS = 7  # reused-symbol guard, same rule as _pricecache


def bars_to_series(bars: List[tuple]) -> dict:
    """[(iso_date, close)] -> {"closes": ndarray, "idx": {date: i}, "dates"}."""
    dates = [d for d, _ in bars]
    return {
        "closes": np.asarray([c for _, c in bars], dtype=float),
        "idx": {d: i for i, d in enumerate(dates)},
        "dates": dates,
    }


def _at_or_after(series: dict, date_iso: str, max_gap_days: int = MAX_ENTRY_GAP_DAYS) -> Optional[int]:
    """Positional index of the first bar at/after date_iso, None when the
    first available mark is more than max_gap_days later (or none exists)."""
    target = date_iso[:10]
    for i, d in enumerate(series["dates"]):
        if d >= target:
            gap = (_date.fromisoformat(d) - _date.fromisoformat(target)).days
            return i if gap <= max_gap_days else None
    return None


def _at_or_before(series: dict, date_iso: str) -> Optional[int]:
    target = date_iso[:10]
    best = None
    for i, d in enumerate(series["dates"]):
        if d <= target:
            best = i
        else:
            break
    return best


def equity_curve(
    trades: List[dict],
    prices: Dict[str, dict],
    spy: dict,
    start_capital: float = 10_000.0,
) -> dict:
    """Equal-weight DAILY-rebalanced portfolio over resolved position windows
    ({ticker, entry_date, exit_date}), on SPY's trading-day calendar.

    Each day's portfolio return is the MEAN of the open positions' daily
    pct-changes, compounded from start_capital. Sequential compounding of
    thousands of overlapping trade returns is not a portfolio — this is.
    """
    n = len(spy["dates"])
    sums = np.zeros(n)
    counts = np.zeros(n)
    for t in trades:
        s = prices.get(str(t.get("ticker", "")).upper())
        if not s:
            continue
        i0 = _at_or_after(s, t["entry_date"])
        i1 = _at_or_before(s, t["exit_date"])
        if i0 is None or i1 is None or i1 <= i0:
            continue
        closes = s["closes"]
        for k in range(i0 + 1, i1 + 1):
            cal = spy["idx"].get(s["dates"][k])
            if cal is None or closes[k - 1] <= 0:
                continue
            sums[cal] += closes[k] / closes[k - 1] - 1.0
            counts[cal] += 1
    daily = np.divide(sums, counts, out=np.zeros(n), where=counts > 0)
    portfolio = start_capital * np.cumprod(1.0 + daily)
    spy_curve = start_capital * spy["closes"] / spy["closes"][0]
    return {
        "dates": list(spy["dates"]),
        "portfolio": portfolio,
        "spy": spy_curve,
        "open_positions": counts.astype(int),
    }


def run_trades(
    signals: List[dict],
    prices: Dict[str, dict],
    spy: dict,
    entry_mode: str,
    hold_days: Optional[int] = None,
    allow_open: bool = False,
    i_know_this_is_impossible: bool = False,
) -> List[dict]:
    """Per-trade backtest with the anti-cheating switch.

    entry_mode "knowable": enter the first bar STRICTLY AFTER knowable_date —
    the first day a real follower could act. "signal_date": enter at/after
    signal_date, which is IMPOSSIBLE for disclosure-shaped data (nobody knows
    yet); refused when any row's knowable_date differs, unless the caller
    passes i_know_this_is_impossible=True (false-peak comparisons only).

    Signals: {ticker, signal_date, knowable_date, exit_date?}. Exit at
    exit_date when given, else hold_days positions after entry. A trade whose
    exit lies beyond the data is marked open=True (allow_open) or dropped —
    never silently clamped. Every row carries the same-window SPY return.
    """
    if entry_mode not in ("knowable", "signal_date"):
        raise ValueError(f"unknown entry_mode {entry_mode!r}")
    if entry_mode == "signal_date" and not i_know_this_is_impossible:
        for sig in signals:
            if str(sig.get("knowable_date") or sig["signal_date"]) != str(sig["signal_date"]):
                raise ValueError(
                    "signal_date entry on disclosure-shaped data is the false"
                    " peak — pass i_know_this_is_impossible=True if this is a"
                    " deliberate comparison arm"
                )
    rows: List[dict] = []
    for sig in signals:
        s = prices.get(str(sig.get("ticker", "")).upper())
        if not s:
            continue
        if entry_mode == "knowable":
            base = str(sig.get("knowable_date") or sig["signal_date"])[:10]
            target = (_date.fromisoformat(base) + _td(days=1)).isoformat()
        else:
            target = str(sig["signal_date"])[:10]
        i0 = _at_or_after(s, target)
        if i0 is None:
            continue
        if sig.get("exit_date"):
            exit_target = str(sig["exit_date"])[:10]
            i1 = _at_or_before(s, exit_target)
            beyond = i1 is None or i1 <= i0
            if not beyond:
                # data may simply end before exit_date (delisting, short
                # vendor history): a last bar more than MAX_ENTRY_GAP_DAYS
                # before the requested exit is beyond-data, not a close —
                # keeps the never-silently-clamped contract symmetric with
                # the hold_days path
                lag = (_date.fromisoformat(exit_target)
                       - _date.fromisoformat(s["dates"][i1])).days
                beyond = lag > MAX_ENTRY_GAP_DAYS
        else:
            if hold_days is None:
                raise ValueError("need hold_days or per-signal exit_date")
            i1 = i0 + hold_days
            beyond = i1 >= len(s["closes"])
        is_open = False
        if beyond:
            if not allow_open:
                continue
            i1 = len(s["closes"]) - 1
            is_open = True
            if i1 <= i0:
                continue
        entry, exit_ = float(s["closes"][i0]), float(s["closes"][i1])
        if entry <= 0:
            continue
        entry_d, exit_d = s["dates"][i0], s["dates"][i1]
        spy_ret = None
        j0, j1 = _at_or_after(spy, entry_d), _at_or_before(spy, exit_d)
        if j0 is not None and j1 is not None and spy["closes"][j0] > 0:
            spy_ret = float(spy["closes"][j1] / spy["closes"][j0] - 1.0)
        ret = exit_ / entry - 1.0
        rows.append({
            "ticker": str(sig["ticker"]).upper(),
            "entry_date": entry_d,
            "exit_date": exit_d,
            "entry": entry,
            "exit": exit_,
            "ret": ret,
            "spy_ret": spy_ret,
            "excess": (ret - spy_ret) if spy_ret is not None else None,
            "open": is_open,
        })
    return rows


def random_baseline(
    rets_by_ticker: Dict[str, float],
    n_picks: int,
    n_trials: int = 50,
    seed: int = 0,
    strategy_ret: Optional[float] = None,
) -> dict:
    """Mean return of random n_picks portfolios from the same universe — the
    control that separates a signal from luck. Seeded for reproducibility.
    With strategy_ret, adds z = how many sigmas the strategy sits above
    random picking (a z under ~2 is indistinguishable from luck)."""
    tickers = sorted(rets_by_ticker)
    rets = np.asarray([rets_by_ticker[t] for t in tickers])
    n_picks = min(n_picks, len(tickers))
    rng = np.random.default_rng(seed)
    trials = np.asarray([
        rets[rng.choice(len(rets), size=n_picks, replace=False)].mean()
        for _ in range(n_trials)
    ])
    out = {"mean": float(trials.mean()), "std": float(trials.std())}
    if strategy_ret is not None:
        out["z"] = (
            float((strategy_ret - out["mean"]) / out["std"]) if out["std"] > 0 else 0.0
        )
    return out


def composite_rank(table: Dict[str, Dict[str, float]]) -> List[tuple]:
    """Cross-sectional z-score each factor, sum into one composite, rank
    descending. Scale-free by construction; ties break on ticker for
    determinism. The harness that lets a factor idea be killed honestly."""
    tickers = sorted(table)
    factors = sorted({f for v in table.values() for f in v})
    total = np.zeros(len(tickers))
    for f in factors:
        vals = np.asarray([float(table[t].get(f, 0.0)) for t in tickers])
        std = vals.std()
        if std > 0:
            total += (vals - vals.mean()) / std
    ranked = sorted(zip(tickers, total.tolist()), key=lambda x: (-x[1], x[0]))
    return ranked


def top_k(ranked: List[tuple], k: int) -> List[str]:
    return [t for t, _ in ranked[:k]]


def monthly_ic(scores: Dict[str, float], fwd_rets: Dict[str, float]) -> Optional[float]:
    """Spearman rank IC between one period's scores and realized forward
    returns over the common tickers. None when undefined (<3 names)."""
    common = sorted(set(scores) & set(fwd_rets))
    if len(common) < 3:
        return None
    return _spearman(
        np.asarray([scores[t] for t in common]),
        np.asarray([fwd_rets[t] for t in common]),
    )


def entity_stats(rows: List[dict], min_trades: int = 5) -> Dict[str, dict]:
    """Per-entity track record over trade rows carrying entity/ret/excess.
    Entities under min_trades are dropped — one lucky trade is not a record."""
    grouped: Dict[str, list] = {}
    for r in rows:
        grouped.setdefault(str(r.get("entity")), []).append(r)
    out: Dict[str, dict] = {}
    for ent, rs in grouped.items():
        if len(rs) < min_trades:
            continue
        rets = np.asarray([r["ret"] for r in rs], dtype=float)
        exc = np.asarray([r["excess"] for r in rs], dtype=float)
        out[ent] = {
            "n": len(rs),
            "win_rate": float((rets > 0).mean()),
            "beat_spy_rate": float((exc > 0).mean()),
            "avg_excess": float(exc.mean()),
        }
    return out


# --------------------------------------------------------------------------- #
# report
# --------------------------------------------------------------------------- #

def _pct(x: Optional[float]) -> str:
    return "n/a" if x is None else f"{x * 100:+.2f}%"


def _num(x: Optional[float]) -> str:
    return "n/a" if x is None else f"{x:+.3f}"


def format_report(metrics: Dict[str, Any]) -> str:
    per = metrics.get("horizons", {})
    lines = [
        "📊 LSTM signal backtest — edge vs realized forward returns",
        f"evaluated {metrics.get('n_evaluated', 0)} signal-rows"
        f" from {metrics.get('n_rows', 0)} total",
    ]
    if not per:
        lines.append("No horizon had signals that could be joined to forward"
                     " returns (need older as-of dates so the horizon completes).")
    for h in ("1d", "1w", "1m", "6m"):
        m = per.get(h)
        if not m:
            continue
        lines.append(
            f"\n[{h}] n={m['n']} (buys={m['n_buys']})"
            f"\n  rank IC (prob→fwd return): {_num(m['rank_ic'])}"
            f"\n  buy avg fwd {_pct(m['buy_mean_fwd'])} vs universe {_pct(m['universe_mean_fwd'])}"
            f"  → edge {_pct(m['edge_vs_universe'])}"
            f"\n  buy hit-rate {_pct(m['buy_hit_rate'])} vs universe {_pct(m['universe_hit_rate'])}"
        )
    lines.append(
        "\n⚠️ Honest read: the shipped model records no train/test split, so"
        " these as-of dates may be IN-SAMPLE — strong edge here is inconclusive"
        " (possible leakage), weak edge is a real red flag. No costs/slippage;"
        " raw signal quality only. Re-run on signals generated GOING FORWARD for"
        " a clean measure."
    )
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# plugin
# --------------------------------------------------------------------------- #

def _mlcfg(ctx: Context) -> dict:
    c = ctx.extras.get("mlsignals", {})
    return c if isinstance(c, dict) else {}


def run_evaluation(repo: Path) -> Dict[str, Any]:
    """Load the model's signal history + processed prices under `repo` and
    evaluate. Blocking — call via ctx.tasks.run_sync."""
    scores_dir = repo / "signals"
    proc_dir = repo / "TrainingData" / "indicators_data" / "processed" / "stocksData"
    rows = load_signal_rows(scores_dir)
    tickers = {(r.get("ticker") or "").strip().upper() for r in rows if r.get("ticker")}
    prices = load_prices(proc_dir, tickers or None)
    return evaluate(rows, prices)


class BacktestPlugin(Plugin):
    name = "backtest"
    intents = ("backtest",)
    description = (
        "Measure whether the LSTM model's signals have real edge — joins its"
        " probabilities to realized forward returns and reports rank IC, hit"
        " rate, and buy-vs-universe spread per horizon. Ask to 'backtest the"
        " model' or check its 'signal edge'."
    )
    timeout = 120.0

    async def handle(self, msg: Message, params: dict, ctx: Context) -> Reply:
        mlcfg = _mlcfg(ctx)
        repo = str(mlcfg.get("repo", "") or "").strip()
        if not repo:
            return Reply(
                text="No model configured — set mlsignals.repo to the LSTM"
                " predictor folder (needs a signals/ history to evaluate)."
            )
        try:
            metrics = await ctx.tasks.run_sync(run_evaluation, Path(repo).expanduser())
        except Exception as e:  # noqa: BLE001 — never crash on a bad repo
            _log.exception("backtest failed")
            return Reply(text=f"Couldn't run the backtest: {e}")
        if not metrics.get("n_evaluated"):
            return Reply(
                text="No signals could be joined to forward returns yet. Generate"
                " model signals at older as-of dates (so horizons complete) under"
                f" {repo}/signals/, then re-run."
            )
        report = format_report(metrics)

        def _persist() -> None:
            # machine-readable copy for the record
            WORK.mkdir(parents=True, exist_ok=True)
            (WORK / "backtest_last.txt").write_text(report)

        try:
            await ctx.tasks.run_sync(_persist)  # file IO off the event loop
        except OSError:
            pass
        return Reply(text=report)
