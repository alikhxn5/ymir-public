"""localroute — how the local routing model is doing versus Claude.

Shadow mode (see `ymir/local.py` and `Brain._route_shadow`) runs a local Ollama
model alongside every Claude routing call and appends the comparison to
`data/route_shadow.jsonl`. This plugin turns that log into the one number that
matters — the **agreement rate** — plus the confusion pairs behind it and the
local model's latency.

That report is the evidence for flipping `local.mode` to `"primary"`. **The
flip is always manual.** Nothing here promotes anything: a model that promoted
itself on a threshold it computed is exactly the unsupervised change this
codebase's security posture rejects.

The plugin reads one local file and reports. It makes no brain call and no
network request of its own; the single outbound thing it touches is
`LocalBrain.health()`, which is a loopback GET to Ollama and is itself total.
"""

from __future__ import annotations

import json
from collections import Counter

from .. import log
from ..events import Message, Reply
from ..local import SHADOW_LOG
from .base import Context, Plugin

_log = log.get("plugins.localroute")

#: Cap on lines read from the log — a long-running daemon's log is rotated at
#: 2 MB, but a report should not be an unbounded read either way.
_MAX_ROWS = 20_000

#: How many confusion pairs the card shows.
_TOP_CONFUSIONS = 5


def _pct(values: list[float], q: float) -> float:
    """Nearest-rank percentile over a sorted list. No numpy in this daemon."""
    if not values:
        return 0.0
    s = sorted(values)
    i = min(len(s) - 1, max(0, int(round(q * (len(s) - 1)))))
    return float(s[i])


def summarize(lines: list[dict]) -> dict:
    """Reduce shadow-log rows to `{n, agree_rate, confusions, p50_ms, p95_ms}`.

    Split out from the plugin so the arithmetic is testable without a plugin
    harness. `agree` is RECOMPUTED from the two intents rather than trusted
    from the row: the field is a convenience for eyeballing the raw log, not
    the source of truth, and a hand-edited or older-format row must not be able
    to move the headline number.
    """
    n = len(lines)
    if not n:
        return {"n": 0, "agree_rate": 0.0, "confusions": [], "p50_ms": 0.0, "p95_ms": 0.0}
    agreed = 0
    confusions: Counter = Counter()
    latencies: list[float] = []
    for row in lines:
        c = str(row.get("claude_intent", ""))
        loc = str(row.get("local_intent", ""))
        if c == loc:
            agreed += 1
        else:
            confusions[(c, loc)] += 1
        try:
            latencies.append(float(row.get("local_ms", 0.0)))
        except (TypeError, ValueError):
            pass
    return {
        "n": n,
        "agree_rate": agreed / n,
        "confusions": confusions.most_common(),
        "p50_ms": _pct(latencies, 0.50),
        "p95_ms": _pct(latencies, 0.95),
    }


def _read_log(path) -> list[dict]:
    """Parse the JSONL log, skipping unparseable lines rather than failing.

    A truncated last line (the daemon was killed mid-append) must not cost the
    owner the other 10,000 rows.
    """
    rows: list[dict] = []
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict):
                    rows.append(row)
                if len(rows) >= _MAX_ROWS:
                    break
    except OSError:
        return []
    return rows


class LocalRoutePlugin(Plugin):
    name = "localroute"
    intents = ("routing_report",)
    description = (
        "How the local routing model is doing versus Claude: agreement rate,"
        " which intents it confuses, and how fast it answers, read from the"
        " shadow log. Use for 'routing report', 'how is local routing doing',"
        " 'shadow mode stats', 'is the local model good enough yet'."
    )
    timeout = 60.0

    async def handle(self, msg: Message, params: dict, ctx: Context) -> Reply:
        cfg = getattr(ctx.config, "local", None)
        mode = getattr(cfg, "mode", "?")
        model = getattr(cfg, "model", "?")
        enabled = bool(getattr(cfg, "enabled", False))

        rows = _read_log(SHADOW_LOG)
        s = summarize(rows)

        health = {"ok": False, "detail": "no local brain configured"}
        local = getattr(ctx.brain, "local", None)
        if local is not None:
            try:
                health = await local.health()
            except Exception as e:  # noqa: BLE001 — a report must never fail loudly
                _log.debug("health check failed: %r", e)
                health = {"ok": False, "detail": f"health check failed: {e}"}

        out = [
            "Local routing tier",
            f"  enabled: {enabled}   mode: {mode}",
            f"  model:   {model}",
            f"  ollama:  {'reachable' if health.get('ok') else 'NOT reachable'}"
            f" — {health.get('detail', '')}",
            "",
        ]

        if not s["n"]:
            out.append("No shadow-log samples yet.")
            if not enabled:
                out.append(
                    'Nothing is being measured: set "local": {"enabled": true,'
                    ' "mode": "shadow"} in config.json and restart. Shadow mode'
                    " keeps Claude authoritative — it only records what the"
                    " local model WOULD have picked."
                )
            elif mode != "shadow":
                out.append(
                    f'Mode is "{mode}", so no comparison is being written.'
                    ' Set mode to "shadow" to collect evidence.'
                )
            else:
                out.append(
                    "Shadow mode is on but no messages have been routed yet —"
                    " send Ymir a few messages and ask again."
                )
            return Reply(text="\n".join(out))

        out.append(f"Samples:   {s['n']}")
        out.append(f"Agreement: {s['agree_rate'] * 100:.1f}%")
        out.append(f"Latency:   p50 {s['p50_ms']:.0f} ms   p95 {s['p95_ms']:.0f} ms")
        if s["confusions"]:
            out.append("")
            npairs = len(s["confusions"])
            out.append(f"Top disagreements (Claude → local), {npairs}"
                       f" pair{'' if npairs == 1 else 's'}:")
            for (claude_i, local_i), count in s["confusions"][:_TOP_CONFUSIONS]:
                out.append(f"  {count:>4}x  {claude_i or '?'} → {local_i or '?'}")
        out.append("")
        out.append(
            "Promotion to \"primary\" is a manual config change, on purpose."
            " Read the disagreements above before making it."
        )
        return Reply(text="\n".join(out))
