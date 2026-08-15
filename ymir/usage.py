"""Daily token accounting with a hard cap — ported from Jarvis, simplified."""

from __future__ import annotations

import time
from pathlib import Path

from . import log
from .config import DATA
from .integrity import load_json_state
from .util import write_json_atomic

_log = log.get("usage")

# $/MTok (input, output) — estimates for the cost line only.
_PRICES = {
    "claude-haiku-4-5": (1.0, 5.0),
    "claude-opus-4-8": (15.0, 75.0),
}


class CapExceeded(Exception):
    pass


def _nonneg_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


class Usage:
    def __init__(self, daily_cap: int, path: Path | None = None):
        self.daily_cap = daily_cap
        self.path = path or DATA / "usage.json"
        self._data = self._load()

    def _load(self) -> dict:
        """Load usage counters with LOUD corruption handling.

        The daily-cap counter lives here: a silently-reset file is a cap
        bypass. Corruption is quarantined (usage.json.corrupt-<n>), logged at
        ERROR, and recorded as an integrity event; invalid per-day entries in
        an otherwise-valid file are dropped individually (also loudly)."""
        raw, status = load_json_state(self.path, expect=dict, label="usage")
        if status in ("corrupt", "unreadable"):
            _log.error(
                "usage state lost (%s) — the daily token counters restart at 0 "
                "for cap purposes; the original file was preserved for review",
                status,
            )
            return {}
        if status != "ok":
            return {}
        clean: dict = {}
        dropped: list[str] = []
        for day, rec in raw.items():
            if (
                isinstance(rec, dict)
                and _nonneg_int(rec.get("input"))
                and _nonneg_int(rec.get("output"))
                and isinstance(rec.get("by_model", {}), dict)
            ):
                clean[day] = rec
            else:
                dropped.append(str(day))
        if dropped:
            _log.error(
                "usage state: dropped %d invalid day entr%s (%s) — counters "
                "for those days reset; possible tampering or torn write",
                len(dropped), "y" if len(dropped) == 1 else "ies",
                ", ".join(dropped[:5]),
            )
        return clean

    @staticmethod
    def _today() -> str:
        return time.strftime("%Y-%m-%d")

    def record(self, model: str, input_tokens: int, output_tokens: int) -> None:
        day = self._data.setdefault(self._today(), {"input": 0, "output": 0, "by_model": {}})
        day["input"] += input_tokens
        day["output"] += output_tokens
        m = day["by_model"].setdefault(model, {"input": 0, "output": 0})
        m["input"] += input_tokens
        m["output"] += output_tokens
        # keep only ~30 days
        for key in sorted(self._data)[:-30]:
            del self._data[key]
        write_json_atomic(self.path, self._data, indent=1)

    def check_cap(self) -> None:
        # A cap of 0 (or negative) means UNLIMITED — never block on it.
        if self.daily_cap <= 0:
            return
        t = self.today()
        if t["total"] >= self.daily_cap:
            raise CapExceeded(
                f"Daily token cap reached ({t['total']:,}/{self.daily_cap:,})."
            )

    def today(self) -> dict:
        day = self._data.get(self._today(), {"input": 0, "output": 0, "by_model": {}})
        cost = 0.0
        for model, m in day.get("by_model", {}).items():
            pi, po = _PRICES.get(model, (5.0, 25.0))
            cost += m["input"] / 1e6 * pi + m["output"] / 1e6 * po
        return {
            "input": day["input"],
            "output": day["output"],
            "total": day["input"] + day["output"],
            "cap": self.daily_cap,
            "est_cost_usd": round(cost, 4),
            "by_model": day.get("by_model", {}),
        }
