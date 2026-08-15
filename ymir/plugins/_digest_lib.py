"""_digest_lib — queue-and-flush helper shared by the proactive watch plugins.

The markets and worldbrief watch jobs used to text every fresh alert the
moment they found it — a 2-4h cadence firehose, around the clock. This lib
gives them a severity gate instead: "critical" items still break out
immediately; everything else queues and is flushed as ONE digest text at
fixed local hours.

The queue lives under state["pending"] in the plugin's existing atomic state
file ([{"ts": epoch, "line": str}, ...]) — no new persistence machinery, and
the scheduler runs jobs sequentially so watch and flush never race on it.
"""

from __future__ import annotations

import time
from typing import Any, Dict, List

# Queue bounds: a digest is a catch-up, not an archive. Oldest entries fall
# off past the cap, and anything older than the TTL is stale news, dropped.
PENDING_CAP = 30
PENDING_TTL_H = 36.0

SEV_CRITICAL = "critical"
SEV_NOTABLE = "notable"

DEFAULT_DIGEST_HOURS = [8, 12, 16, 20]


def parse_sev(item: dict) -> str:
    """The item's severity; anything but an explicit "critical" is notable,
    so a missing/garbled field fails toward the quiet path."""
    sev = str(item.get("sev") or "").strip().lower()
    return SEV_CRITICAL if sev == SEV_CRITICAL else SEV_NOTABLE


def digest_enabled(cfg: dict) -> bool:
    return bool(cfg.get("digest", True))


def digest_hours(cfg: dict) -> List[int]:
    raw = cfg.get("digest_hours", DEFAULT_DIGEST_HOURS)
    hours: List[int] = []
    if isinstance(raw, list):
        for h in raw:
            try:
                hh = int(h)
            except (TypeError, ValueError):
                continue
            if 0 <= hh <= 23 and hh not in hours:
                hours.append(hh)
    return hours or list(DEFAULT_DIGEST_HOURS)


def queue_lines(
    state: Dict[str, Any], lines: List[str], now: float | None = None
) -> None:
    """Append lines to state["pending"], oldest entries dropped past the cap."""
    now = time.time() if now is None else now
    pending = state.get("pending")
    if not isinstance(pending, list):
        pending = []
    for line in lines:
        line = str(line).strip()
        if line:
            pending.append({"ts": now, "line": line})
    if len(pending) > PENDING_CAP:
        pending = pending[-PENDING_CAP:]
    state["pending"] = pending


def take_pending(
    state: Dict[str, Any], now: float | None = None, ttl_h: float = PENDING_TTL_H
) -> List[str]:
    """Drain the queue: clear state["pending"] and return the lines worth
    sending (stale and duplicate lines silently dropped)."""
    now = time.time() if now is None else now
    pending = state.get("pending")
    state["pending"] = []
    if not isinstance(pending, list):
        return []
    out: List[str] = []
    seen: set[str] = set()
    for entry in pending:
        if not isinstance(entry, dict):
            continue
        try:
            ts = float(entry.get("ts", 0.0))
        except (TypeError, ValueError):
            continue
        line = str(entry.get("line") or "").strip()
        if not line or now - ts > ttl_h * 3600 or line in seen:
            continue
        seen.add(line)
        out.append(line)
    return out


def format_digest(header: str, lines: List[str]) -> str:
    n = len(lines)
    title = f"{header}: {n} update" + ("s" if n != 1 else "")
    return "\n".join([title] + [f"• {line}" for line in lines])
