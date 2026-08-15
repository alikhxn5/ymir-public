"""dealership — inventory and sales for the family's used-car lot.

WHAT IT ANSWERS
---------------
Everything here is arithmetic over a spreadsheet, so it makes ZERO brain calls
and spends no Max quota: inventory count and value, what has been sitting
longest (days on lot is the number a used-car dealer actually runs on),
average days to sell, gross per unit and total gross for a period, what sold
this week or month, the spread between asking price and cost, and a plain
description of what the workbook itself looks like. When a question needs a
column the sheet does not carry, it says WHICH column is missing instead of
estimating — a guessed gross is worse than no gross.

The workbook's shape is not known ahead of time; `ymir/dealerdata.py` infers
it (header row, fuzzy column names, merged cells, totals rows, text dates,
dollar-sign prices) and reports what it could not place.

THE BUSINESS GUEST — the security-critical half of this file
------------------------------------------------------------
The owner's parents run the dealership and reach Ymir through the ordinary
guest chatbox. They must get MORE than a guest (real business data) and still
NOTHING of his personal life. So the grant is a per-guest BOOLEAN in the
roster, orthogonal to the existing `tier`:

    {"id": "mom", "name": "...", "token": "...", "enabled": true,
     "business": true}

and it buys exactly one thing: a `BusinessDesk`, whose entire surface is
`ask(text) -> str` answered from the workbook. It is not a third tier: the
chat call a business guest makes still binds the same `guest` (or
`trusted_guest`) principal it always did, and this flag adds nothing to it.

Why that is structural rather than a prompt rule:

  * The desk OBJECT is the capability. A guest without `business: true` is
    never handed one (`desk_for` returns None), and there is no other path
    from the guest transport into this module — the transport is constructed
    with (cfg, brain, tasks) and cannot import plugins.
  * The desk holds `tasks` and a frozen `Options` record and NOTHING else
    (`__slots__` says so). No brain, no memory, no notify, no approvals, no
    kernel, no Context, no dispatcher. Owner memory, facts, rollups and every
    owner-only plugin are not "denied" here, they are unreachable: there is no
    reference to reach them through.
  * The manifest entry for this module is `(REPLY_CHANNEL,)` — no reads, no
    search, no network, no mailbox — so even a future brain call from this
    file gets the bare Read/Glob/Grep/LS/WebSearch/WebFetch/mcp__* denies and
    an empty `--add-dir`.
  * Deny by default, twice: `dealership.enabled` must be true in config AND
    the individual roster entry must carry `business: true` (identity check,
    not truthiness — "true", 1 and "yes" are all refused).

The other direction matters just as much: cost, margin and profit are the
family's, not the friend group's. A guest without the flag cannot reach a
desk, so the dealership numbers do not exist for them at all.

WIRING (one line each, deliberately kept outside this file)
-----------------------------------------------------------
`main.py`, beside the existing brief hooks:

    from .plugins.dealership import guest_desks
    desks = guest_desks(ctx, gblock)          # {} when the feature is off

and in `transports/guestweb.py`, where the resolved-guest dict is built,
`"business": match.get("business") is True`, then inside /gapi/send, AFTER the
"tell Alikhan ..." relay check and the brief commands:

    desk = desk_for(self._desks, guest)       # None -> ordinary chat
    if desk is not None and desk.handles(text):
        reply = await desk.ask(text)          # no Max quota, no brain call

The per-request re-check is what makes revocation live: flip the flag in
config.json and the next message falls back to ordinary guest chat, no
restart. Both call sites share ONE predicate (`business_flag`). `handles()` is
what keeps ordinary conversation working for a business guest: a message that
is not about the lot is not claimed.

config.json extras block ("dealership") — missing block means disabled:

    "dealership": {
        "enabled": false,
        "business_name": "Global Selections",
        "workbook": "~/Documents/Dealership/inventory.xlsx",
        "sheet": "",
        "aging_days": 60,
        "top_n": 5
    }
"""

from __future__ import annotations

import calendar
import re
from dataclasses import dataclass
from datetime import date, timedelta

from .. import log
from ..dealerdata import (
    FIELD_LABELS,
    Inventory,
    Vehicle,
    load,
)
from ..events import Message, Reply
from .base import Context, Plugin

_log = log.get("plugins.dealership")

#: The roster key that grants this capability. A constant, never config-driven:
#: a configurable flag NAME is a second place for a typo to become a grant.
GUEST_FLAG = "business"

#: Guest ids become file names elsewhere in the system, so they are validated
#: here exactly as `transports/guestweb.py` validates them. Duplicated rather
#: than imported on purpose: a plugin importing the guest transport would
#: couple the two in the direction the isolation forbids.
_ID_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}\Z")

#: "stock 1042", "stk #A7", "vin 1HGCM82633A004352"
_LOOKUP_KEY = re.compile(
    r"\b(?:stock|stk|unit|vin)\s*(?:number|no|#)?\s*[:#]?\s*"
    r"([a-z0-9][a-z0-9-]{1,20})\b")
#: "look up the 2019 camry", "find A1042"
_LOOKUP_FREE = re.compile(
    r"\b(?:look\s*up|lookup|find|search for|search)\s+(?:the\s+)?(.{2,40})$")
#: Stripped off the front of a free-form lookup: "look up stock C5" asks about
#: C5, not about a car called "stock".
_LOOKUP_NOISE = re.compile(r"\A(?:stock|stk|unit|vin)\s*(?:number|no|#)?\s*[:#]?\s*")

DEFAULT_AGING_DAYS = 60
DEFAULT_TOP_N = 5
DEFAULT_LOOKBACK_DAYS = 30
#: Longest question this answers. The transport caps guest text far above this;
#: past it there is no question in there, only noise.
MAX_QUESTION = 600


# --------------------------------------------------------------------------- #
# config
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Options:
    """The dealership block, validated fail-closed. Frozen and plain data, so
    it is safe to hand to a guest-facing object."""

    enabled: bool = False
    workbook: str = ""
    sheet: str = ""
    business_name: str = "the dealership"
    aging_days: int = DEFAULT_AGING_DAYS
    top_n: int = DEFAULT_TOP_N

    @classmethod
    def from_extras(cls, extras) -> "Options":
        block = extras.get("dealership") if isinstance(extras, dict) else None
        if not isinstance(block, dict):
            return cls()

        def _int(key: str, default: int, lo: int, hi: int) -> int:
            try:
                v = int(block.get(key, default))
            except (TypeError, ValueError):
                return default
            return v if lo <= v <= hi else default

        return cls(
            enabled=block.get("enabled") is True,
            workbook=str(block.get("workbook") or "").strip(),
            sheet=str(block.get("sheet") or "").strip(),
            business_name=str(block.get("business_name")
                              or "the dealership").strip()[:80]
            or "the dealership",
            aging_days=_int("aging_days", DEFAULT_AGING_DAYS, 1, 3650),
            top_n=_int("top_n", DEFAULT_TOP_N, 1, 50),
        )

    @property
    def ready(self) -> bool:
        return bool(self.enabled and self.workbook)


# --------------------------------------------------------------------------- #
# metrics — pure functions over parsed rows
# --------------------------------------------------------------------------- #


def on_lot(vehicles) -> list:
    return [v for v in vehicles if not v.is_sold]


def sold_units(vehicles) -> list:
    return [v for v in vehicles if v.is_sold]


def sold_between(vehicles, start: date, end: date) -> list:
    return [v for v in sold_units(vehicles)
            if v.sold is not None and start <= v.sold <= end]


def total(values) -> float:
    return float(sum(v for v in values if v is not None))


def inventory_value(vehicles) -> dict:
    """Count and money for the cars still on the ground."""
    lot = on_lot(vehicles)
    priced = [v.price for v in lot if v.price is not None]
    costed = [v.cost for v in lot if v.cost is not None]
    return {
        "count": len(lot),
        "asking": total(priced),
        "priced": len(priced),
        "cost": total(costed),
        "costed": len(costed),
        "pending": len([v for v in lot if v.pending]),
    }


def aging(vehicles, today: date, threshold: int) -> dict:
    """Days on lot for everything still here, oldest first."""
    lot = on_lot(vehicles)
    dated = [(v, v.days_on_lot(today)) for v in lot]
    dated = [(v, d) for v, d in dated if d is not None]
    dated.sort(key=lambda t: t[1], reverse=True)
    return {
        "ranked": dated,
        "undated": len(lot) - len(dated),
        "over": [(v, d) for v, d in dated if d >= threshold],
        "average": (sum(d for _v, d in dated) / len(dated)) if dated else None,
    }


def days_to_sell(vehicles) -> dict:
    """How long the cars that DID sell took to sell."""
    spans = [v.days_on_lot() for v in sold_units(vehicles)
             if v.acquired is not None and v.sold is not None]
    spans = [s for s in spans if s is not None]
    spans.sort()
    if not spans:
        return {"count": 0, "average": None, "median": None,
                "fastest": None, "slowest": None}
    mid = len(spans) // 2
    median = spans[mid] if len(spans) % 2 else (spans[mid - 1] + spans[mid]) / 2
    return {"count": len(spans), "average": sum(spans) / len(spans),
            "median": median, "fastest": spans[0], "slowest": spans[-1]}


def gross_summary(units) -> dict:
    """Gross over a set of SOLD units. Only units carrying both a sale price
    and a cost contribute — the rest are counted and named, never estimated."""
    grosses = [v.gross for v in units if v.gross is not None]
    return {
        "units": len(units),
        "priced": len(grosses),
        "unpriced": len(units) - len(grosses),
        "total": total(grosses),
        "average": (sum(grosses) / len(grosses)) if grosses else None,
        "best": max(grosses) if grosses else None,
        "worst": min(grosses) if grosses else None,
        "revenue": total([v.sale_price for v in units
                          if v.sale_price is not None]),
    }


def spread_summary(vehicles) -> dict:
    """Asking price against cost for the cars still on the lot."""
    lot = on_lot(vehicles)
    spreads = [v.spread for v in lot if v.spread is not None]
    return {
        "count": len(spreads),
        "unpriced": len(lot) - len(spreads),
        "total": total(spreads),
        "average": (sum(spreads) / len(spreads)) if spreads else None,
        "thin": sorted(
            [(v, v.spread) for v in lot if v.spread is not None],
            key=lambda t: t[1])[:5],
    }


def find_vehicles(vehicles, needle: str) -> list:
    """Stock number, VIN (full or last 6), or free text over year/make/model."""
    q = " ".join(str(needle or "").lower().split())
    if not q:
        return []
    hits = []
    for v in vehicles:
        stock = v.stock.lower()
        vin = v.vin.lower()
        if q and (q == stock or (vin and (q == vin or (len(q) >= 6
                                                       and vin.endswith(q))))):
            hits.append(v)
            continue
        hay = " ".join(str(x) for x in
                       (v.year or "", v.make, v.model, v.stock)).lower()
        if all(word in hay for word in q.split()):
            hits.append(v)
    return hits


# --------------------------------------------------------------------------- #
# periods
# --------------------------------------------------------------------------- #


def _month_span(anchor: date) -> tuple[date, date]:
    last = calendar.monthrange(anchor.year, anchor.month)[1]
    return anchor.replace(day=1), anchor.replace(day=last)


def parse_period(text: str, today: date) -> tuple[date, date, str] | None:
    """Deterministic period parse. None when the question named no window."""
    t = " ".join(str(text or "").lower().split())
    if not t:
        return None
    if "today" in t:
        return today, today, "today"
    if "yesterday" in t:
        y = today - timedelta(days=1)
        return y, y, "yesterday"
    hit = re.search(r"(?:last|past|previous)\s+(\d{1,4})\s*(day|week|month|year)s?", t)
    if hit:
        n = max(1, min(3650, int(hit.group(1))))
        unit = hit.group(2)
        days = {"day": 1, "week": 7, "month": 30, "year": 365}[unit] * n
        start = today - timedelta(days=days - 1)
        return start, today, f"the last {n} {unit}{'s' if n != 1 else ''}"
    if "this week" in t or "week to date" in t:
        start = today - timedelta(days=today.weekday())
        return start, today, "this week"
    if "last week" in t:
        start = today - timedelta(days=today.weekday() + 7)
        return start, start + timedelta(days=6), "last week"
    if "this month" in t or "month to date" in t or "mtd" in t:
        start, _end = _month_span(today)
        return start, today, "this month"
    if "last month" in t:
        first = today.replace(day=1) - timedelta(days=1)
        start, end = _month_span(first)
        return start, end, "last month"
    if "this year" in t or "ytd" in t or "year to date" in t:
        return today.replace(month=1, day=1), today, "this year"
    if "last year" in t:
        year = today.year - 1
        return date(year, 1, 1), date(year, 12, 31), "last year"
    return None


# --------------------------------------------------------------------------- #
# formatting
# --------------------------------------------------------------------------- #


def usd(value) -> str:
    if value is None:
        return "n/a"
    try:
        v = float(value)
    except (TypeError, ValueError):
        return "n/a"
    sign = "-" if v < 0 else ""
    v = abs(v)
    return f"{sign}${v:,.0f}" if v >= 100 else f"{sign}${v:,.2f}"


def _days(value) -> str:
    if value is None:
        return "n/a"
    return f"{value:.0f} day{'' if round(value) == 1 else 's'}"


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def _cannot(report, *fields: str) -> str:
    """Refuse a metric by NAMING the column that is missing.

    This is the line that keeps the whole feature honest. A dealer who is told
    "about $3,000 a unit" from a sheet with no cost column has been handed a
    number that came from nowhere.
    """
    missing = [FIELD_LABELS.get(f, f) for f in report.missing_of(*fields)]
    found = [FIELD_LABELS[f] for f in FIELD_LABELS if f in report.mapped]
    lines = ["I can't work that out from this sheet: there is no "
             + " or ".join(missing) + " column in it."]
    if found:
        lines.append("Columns I did find: " + ", ".join(found) + ".")
    if report.unmapped_columns:
        lines.append("Columns I could not place: "
                     + ", ".join(f'"{c}"' for c in report.unmapped_columns)
                     + ". Rename one of those and I can use it.")
    return "\n".join(lines)


def _unit_line(v: Vehicle, days: int | None = None) -> str:
    bits = [v.label()]
    if days is not None:
        bits.append(f"{days} days")
    if v.mileage is not None:
        bits.append(f"{v.mileage:,} mi")
    if v.price is not None:
        bits.append(f"asking {usd(v.price)}")
    if v.cost is not None:
        bits.append(f"cost {usd(v.cost)}")
    return "  " + ", ".join(bits)


# --------------------------------------------------------------------------- #
# the answers
# --------------------------------------------------------------------------- #


#: Messages that ARE the request for the command list, whole.
_HELP_QUESTIONS = frozenset({
    "help", "help me", "commands", "what can you do", "what can i ask",
    "what can i ask you", "what do you know how to do", "options",
})

HELP = (
    "Ask me about the lot, in plain words:\n"
    "  how many cars are on the lot / what's the inventory worth\n"
    "  what's been sitting longest / what's aging past 60 days\n"
    "  average days to sell\n"
    "  what sold this week / this month / the last 30 days\n"
    "  gross this month / gross per unit\n"
    "  price versus cost on the lot\n"
    "  look up stock 1042, or a VIN, or \"2019 Camry\"\n"
    "  what does the sheet look like (which columns I understood)"
)


def _overview(inv: Inventory, opts: Options, today: date) -> str:
    report = inv.report
    val = inventory_value(inv.vehicles)
    lines = [f"{opts.business_name}: {_plural(val['count'], 'car')} on the lot."]
    if val["priced"]:
        lines.append(f"Asking total {usd(val['asking'])}"
                     f" across {val['priced']} priced units.")
    if val["costed"]:
        lines.append(f"Money in them: {usd(val['cost'])}"
                     f" across {val['costed']} units.")
    age = aging(inv.vehicles, today, opts.aging_days)
    if age["ranked"]:
        v, d = age["ranked"][0]
        lines.append(f"Longest on the lot: {v.label()}, {_plural(d, 'day')}.")
        if age["over"]:
            lines.append(f"{len(age['over'])} past {opts.aging_days} days.")
    start = today - timedelta(days=DEFAULT_LOOKBACK_DAYS - 1)
    recent = sold_between(inv.vehicles, start, today)
    if recent:
        g = gross_summary(recent)
        line = f"Sold in the last {DEFAULT_LOOKBACK_DAYS} days: {len(recent)}."
        if g["priced"]:
            line += f" Gross {usd(g['total'])} ({usd(g['average'])} a unit)."
        lines.append(line)
    if report.missing:
        lines.append("Not in the sheet: " + ", ".join(
            FIELD_LABELS.get(f, f) for f in report.missing) + ".")
    return "\n".join(lines)


def answer(text: str, inv: Inventory, opts: Options | None = None,
           today: date | None = None) -> str:
    """One question -> one plain-text answer. Deterministic, no brain calls.

    Total by contract: any failure inside a metric becomes a plain sentence,
    never an exception into a transport.
    """
    opts = opts or Options()
    today = today or date.today()
    q = " ".join(str(text or "").split())[:MAX_QUESTION].lower()
    report = inv.report
    try:
        if report.error:
            return ("I couldn't read the workbook: " + report.error
                    + "\nCheck the path in the dealership config block.")
        # Matched WHOLE, not as a substring: "help me find the oldest unit" is
        # a question about the lot, not a request for the command list.
        if q.strip(" ?.!") in _HELP_QUESTIONS:
            return HELP
        if any(w in q for w in ("column", "sheet look", "what does the sheet",
                                "mapping", "parse", "workbook", "diagnos",
                                "schema", "fields")):
            return report.summary()
        if not inv.vehicles:
            return ("The sheet parsed but I found no vehicle rows in it.\n"
                    + report.summary())

        # --- aging -------------------------------------------------------- #
        if any(w in q for w in ("longest", "aging", "aged", "oldest", "sitting",
                                "sat ", "stale", "days on lot", "days on the lot",
                                "been here", "slowest mover")):
            if not report.has("acquired"):
                return _cannot(report, "acquired")
            age = aging(inv.vehicles, today, opts.aging_days)
            if not age["ranked"]:
                return "No car on the lot has a usable acquisition date."
            lines = [f"Longest on the lot ({opts.business_name}):"]
            for v, d in age["ranked"][:opts.top_n]:
                lines.append(_unit_line(v, d))
            lines.append(f"Average age on the lot: "
                         f"{_days(age['average'])}.")
            if age["over"]:
                money = total([v.cost for v, _d in age["over"]
                               if v.cost is not None])
                line = (f"{len(age['over'])} past {opts.aging_days} days")
                if money:
                    line += f", {usd(money)} tied up in them"
                lines.append(line + ".")
            if age["undated"]:
                lines.append(f"{age['undated']} on the lot have no acquisition"
                             " date, so they are not in this ranking.")
            return "\n".join(lines)

        # --- days to sell -------------------------------------------------- #
        if any(w in q for w in ("days to sell", "average days", "avg days",
                                "how long to sell", "how long does it take",
                                "turn time", "turnaround", "time to sell")):
            if not report.has("acquired"):
                return _cannot(report, "acquired")
            d2s = days_to_sell(inv.vehicles)
            if not d2s["count"]:
                return ("No sold car on the sheet has both an acquisition date"
                        " and a sale date, so I can't measure how long they"
                        " took to sell.")
            return (f"Average days to sell: {_days(d2s['average'])}"
                    f" over {_plural(d2s['count'], 'sale')}.\n"
                    f"Median {_days(d2s['median'])}, fastest"
                    f" {_days(d2s['fastest'])}, slowest"
                    f" {_days(d2s['slowest'])}.")

        # --- gross --------------------------------------------------------- #
        if any(w in q for w in ("gross", "profit", "margin", "made on",
                                "net on", "earned")):
            missing = report.missing_of("cost", "sale_price")
            if missing:
                return _cannot(report, "cost", "sale_price")
            span = parse_period(q, today)
            if span is None:
                start, end, label = today.replace(day=1), today, "this month"
            else:
                start, end, label = span
            units = sold_between(inv.vehicles, start, end)
            if not units:
                return f"Nothing shows as sold {label}."
            g = gross_summary(units)
            lines = [f"Gross {label}: {usd(g['total'])} over"
                     f" {_plural(g['priced'], 'unit')}."]
            if g["average"] is not None:
                lines.append(f"Per unit: {usd(g['average'])} average,"
                             f" best {usd(g['best'])}, worst {usd(g['worst'])}.")
            if g["revenue"]:
                lines.append(f"Sales total {usd(g['revenue'])}.")
            if g["unpriced"]:
                lines.append(f"{g['unpriced']} sold unit(s) are missing a cost"
                             " or a sale price and are left out of the gross.")
            return "\n".join(lines)

        # --- spread -------------------------------------------------------- #
        if any(w in q for w in ("spread", "markup", "mark up", "price versus",
                                "price vs", "asking versus", "asking vs",
                                "cost versus", "cost vs")):
            missing = report.missing_of("cost", "price")
            if missing:
                return _cannot(report, "cost", "price")
            s = spread_summary(inv.vehicles)
            if not s["count"]:
                return ("No car on the lot carries both a cost and an asking"
                        " price, so there is no spread to compute.")
            lines = [f"Asking over cost on the lot: {usd(s['total'])} across"
                     f" {_plural(s['count'], 'car')},"
                     f" {usd(s['average'])} average."]
            if s["thin"]:
                lines.append("Thinnest:")
                for v, sp in s["thin"][:opts.top_n]:
                    lines.append(f"  {v.label()}: {usd(sp)}")
            if s["unpriced"]:
                lines.append(f"{s['unpriced']} on the lot are missing a cost or"
                             " an asking price.")
            return "\n".join(lines)

        # --- what sold ----------------------------------------------------- #
        if any(w in q for w in ("sold", "sales", "sell", "moved", "delivered",
                                "deliveries")):
            if not report.has("sold"):
                return _cannot(report, "sold")
            span = parse_period(q, today)
            if span is None:
                start = today - timedelta(days=DEFAULT_LOOKBACK_DAYS - 1)
                end, label = today, f"the last {DEFAULT_LOOKBACK_DAYS} days"
            else:
                start, end, label = span
            units = sold_between(inv.vehicles, start, end)
            if not units:
                return f"Nothing shows as sold {label}."
            lines = [f"Sold {label}: {_plural(len(units), 'car')}."]
            shown = min(len(units), opts.top_n * 2)
            for v in units[:shown]:
                bits = [v.label()]
                if v.sale_price is not None:
                    bits.append(f"sold {usd(v.sale_price)}")
                if v.gross is not None:
                    bits.append(f"gross {usd(v.gross)}")
                days = v.days_on_lot(today)
                if days is not None:
                    bits.append(f"{days} days on lot")
                lines.append("  " + ", ".join(bits))
            if len(units) > shown:
                lines.append(f"  ...and {len(units) - shown} more.")
            g = gross_summary(units)
            if g["priced"]:
                lines.append(f"Total gross {usd(g['total'])},"
                             f" {usd(g['average'])} a unit.")
            return "\n".join(lines)

        # --- value --------------------------------------------------------- #
        if any(w in q for w in ("worth", "value", "tied up", "capital",
                                "money in", "total cost", "investment")):
            val = inventory_value(inv.vehicles)
            if not report.has("price") and not report.has("cost"):
                return _cannot(report, "price", "cost")
            lines = [f"{_plural(val['count'], 'car')} on the lot."]
            if report.has("price"):
                lines.append(f"Asking total {usd(val['asking'])}"
                             f" ({val['priced']} priced).")
            if report.has("cost"):
                lines.append(f"Cost total {usd(val['cost'])}"
                             f" ({val['costed']} costed).")
            if report.has("price") and report.has("cost") and val["costed"]:
                lines.append(f"Spread if everything sold at asking:"
                             f" {usd(val['asking'] - val['cost'])}.")
            return "\n".join(lines)

        # --- count --------------------------------------------------------- #
        if any(w in q for w in ("how many", "count", "inventory", "on the lot",
                                "in stock", "units", "cars do we", "vehicles")):
            val = inventory_value(inv.vehicles)
            lines = [f"{_plural(val['count'], 'car')} on the lot"
                     f" ({len(inv.vehicles)} rows on the sheet,"
                     f" {len(sold_units(inv.vehicles))} sold)."]
            if val["pending"]:
                lines.append(f"{val['pending']} of those are pending or in"
                             " recon.")
            if val["priced"]:
                lines.append(f"Asking total {usd(val['asking'])}.")
            return "\n".join(lines)

        # --- one car ------------------------------------------------------- #
        # Last, deliberately: "what stock has been sitting longest" must reach
        # the aging metric, not a lookup for a car called "has". A candidate
        # only counts as an identifier if it carries a digit or is long enough
        # to be a VIN tail.
        found: list = []
        hit = _LOOKUP_KEY.search(q) or _LOOKUP_FREE.search(q)
        if hit:
            needle = _LOOKUP_NOISE.sub("", hit.group(1).strip()).strip()
            if re.search(r"\d", needle) or len(needle) >= 6:
                found = find_vehicles(inv.vehicles, needle)
                if not found:
                    return f"Nothing on the sheet matches \"{needle}\"."
        if found:
            return "\n".join(_describe(v, today) for v in found[:5])

        return _overview(inv, opts, today)
    except Exception as e:  # noqa: BLE001 — a metric must never raise outward
        _log.error("dealership: answer failed (%s)", type(e).__name__)
        return ("Something in that calculation didn't add up on my side."
                " Ask me for \"columns\" and I'll show you what I can read"
                " from the sheet.")


def _describe(v: Vehicle, today: date) -> str:
    bits = [v.label()]
    if v.vin:
        bits.append(f"VIN {v.vin}")
    if v.mileage is not None:
        bits.append(f"{v.mileage:,} mi")
    if v.cost is not None:
        bits.append(f"cost {usd(v.cost)}")
    if v.price is not None:
        bits.append(f"asking {usd(v.price)}")
    if v.is_sold:
        if v.sale_price is not None:
            bits.append(f"sold {usd(v.sale_price)}")
        if v.sold:
            bits.append(f"on {v.sold.isoformat()}")
        if v.gross is not None:
            bits.append(f"gross {usd(v.gross)}")
    days = v.days_on_lot(today)
    if days is not None:
        bits.append(f"{days} days{'' if v.is_sold else ' on the lot'}")
    if v.status:
        bits.append(v.status)
    return ", ".join(bits)


# --------------------------------------------------------------------------- #
# the capability gate
# --------------------------------------------------------------------------- #


#: Phrases that can only be about the lot. In this chatbox "gross", "on the
#: lot" and "days on lot" have exactly one meaning.
_DEALER_PHRASES = (
    "dealership", "inventory", "on the lot", "on lot", "days on lot",
    "floor plan", "floorplan", "stock number", "gross", "aging", "days to sell",
    "spread", "markup", "sold", "trade in", "trade-in", "odometer",
    # the sheet itself: "what columns did you understand"
    "column", "the sheet", "spreadsheet", "workbook",
)
#: Words that name a thing on the lot...
_DEALER_NOUNS = frozenset({
    "car", "cars", "vehicle", "vehicles", "truck", "trucks", "suv", "suvs",
    "unit", "units", "stock", "vin", "lot", "mileage", "miles",
})
#: ...paired with something you would ask ABOUT one.
_DEALER_METRICS = (
    "how many", "count", "value", "worth", "sell", "sale", "sales", "profit",
    "margin", "cost", "price", "longest", "oldest", "sitting", "average",
    "in stock", "on hand", "list", "look up", "lookup", "find", "columns",
)


def looks_like_dealership(text: str) -> bool:
    """Is this message a question about the lot?

    Deterministic, no model involved — the same shape as `_brief_command` and
    `_relay_command` in the guest transport, and used the same way: a message
    this claims goes to the desk, everything else falls through to ordinary
    guest chat, so a business guest does not lose normal conversation.

    It must be consulted AFTER the relay check ("tell Alikhan ...") so a
    message meant for the owner is never answered with inventory instead.
    Neither answer is a security boundary — the boundary is whether a desk
    exists at all — so this errs toward claiming a question.
    """
    q = " ".join(str(text or "").lower().split())
    if not q:
        return False
    if any(p in q for p in _DEALER_PHRASES):
        return True
    words = set(re.findall(r"[a-z]+", q))
    return bool(words & _DEALER_NOUNS) and any(m in q for m in _DEALER_METRICS)


def business_flag(entry) -> bool:
    """THE predicate. Identity against True, so "true", 1 and "yes" are all
    refused — a config typo must fail closed, not grant the lot's numbers.

    Used by BOTH call sites (`guest_desks` at boot, `desk_for` per request) so
    there is exactly one definition of who holds this capability.
    """
    return isinstance(entry, dict) and entry.get(GUEST_FLAG) is True


class BusinessDesk:
    """The ENTIRE surface a business guest may reach. One method, text in and
    text out.

    `__slots__` is the security statement: this object holds a guest id, a
    display name, a frozen config record, the shared thread pool and a cache
    path. There is no brain, no memory, no notify, no approvals, no kernel and
    no Context on it, so nothing a guest types can walk from here to the
    owner's data — not because a check refuses, but because the reference does
    not exist.
    """

    __slots__ = ("_gid", "_name", "_opts", "_tasks", "_cache")

    def __init__(self, gid: str, name: str, opts: Options, tasks,
                 cache_path=None):
        self._gid = str(gid)
        self._name = str(name or gid)
        self._opts = opts
        self._tasks = tasks
        self._cache = cache_path

    @property
    def guest_id(self) -> str:
        return self._gid

    def handles(self, text: str) -> bool:
        """Should this message go to the desk instead of ordinary chat?"""
        return looks_like_dealership(text)

    async def _inventory(self) -> Inventory:
        return await self._tasks.run_sync(
            load, self._opts.workbook, self._opts.sheet,
            cache_path=self._cache)

    async def ask(self, text: str) -> str:
        """One dealership question. Answers from the workbook only."""
        try:
            inv = await self._inventory()
        except Exception as e:  # noqa: BLE001 — never leak an internal error
            _log.error("dealership desk load failed %s",
                       log.kv(guest=self._gid, err=type(e).__name__))
            return ("I can't get to the inventory sheet right now. Try again"
                    " in a few minutes.")
        return answer(text, inv, self._opts)

    async def help_text(self) -> str:
        return HELP


def guest_desks(ctx: Context, roster_block, cache_path=None) -> dict:
    """Desks for every roster entry that holds the flag. Called ONCE at boot.

    Returns `{}` — no desks at all — unless `dealership.enabled` is true and a
    workbook is configured. Deny by default at the feature level, before any
    per-guest question is asked.
    """
    try:
        opts = Options.from_extras(getattr(ctx, "extras", {}) or {})
        if not opts.ready:
            return {}
        people = roster_block.get("people") if isinstance(roster_block, dict) else None
        out: dict = {}
        for entry in people if isinstance(people, list) else []:
            if not isinstance(entry, dict):
                continue
            if entry.get("enabled") is not True or not business_flag(entry):
                continue
            gid = str(entry.get("id") or "")
            if not _ID_RE.fullmatch(gid):
                _log.warning("dealership: roster entry has an invalid id")
                continue
            out[gid] = BusinessDesk(
                gid, str(entry.get("name") or gid), opts,
                getattr(ctx, "tasks", None), cache_path)
        if out:
            _log.info("dealership: business desks for %d guest(s)", len(out))
        return out
    except Exception as e:  # noqa: BLE001 — no desks is the safe failure
        _log.error("dealership: desk wiring failed (%s)", type(e).__name__)
        return {}


def desk_for(desks, guest):
    """The PER-REQUEST re-check: the desk for this guest, or None.

    `guest` is the server-derived roster entry the invite cookie resolved to,
    never anything from a request body. Revocation is live — clear the flag in
    config.json and the very next message falls back to ordinary guest chat.
    """
    if not isinstance(desks, dict) or not desks:
        return None
    if not business_flag(guest):
        return None
    gid = str(guest.get("id") or "")
    return desks.get(gid) if gid else None


# --------------------------------------------------------------------------- #
# the owner-facing plugin
# --------------------------------------------------------------------------- #


class DealershipPlugin(Plugin):
    """Inventory and sales questions over the dealer's own workbook."""

    name = "dealership"
    intents = ("dealership", "inventory", "carsales")
    description = ("used-car dealership: inventory count and value, days on"
                   " lot, what sold, gross per unit, from the dealer's Excel"
                   " workbook")
    #: Zero brain calls. Declared here as well as in the manifest so the
    #: intersection holds even if the table is ever widened by accident.
    capabilities = ("reply-channel",)

    def catalog_entries(self) -> list[dict]:
        # Advertise ONE line. `inventory` and `carsales` are pure aliases:
        # handle() strips whichever of the three prefixed the message and then
        # answers the same question against the same workbook. Both stay in
        # `intents` and stay dispatchable.
        return [{"intent": "dealership", "description": self.description}]

    async def handle(self, msg: Message, params: dict, ctx: Context) -> Reply:
        opts = Options.from_extras(getattr(ctx, "extras", {}) or {})
        if not opts.enabled:
            return Reply(text=(
                "The dealership block is off. Set \"dealership\": "
                "{\"enabled\": true, \"workbook\": \"...\"} in config.json and"
                " point it at the inventory workbook."))
        if not opts.workbook:
            return Reply(text=(
                "No workbook path is configured. Add \"workbook\" to the"
                " dealership block in config.json."))
        text = str(getattr(msg, "text", "") or "")
        for intent in self.intents:
            text = re.sub(rf"^\s*{intent}\b[:,]?\s*", "", text, flags=re.I)
        try:
            inv = await ctx.tasks.run_sync(load, opts.workbook, opts.sheet)
        except Exception as e:  # noqa: BLE001
            _log.error("dealership: load failed (%s)", type(e).__name__)
            return Reply(text="I couldn't open the inventory workbook.")
        return Reply(text=answer(text, inv, opts))
