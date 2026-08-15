"""mlsignals — bridge to an external LSTM stock-signal model (out-of-process).

Ymir consumes the BUY/NO_BUY signals produced by an external Conv1D+LSTM
predictor (github: LSTM_AI_Stock_Predictor) WITHOUT importing it. That project
pins tensorflow==2.10 / keras==2.10 / torch / numpy 1.24 — none of which install
on Ymir's Python 3.14 venv, and forcing them would shatter Ymir's own pinned
numpy>=2.4 / scipy stack. So the model stays in ITS OWN venv and Ymir only:

  1. READS its latest signal CSVs  (signals/live_scores_<date>.csv,
     live_decision_<date>.csv) — pure stdlib csv, no heavy deps; and
  2. optionally REFRESHES them by shelling out to the model's OWN python
     (config mlsignals.python), never Ymir's — gated on mlsignals.refresh,
     which additionally needs the model's paid data key configured on its side.

The signal, honestly: the model emits, per ticker, an MC-dropout mean
probability that the name gives "above-normal" returns at its best horizon
(1d/1w/1m/6m) plus the MC-dropout std (its own uncertainty). `adj_prob =
pred_prob - std_factor*std`; status is 'buy_candidate' when adj_prob clears the
min-accepted gate. This is ONE probabilistic input, not advice and not a
guarantee — the std is the model's honesty about how unsure it is; respect it.

Intents: "mlsignals" — "model signals", "lstm buys", "quant signal".

The markets plugin, when markets.use_ml_signals is on, calls read_latest_signals
here to CORROBORATE its actionable-upside section (agree/diverge with the LLM's
own read).

config.json extras block ("mlsignals"):
    "mlsignals": {
        "enabled": true,
        "repo": "/path/to/LSTM_AI_Stock_Predictor-main",
        "python": "",          // model venv python for refresh; "" = read-only
        "refresh": false,      // shell out to refresh before reading (needs key)
        "min_accepted": 0.2,
        "std_factor": 0.0,
        "mc_samples": 25,
        "max_age_days": 5,     // ignore signals older than this
        "top_n": 6,
        "refresh_hour": null   // local hour 0-23 for a daily refresh job, or null
    }
"""

from __future__ import annotations

import csv
import os
import subprocess
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from .. import log
from ..events import Message, Reply
from . import _signalstore
from .base import Context, Plugin

_log = log.get("mlsignals")

# The not-advice / uncertainty framing, appended to any surfaced signal.
_FRAMING = (
    "LSTM model signal — a probability, not advice or a guarantee; the ± is the"
    " model's own uncertainty. One input among many; size positions accordingly."
)

_BUY_STATUS = "buy_candidate"


async def _ledger(ctx: Context, sig: Optional[Dict[str, Any]]) -> None:
    """Log surfaced buy_candidates to the signal ledger (dedupe by as-of date
    makes repeat reads no-ops). Module-level on purpose: base.py wraps every
    coroutine on a Plugin subclass with a self-expecting principal scope.
    Never lets logging break a reply.

    STALE signals are never ledgered: log_ml_buys keys the row to the
    model's as_of_date, so logging a days-old file would score returns
    earned BEFORE the pick was surfaced — exactly the look-ahead the
    ledger's point-in-time discipline exists to prevent."""
    if not sig or not sig.get("buys") or sig.get("stale"):
        return
    try:
        n = await ctx.tasks.run_sync(_signalstore.log_ml_buys, sig)
        if n:
            _log.info("signalstore: logged %d ml buy(s)", n)
    except Exception:  # noqa: BLE001
        _log.exception("signalstore ml logging failed")


# --------------------------------------------------------------------------- #
# config
# --------------------------------------------------------------------------- #

def _cfg(ctx: Context) -> dict:
    c = ctx.extras.get("mlsignals", {})
    return c if isinstance(c, dict) else {}


def _repo(cfg: dict) -> Optional[Path]:
    raw = str(cfg.get("repo", "") or "").strip()
    if not raw:
        return None
    return Path(raw).expanduser()


def _float(cfg: dict, key: str, default: float) -> float:
    try:
        return float(cfg.get(key, default))
    except (TypeError, ValueError):
        return default


def _int(cfg: dict, key: str, default: int) -> int:
    try:
        return int(cfg.get(key, default))
    except (TypeError, ValueError):
        return default


# --------------------------------------------------------------------------- #
# reading signals — pure stdlib, no pandas / TF
# --------------------------------------------------------------------------- #

def _parse_float(v: Any) -> Optional[float]:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    # NaN != NaN — treat as missing
    return f if f == f else None


def _latest_scores_file(repo: Path) -> Optional[Path]:
    sig_dir = repo / "signals"
    if not sig_dir.is_dir():
        return None
    files = sorted(sig_dir.glob("live_scores_*.csv"))
    return files[-1] if files else None


def _signal_date(path: Path, run_date: str) -> Optional[date]:
    # Prefer the run_date column value; fall back to the date in the filename
    # (live_scores_YYYY-MM-DD.csv).
    for candidate in (run_date, path.stem.replace("live_scores_", "")):
        try:
            return datetime.strptime(candidate, "%Y-%m-%d").date()
        except (ValueError, TypeError):
            continue
    return None


def read_latest_signals(
    repo: Path, max_age_days: int = 5, today: Optional[date] = None
) -> Optional[Dict[str, Any]]:
    """Read the newest live_scores CSV under repo/signals/. Returns a dict:
        {as_of_date, run_date, age_days, total, buys: [ {ticker, prob, std,
         adj_prob, horizon, close} ... sorted by adj_prob desc ], stale}
    or None when there is no signal file at all. `stale` flags an age over
    max_age_days (kept in the payload so callers can decide, rather than hiding
    it). Never raises — a malformed file yields None."""
    try:
        path = _latest_scores_file(repo)
        if path is None:
            return None
        rows: List[dict] = []
        with path.open(newline="") as f:
            for r in csv.DictReader(f):
                rows.append(r)
        if not rows:
            return None
        run_date = str(rows[0].get("run_date") or "").strip()
        # The actual last daily bar fed to the model (may lag run_date badly if
        # the data feed is stale) — surfaced so a run on old data can't look current.
        data_through = ""
        for r in rows:
            v = (r.get("as_of_close_date") or "").strip()
            if v:
                data_through = v
                break
        buys: List[Dict[str, Any]] = []
        for r in rows:
            if (r.get("status") or "").strip() != _BUY_STATUS:
                continue
            prob = _parse_float(r.get("best_pred_prob"))
            adj = _parse_float(r.get("best_adj_prob"))
            if prob is None or adj is None:
                continue
            buys.append({
                "ticker": (r.get("ticker") or "").strip().upper(),
                "prob": prob,
                "std": _parse_float(r.get("best_pred_std")) or 0.0,
                "adj_prob": adj,
                "horizon": (r.get("best_horizon") or "").strip(),
                "close": _parse_float(r.get("close")),
            })
        buys.sort(key=lambda b: b["adj_prob"], reverse=True)
        sig_date = _signal_date(path, run_date)
        ref = today or date.today()
        age = (ref - sig_date).days if sig_date else None
        return {
            "as_of_date": sig_date.isoformat() if sig_date else run_date,
            "run_date": run_date,
            "data_through": data_through,
            "age_days": age,
            "total": len(rows),
            "buys": buys,
            "stale": (age is not None and age > max_age_days),
            "path": str(path),
        }
    except (OSError, csv.Error, ValueError) as e:
        _log.warning("read_latest_signals failed: %s", e)
        return None


def format_signal_block(sig: Dict[str, Any], top_n: int = 6) -> str:
    """A compact plain-text block summarising the model's current BUY names.
    Suitable for an iMessage reply or as grounding inside a market-brief prompt."""
    buys = sig.get("buys") or []
    header = f"🤖 LSTM model signals (as of {sig.get('as_of_date','?')})"
    data_through = sig.get("data_through")
    if data_through and data_through != sig.get("as_of_date"):
        # be explicit when the underlying price data lags the run date
        header += f" — data through {data_through}"
    if sig.get("stale"):
        header += f" — STALE ({sig.get('age_days')}d old)"
    if not buys:
        return (
            f"{header}\nNo BUY candidates — the model cleared nothing above its"
            " min-accepted gate across "
            f"{sig.get('total','?')} names.\n{_FRAMING}"
        )
    lines = [header, f"{len(buys)} BUY candidate(s) of {sig.get('total','?')} scored:"]
    for b in buys[:top_n]:
        pct = f"{b['prob'] * 100:.0f}%"
        std = f"±{b['std'] * 100:.0f}%"
        horizon = b["horizon"] or "?"
        lines.append(f"- {b['ticker']}: {pct} {std} @ {horizon} (adj {b['adj_prob'] * 100:.0f}%)")
    lines.append(_FRAMING)
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# refresh — shell out to the MODEL's own python (never Ymir's)
# --------------------------------------------------------------------------- #

def refresh_signals(cfg: dict, timeout: float = 900.0) -> tuple[bool, str]:
    """Run the model's run_live_signals.py in ITS OWN venv to regenerate the
    signal CSVs. Blocking — call via ctx.tasks.run_sync. Returns (ok, message).
    Never runs Ymir's interpreter (would ImportError on tensorflow) and strips
    the Anthropic key from the child env."""
    repo = _repo(cfg)
    python = str(cfg.get("python", "") or "").strip()
    if repo is None or not repo.is_dir():
        return False, "mlsignals.repo is not set to a valid directory"
    if not python:
        return False, "mlsignals.python (the model's venv interpreter) is not set"
    script = repo / "run_live_signals.py"
    if not script.exists():
        return False, f"run_live_signals.py not found under {repo}"
    env = {k: v for k, v in os.environ.items()
           if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")}
    cmd = [
        python, str(script),
        "--min-accepted", str(_float(cfg, "min_accepted", 0.2)),
        "--std-factor", str(_float(cfg, "std_factor", 0.0)),
        "--mc-samples", str(_int(cfg, "mc_samples", 25)),
    ]
    try:
        r = subprocess.run(
            cmd, cwd=str(repo), env=env,
            capture_output=True, text=True, timeout=timeout,
        )
    except (subprocess.TimeoutExpired, OSError) as e:
        return False, f"refresh failed to run: {e}"
    if r.returncode != 0:
        return False, (r.stderr or r.stdout or "unknown error").strip()[-400:]
    return True, "signals refreshed"


# --------------------------------------------------------------------------- #
# plugin
# --------------------------------------------------------------------------- #

class MLSignalsPlugin(Plugin):
    name = "mlsignals"
    intents = ("mlsignals",)
    description = (
        "Quant BUY/NO-BUY signals from an external LSTM stock model (per-ticker"
        " probability + uncertainty). Ask for 'model signals', 'lstm buys', or"
        " the 'quant signal'. Probabilistic, not advice."
    )
    timeout = 120.0

    async def handle(self, msg: Message, params: dict, ctx: Context) -> Reply:
        cfg = _cfg(ctx)
        if not cfg.get("enabled", True):
            return Reply(text="The ML-signals bridge is disabled (set mlsignals.enabled).")
        repo = _repo(cfg)
        if repo is None:
            return Reply(
                text="No model configured — set mlsignals.repo to the LSTM predictor's"
                " folder (and mlsignals.python to its venv if you want live refresh)."
            )

        # Optional live refresh (only if explicitly enabled AND a model python is set).
        wants_refresh = cfg.get("refresh", False) or "refresh" in (msg.text or "").lower()
        if wants_refresh and str(cfg.get("python", "") or "").strip():
            ok, note = await ctx.tasks.run_sync(refresh_signals, cfg)
            if not ok:
                _log.info("mlsignals refresh skipped/failed: %s", note)

        sig = await ctx.tasks.run_sync(
            read_latest_signals, repo, _int(cfg, "max_age_days", 5)
        )
        if sig is None:
            return Reply(
                text="No model signals found yet. Run the predictor's"
                " run_live_signals.py (in its own venv) so it writes"
                f" signals/live_scores_*.csv under {repo}."
            )
        await _ledger(ctx, sig)
        return Reply(text=format_signal_block(sig, _int(cfg, "top_n", 6)))

    async def startup(self, ctx: Context) -> None:
        cfg = _cfg(ctx)
        if ctx.scheduler is None or not cfg.get("enabled", True):
            return
        # Optional daily refresh, only when a model python is configured and a
        # refresh hour is set. Best-effort; failures never crash the loop.
        hour = cfg.get("refresh_hour")
        python = str(cfg.get("python", "") or "").strip()
        if hour is None or not python:
            return
        try:
            at = int(hour)
        except (TypeError, ValueError):
            return
        if not (0 <= at <= 23):
            return
        chat_id = ctx.config.imessage.chat_identifier

        async def _job() -> None:
            ok, note = await ctx.tasks.run_sync(refresh_signals, cfg)
            if not ok:
                _log.warning("scheduled mlsignals refresh failed: %s", note)
                return
            if not chat_id:
                return
            repo = _repo(cfg)
            if repo is None:
                return
            sig = await ctx.tasks.run_sync(
                read_latest_signals, repo, _int(cfg, "max_age_days", 5)
            )
            if sig and sig.get("buys"):
                await _ledger(ctx, sig)
                await ctx.notify(chat_id, Reply(text=format_signal_block(sig, _int(cfg, "top_n", 6))))

        ctx.scheduler.register("mlsignals_refresh", _job, at_hour=at)
