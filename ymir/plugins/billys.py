"""Billy's Corner — the family restaurant, read through the Clover POS.

WHAT THIS IS
------------
A reporting layer over Clover's Platform API for one merchant. It answers
"how did we do" without opening the Dashboard, and it pushes the day's
numbers on its own every night. Everything it computes is DETERMINISTIC —
no brain call is made for any question a query can answer.

WHAT IT DELIBERATELY DOES NOT DO
--------------------------------
No webhooks (they need a registered app; we poll instead). No two-way
inventory sync. No refund workflow — the Platform API's POST /payments only
RECORDS an external tender, it cannot charge or refund a card. No accounting
sync. Each of those is either impossible through this API or a solved
commercial category; none belongs in a personal assistant.

THE CLIENT
----------
All HTTP lives in `ymir/cloverapi.py` (range-chunked, paginated, rate-limit
aware). This module imports it DEFENSIVELY: if it is missing, half-built or
renamed, discovery still succeeds and the plugin answers with a clear
"not wired up yet" message instead of taking the daemon's plugin loader down
with it.

THE API GOTCHAS THIS FILE IS RESPONSIBLE FOR
--------------------------------------------
* 90-DAY SILENT TRUNCATION — a time-filtered query returns at most 90 days
  and the server ADJUSTS the window instead of erroring, so a naive backfill
  is silently wrong. Every range this module asks for is split into windows
  of `_CHUNK_DAYS` (89) or less and re-joined, deduped by id. The client
  chunks too; doing it here as well is deliberate belt-and-braces, because
  the failure mode is wrong numbers with no error.
* NESTED COLLECTIONS CANNOT BE PAGINATED and cap at 100 — an order with 150
  line items returns 100. We can't fix that from here, so we DETECT it (an
  order whose line-item list is exactly 100 long) and say so in the report
  rather than quietly under-counting the top sellers.
* EPOCH MILLISECONDS, UTC, no timezone attached; the Dashboard renders
  merchant-local. Every boundary here goes through the merchant timezone.
* MONEY IS INTEGER CENTS everywhere. Nothing in this file uses floats for
  money; formatting to dollars happens once, at the edge.
* SOFT DELETES — deleted records keep coming back with a `deletedTime`.
  Filtered explicitly, orders and payments and line items alike.
* SHIFTS are the ugly corner: per-employee requests (250 ms apart so the
  16 req/s per-token limit is never in play), `in_time`/`out_time` are
  snake_case in an otherwise camelCase API, and an employee with no shifts
  answers 404 rather than an empty list.
* THE BUSINESS DAY DOES NOT START AT MIDNIGHT. A restaurant that closes at
  2am books those tickets on the previous day. `day_start_hour` (default 4)
  defines the boundary and every window in this module respects it.

CONFIG (config.json extras — disabled by default; see the config spec)
----------------------------------------------------------------------
    "billys": {
      "enabled": false,
      "merchant_id": "",
      "token_ref": "keychain:ymir-clover-token",
      "timezone": "America/Chicago",
      "day_start_hour": 4,
      "summary_hour": 3,
      "low_stock_threshold": 3,
      "low_stock_check_hours": 6,
      "low_stock_cooldown_hours": 72,
      "sandbox": false
    }

`token_ref` is a REFERENCE, never the secret: "keychain:<service>" (read
with the stock `security` CLI, account "ymir") or "env:<VAR>". The token is
never logged, echoed or included in an error message.
"""

from __future__ import annotations

import asyncio
import datetime as _dt
import os
import re
import time
from pathlib import Path
from typing import Any, Iterable
from zoneinfo import ZoneInfo

from .. import log
from ..config import DATA
from ..events import Message, Reply
from ..integrity import load_json_state
from ..util import write_json_atomic
from .base import Context, Plugin

_log = log.get("plugins.billys")

# --------------------------------------------------------------------------- #
# defensive import of the sibling HTTP client
# --------------------------------------------------------------------------- #
# The client is a separate module written in parallel. A missing or broken
# `cloverapi` must degrade to a clear message, never break plugin discovery,
# so this import can fail in ANY way (absent, SyntaxError, import-time raise)
# and still leave the module importable.
try:  # pragma: no cover - exercised by whichever half of the branch is live
    from .. import cloverapi as _clover  # type: ignore[attr-defined]
    _CLOVER_ERR = ""
except Exception as _e:  # noqa: BLE001 — see above
    _clover = None
    _CLOVER_ERR = f"{type(_e).__name__}: {_e}"

# --------------------------------------------------------------------------- #
# constants
# --------------------------------------------------------------------------- #

BASE_PROD = "https://api.clover.com"
BASE_SANDBOX = "https://apisandbox.dev.clover.com"

STATE_SUMMARY = DATA / "billys_summary.json"    # nightly-summary debounce
STATE_LOWSTOCK = DATA / "billys_lowstock.json"  # per-item alert debounce

MS_PER_DAY = 86_400_000

#: Time-filter windows are chunked to this many days. The API truncates at 90
#: WITHOUT ERRORING, so we stay strictly under it.
_CHUNK_DAYS = 89

#: Spacing between per-employee shift requests. The per-token ceiling is
#: 16 req/s; 250 ms is ~4 req/s, comfortably clear of a 429.
_EMPLOYEE_SPACING_S = 0.25

#: Bound the per-employee loop so a merchant with a huge staff list can never
#: turn one question into a multi-minute request storm.
_MAX_EMPLOYEES = 80

#: Clover caps a nested collection at 100 and cannot paginate it. A line-item
#: list of exactly this length is assumed truncated and reported as such.
_NESTED_CAP = 100

_DEFAULT_TZ = "America/Chicago"

#: Order states that are not revenue.
_DEAD_ORDER_STATES = {"VOIDED", "DELETED", "CANCELED", "CANCELLED", "REFUNDED"}
#: Payment results / states that did not collect money.
_DEAD_PAYMENT_RESULTS = {"VOIDED", "VOID", "FAIL", "FAILED", "DECLINED", "CANCELED",
                         "CANCELLED", "INITIALIZED", "AUTH"}

_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday",
             "saturday", "sunday")

_DISABLED_MSG = (
    "Billy's Corner reporting is off. Set \"billys\": {\"enabled\": true, "
    "\"merchant_id\": \"...\"} in config.json to arm it."
)

_TOKEN_MSG = (
    "No Clover API token yet. In the LIVE Dashboard: Settings → View all "
    "settings → Business Operations → API tokens → create one (needs an "
    "Admin account with 2FA). Then store it, don't paste it into config:\n"
    "  security add-generic-password -s ymir-clover-token -a ymir -w\n"
    "config.json only holds the reference (\"token_ref\")."
)


class ClientUnavailable(RuntimeError):
    """The cloverapi client, or one operation on it, isn't there yet."""


# --------------------------------------------------------------------------- #
# tiny helpers — money, shapes, deletes
# --------------------------------------------------------------------------- #

def _rows(payload: Any) -> list[dict]:
    """Normalise a Clover list payload to a list of dicts.

    Clover wraps collections as {"elements": [...]}; a client may hand back
    either that or a plain list. Anything else is treated as empty rather
    than raising into a scheduler job.
    """
    if payload is None:
        return []
    if isinstance(payload, dict):
        payload = payload.get("elements", [])
    if not isinstance(payload, (list, tuple)):
        return []
    return [r for r in payload if isinstance(r, dict)]


def _cents(value: Any) -> int:
    """Clover money is an integer number of cents. Anything unparseable is 0."""
    if value is None or isinstance(value, bool):
        return 0
    try:
        return int(value)
    except (TypeError, ValueError):
        try:
            return int(round(float(value)))
        except (TypeError, ValueError):
            return 0


def _ms(value: Any) -> int | None:
    """An epoch-milliseconds field, or None when absent/garbage."""
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return None


def _first(rec: dict, *names: str) -> Any:
    """First present, non-None key among `names`.

    Exists because Clover is not internally consistent: shifts use snake_case
    `in_time`/`out_time` while the rest of the API is camelCase.
    """
    for n in names:
        if n in rec and rec[n] is not None:
            return rec[n]
    return None


def _is_deleted(rec: dict) -> bool:
    """Soft deletes still come back in responses; callers must filter them."""
    return _first(rec, "deletedTime", "deleted_time") is not None


def _fmt_money(cents: int) -> str:
    neg = cents < 0
    s = f"${abs(int(cents)) / 100:,.2f}"
    return f"-{s}" if neg else s


def _fmt_hour(hour: int) -> str:
    h = int(hour) % 24
    suffix = "am" if h < 12 else "pm"
    base = h % 12 or 12
    return f"{base}{suffix}"


def _pct_delta(now_v: int, then_v: int) -> str:
    if then_v <= 0:
        return "n/a (nothing to compare)" if now_v <= 0 else "no comparable day"
    pct = (now_v - then_v) * 100.0 / then_v
    sign = "+" if pct >= 0 else ""
    return f"{sign}{pct:.1f}%"


# --------------------------------------------------------------------------- #
# the business day
# --------------------------------------------------------------------------- #

def _tz(name: str):
    try:
        return ZoneInfo(name or _DEFAULT_TZ)
    except Exception:  # noqa: BLE001 — a bad tz string must not break a job
        _log.warning("unknown timezone %r — using %s", name, _DEFAULT_TZ)
        try:
            return ZoneInfo(_DEFAULT_TZ)
        except Exception:  # noqa: BLE001 — no tzdata at all
            return _dt.timezone.utc


def _now_ms() -> int:
    return int(time.time() * 1000)


def _local(ms: int, tz) -> _dt.datetime:
    """Epoch ms (UTC, per Clover) rendered in the merchant's local time."""
    return _dt.datetime.fromtimestamp(int(ms) / 1000.0, tz=_dt.timezone.utc).astimezone(tz)


def _business_date(ms: int, tz, day_start_hour: int) -> _dt.date:
    """Which business day an instant belongs to.

    With `day_start_hour=4`, 1:30am Wednesday is still Tuesday's business —
    the whole reason this function exists.
    """
    dt = _local(ms, tz)
    if dt.hour < int(day_start_hour):
        return (dt - _dt.timedelta(days=1)).date()
    return dt.date()


def _day_start_ms(date: _dt.date, tz, day_start_hour: int) -> int:
    naive = _dt.datetime(date.year, date.month, date.day, int(day_start_hour) % 24)
    return int(naive.replace(tzinfo=tz).timestamp() * 1000)


def _day_window(date: _dt.date, tz, day_start_hour: int) -> tuple[int, int]:
    """[start, end) in epoch ms for one business day."""
    return (
        _day_start_ms(date, tz, day_start_hour),
        _day_start_ms(date + _dt.timedelta(days=1), tz, day_start_hour),
    )


def _label_for(date: _dt.date) -> str:
    return date.strftime("%a %b %-d") if os.name != "nt" else date.strftime("%a %b %d")


# --------------------------------------------------------------------------- #
# computation — pure, deterministic, no I/O
# --------------------------------------------------------------------------- #

def order_counts(order: dict) -> bool:
    """Does this order count as revenue?

    Excludes soft deletes (a `deletedTime` that still ships in the payload)
    and dead states. Test-mode orders never count.
    """
    if not isinstance(order, dict):
        return False
    if _is_deleted(order):
        return False
    if str(_first(order, "state", "status") or "").upper() in _DEAD_ORDER_STATES:
        return False
    if bool(order.get("testMode")):
        return False
    return True


def payment_counts(payment: dict) -> bool:
    """Did this payment actually collect money?

    A voided payment is still returned by the API, carrying `voided: true`
    (or a `voidReason`, or a non-SUCCESS `result`). It must not reach a total.
    """
    if not isinstance(payment, dict):
        return False
    if _is_deleted(payment):
        return False
    if bool(_first(payment, "voided", "isVoided")):
        return False
    if _first(payment, "voidReason", "void_reason") is not None:
        return False
    result = str(_first(payment, "result", "status") or "").upper()
    if result in _DEAD_PAYMENT_RESULTS:
        return False
    return True


def _line_items(order: dict) -> tuple[list[dict], bool]:
    """(countable line items, possibly truncated?) for one order.

    Nested collections cannot be paginated and silently cap at 100, so a list
    of EXACTLY 100 is suspicious and gets flagged: the caller reports the
    caveat instead of silently under-counting top sellers. A client that
    re-fetches the capped sub-resource returns more than 100 and clears the
    flag by itself, which is why this is `==` and not `>=`.
    """
    raw = _rows(_first(order, "lineItems", "line_items"))
    truncated = len(raw) == _NESTED_CAP
    keep = [
        li for li in raw
        if not _is_deleted(li) and not bool(_first(li, "refunded", "isRefunded"))
    ]
    return keep, truncated


def _item_name(li: dict) -> str:
    name = _first(li, "name", "alternateName")
    if not name:
        item = li.get("item")
        if isinstance(item, dict):
            name = item.get("name")
    return str(name or "(unnamed)")


def _payment_employee(payment: dict) -> str:
    emp = payment.get("employee")
    if isinstance(emp, dict):
        return str(emp.get("id") or "")
    return str(_first(payment, "employeeId", "employee_id") or "")


def compute_summary(
    orders: Iterable[dict],
    payments: Iterable[dict],
    tz,
    day_start_hour: int,
) -> dict:
    """Everything the reports need, from raw orders + payments.

    Gross and ticket count come from ORDERS (Clover has no reporting API —
    totals are derived). Tips and collected come from PAYMENTS, which is the
    only place a tip exists. Both sides drop soft-deleted records; payments
    additionally drop voids.
    """
    gross = 0
    tickets = 0
    per_hour: dict[int, int] = {}
    items: dict[str, dict] = {}
    dropped_orders = 0
    capped_orders = 0

    for o in orders:
        if not order_counts(o):
            dropped_orders += 1
            continue
        total = _cents(_first(o, "total"))
        gross += total
        tickets += 1
        created = _ms(_first(o, "createdTime", "clientCreatedTime", "created_time"))
        if created is not None:
            hour = _local(created, tz).hour
            per_hour[hour] = per_hour.get(hour, 0) + total
        lis, truncated = _line_items(o)
        if truncated:
            capped_orders += 1
        for li in lis:
            name = _item_name(li)
            rec = items.setdefault(name, {"name": name, "qty": 0, "cents": 0})
            rec["qty"] += 1
            rec["cents"] += _cents(_first(li, "price"))

    collected = 0
    tips = 0
    payment_count = 0
    dropped_payments = 0
    by_employee: dict[str, dict] = {}
    for p in payments:
        if not payment_counts(p):
            dropped_payments += 1
            continue
        amount = _cents(_first(p, "amount"))
        tip = _cents(_first(p, "tipAmount", "tip_amount"))
        collected += amount
        tips += tip
        payment_count += 1
        eid = _payment_employee(p)
        if eid:
            rec = by_employee.setdefault(eid, {"tips": 0, "collected": 0, "payments": 0})
            rec["tips"] += tip
            rec["collected"] += amount
            rec["payments"] += 1

    active = sorted(per_hour.items())
    best = max(active, key=lambda kv: kv[1]) if active else None
    worst = min(active, key=lambda kv: kv[1]) if active else None

    top = sorted(items.values(), key=lambda r: (-r["qty"], -r["cents"], r["name"]))

    return {
        "gross_cents": gross,
        "tickets": tickets,
        "avg_ticket_cents": (gross // tickets) if tickets else 0,
        "per_hour": per_hour,
        "best_hour": best,
        "worst_hour": worst,
        "top_items": top,
        "collected_cents": collected,
        "tips_cents": tips,
        "payments": payment_count,
        "tips_by_employee": by_employee,
        "excluded_orders": dropped_orders,
        "excluded_payments": dropped_payments,
        "item_capped_orders": capped_orders,
    }


def format_summary(
    summary: dict,
    label: str,
    *,
    prior: dict | None = None,
    prior_label: str = "",
    top_n: int = 5,
    partial: bool = False,
) -> str:
    """Render a summary the way he reads it: money first, then the shape."""
    lines: list[str] = []
    head = f"Billy's Corner — {label}"
    if partial:
        head += " (so far)"
    lines.append(head)

    tickets = summary.get("tickets", 0)
    if not tickets:
        lines.append("No tickets rung up yet.")
    else:
        lines.append(
            f"{_fmt_money(summary['gross_cents'])} across {tickets} "
            f"ticket{'s' if tickets != 1 else ''} · avg "
            f"{_fmt_money(summary['avg_ticket_cents'])}"
        )
        best, worst = summary.get("best_hour"), summary.get("worst_hour")
        if best:
            piece = f"Best hour {_fmt_hour(best[0])} {_fmt_money(best[1])}"
            if worst and worst[0] != best[0]:
                piece += f" · slowest {_fmt_hour(worst[0])} {_fmt_money(worst[1])}"
            lines.append(piece)
        if summary.get("payments"):
            lines.append(
                f"Tips {_fmt_money(summary['tips_cents'])} on "
                f"{_fmt_money(summary['collected_cents'])} collected"
            )
        top = summary.get("top_items") or []
        if top:
            lines.append("Top sellers:")
            for rec in top[:top_n]:
                lines.append(
                    f"  • {rec['name']} ×{rec['qty']} ({_fmt_money(rec['cents'])})"
                )

    if prior is not None:
        delta = _pct_delta(summary.get("gross_cents", 0), prior.get("gross_cents", 0))
        lines.append(
            f"vs {prior_label or 'the same day last week'}: {delta} "
            f"({_fmt_money(prior.get('gross_cents', 0))}, "
            f"{prior.get('tickets', 0)} tickets)"
        )

    capped = summary.get("item_capped_orders", 0)
    if capped:
        lines.append(
            f"⚠ {capped} order{'s' if capped != 1 else ''} may have hit "
            "Clover's 100-line-item cap — top sellers there are a floor."
        )
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# question parsing — deterministic, ZERO brain calls
# --------------------------------------------------------------------------- #

def _week_start(date: _dt.date) -> _dt.date:
    return date - _dt.timedelta(days=date.weekday())


def _month_start(date: _dt.date) -> _dt.date:
    return date.replace(day=1)


def _prev_month_start(date: _dt.date) -> _dt.date:
    first = date.replace(day=1)
    return (first - _dt.timedelta(days=1)).replace(day=1)


def _last_weekday(today: _dt.date, weekday: int) -> _dt.date:
    """The most recent PAST occurrence of `weekday` (0=Mon), never today."""
    delta = (today.weekday() - weekday) % 7
    return today - _dt.timedelta(days=delta or 7)


def parse_question(text: str, tz, day_start_hour: int, now_ms: int) -> dict:
    """Map a plain-English question to a mode plus concrete ms windows.

    Returns {mode, label, start, end, partial, compare|None}. Nothing here
    calls a model: every window is arithmetic on the business calendar.
    """
    low = (text or "").lower().strip()
    today = _business_date(now_ms, tz, day_start_hour)

    if any(w in low for w in ("low stock", "low-stock", "running low", "running out",
                              "reorder", "re-order", "restock", "out of stock", "86")):
        return {"mode": "lowstock", "label": "right now", "start": 0, "end": 0,
                "partial": False, "compare": None}

    if any(w in low for w in ("labor", "labour", "payroll", "tips", "tip out",
                              "who worked", "hours worked", "shift", "clocked")):
        mode = "labor"
    elif any(w in low for w in ("selling", "sellers", "top item", "top items",
                                "best seller", "popular", "menu mix", "moving")):
        mode = "items"
    else:
        mode = "sales"

    compare_ask = any(w in low for w in ("compare", "compared", "vs", "versus",
                                         "against", "last week"))

    # An explicitly named weekday ("last Tuesday").
    named: _dt.date | None = None
    for idx, day in enumerate(_WEEKDAYS):
        if re.search(rf"\b{day}\b", low):
            named = _last_weekday(today, idx)
            break

    def window(d0: _dt.date, d1: _dt.date | None = None) -> tuple[int, int]:
        d1 = d1 or d0
        return _day_start_ms(d0, tz, day_start_hour), _day_start_ms(
            d1 + _dt.timedelta(days=1), tz, day_start_hour
        )

    def day_result(d: _dt.date, *, compare_to: _dt.date | None, partial=False) -> dict:
        s, e = window(d)
        out = {"mode": mode, "label": _label_for(d), "start": s,
               "end": min(e, now_ms) if partial else e, "partial": partial,
               "compare": None}
        if compare_to is not None:
            cs, ce = window(compare_to)
            out["compare"] = {"label": _label_for(compare_to), "start": cs, "end": ce}
        return out

    if named is not None:
        # "how did we do compared to last Tuesday" → today vs that Tuesday.
        # A bare "last Tuesday" → that Tuesday vs the Tuesday before it.
        if any(w in low for w in ("compare", "compared", "vs", "versus", "against")):
            return day_result(today, compare_to=named, partial=True)
        return day_result(named, compare_to=named - _dt.timedelta(days=7))

    if "yesterday" in low:
        y = today - _dt.timedelta(days=1)
        return day_result(y, compare_to=y - _dt.timedelta(days=7))

    if "last month" in low:
        start_d = _prev_month_start(today)
        end_d = _month_start(today) - _dt.timedelta(days=1)
        s, e = window(start_d, end_d)
        return {"mode": mode, "label": start_d.strftime("%B %Y"), "start": s,
                "end": e, "partial": False, "compare": None}

    if "this month" in low or ("month" in low and "last" not in low):
        start_d = _month_start(today)
        s, _ = window(start_d)
        return {"mode": mode, "label": f"{start_d.strftime('%B')} so far",
                "start": s, "end": now_ms, "partial": True, "compare": None}

    if "last week" in low:
        start_d = _week_start(today) - _dt.timedelta(days=7)
        end_d = start_d + _dt.timedelta(days=6)
        s, e = window(start_d, end_d)
        return {"mode": mode, "label": f"week of {_label_for(start_d)}",
                "start": s, "end": e, "partial": False, "compare": None}

    if "week" in low:
        start_d = _week_start(today)
        s, _ = window(start_d)
        prev = start_d - _dt.timedelta(days=7)
        ps, _ = window(prev)
        return {
            "mode": mode, "label": f"week of {_label_for(start_d)} so far",
            "start": s, "end": now_ms, "partial": True,
            # same elapsed slice of last week, so the comparison is honest
            "compare": {"label": "same stretch last week", "start": ps,
                        "end": ps + (now_ms - s)},
        }

    # Default: today so far, compared with the same weekday last week when the
    # question asked for a comparison.
    return day_result(
        today,
        compare_to=(today - _dt.timedelta(days=7)) if compare_ask else None,
        partial=True,
    )


# --------------------------------------------------------------------------- #
# client adapter — resolves the parallel module's surface defensively
# --------------------------------------------------------------------------- #

#: logical operation -> the names we will accept on the client object. The
#: client is written in parallel; accepting a few obvious spellings (and
#: failing with a NAMED operation when none matches) beats a crash.
_OPS: dict[str, tuple[str, ...]] = {
    "orders": ("orders_in_range", "orders", "list_orders", "get_orders",
               "fetch_orders"),
    "payments": ("payments_in_range", "payments", "list_payments",
                 "get_payments", "fetch_payments"),
    "items": ("items", "list_items", "get_items"),
    "low_stock_items": ("low_stock_items", "low_stock", "items_low_stock",
                        "list_low_stock_items", "low_stock_item_stocks"),
    "employees": ("employees", "list_employees", "get_employees"),
    #: per-employee shifts — `GET /employees/{id}/shifts`, the documented
    #: shape, which 404s when that employee has none.
    "shifts": ("employee_shifts", "shifts_for_employee", "shifts",
               "list_shifts", "get_shifts"),
    #: merchant-wide shifts over a window. One request instead of N, so it is
    #: preferred whenever the client offers it.
    "shifts_range": ("shifts_in_range", "all_shifts", "merchant_shifts"),
    "merchant": ("merchant_info", "merchant", "get_merchant"),
}

_FACTORIES = ("CloverClient", "Client", "client", "build_client", "make_client",
              "connect")


def _positional_arity(fn) -> int:
    """How many positional parameters a bound client method takes.

    Used only to tell a per-employee `shifts(emp, start, end)` from a
    merchant-wide `shifts(start, end)`. Unknowable signatures assume the
    documented per-employee shape, which is the safe default: it costs an
    extra request, never a wrong window.
    """
    import inspect
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return 3
    count = 0
    for p in sig.parameters.values():
        if p.kind is p.VAR_POSITIONAL:
            return 3
        if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD):
            count += 1
    return count


class ClientAdapter:
    """Thin façade over whatever `cloverapi` exposes.

    Every call resolves its method by name at CALL time, so a client that is
    only half-written costs us one clear message about one missing operation
    rather than a broken plugin.
    """

    def __init__(self, raw: Any):
        self._raw = raw

    def has(self, op: str) -> bool:
        return self._resolve(op, quiet=True) is not None

    def _resolve(self, op: str, *, quiet: bool = False):
        for name in _OPS.get(op, (op,)):
            fn = getattr(self._raw, name, None)
            if callable(fn):
                return fn
        if quiet:
            return None
        raise ClientUnavailable(
            f"the Clover client has no '{op}' operation yet "
            f"(looked for: {', '.join(_OPS.get(op, (op,)))})"
        )

    def call(self, op: str, *args, **kwargs):
        return self._resolve(op)(*args, **kwargs)

    def shift_source(self):
        """How this client can answer "who worked when": ``(mode, callable)``.

        ``"range"`` is a single merchant-wide window read and is preferred —
        one request instead of one per employee, so no rate-limit exposure at
        all. ``"per_employee"`` is the documented per-employee endpoint, which
        needs the spacing and the 404 handling. Arity decides between them
        when a client names a range read `shifts`.
        """
        fn = self._resolve("shifts_range", quiet=True)
        if fn is not None:
            return "range", fn
        fn = self._resolve("shifts", quiet=True)
        if fn is None:
            return None, None
        return ("per_employee" if _positional_arity(fn) >= 3 else "range"), fn


def _resolve_token(token_ref: str) -> str:
    """Resolve the token REFERENCE to a secret. Never logged, never returned
    in an error string."""
    ref = (token_ref or "").strip()
    if not ref:
        ref = "keychain:ymir-clover-token"
    if ref.startswith("env:"):
        return os.environ.get(ref[4:].strip(), "")
    if ref.startswith("keychain:"):
        service = ref[9:].strip() or "ymir-clover-token"
        try:
            from ..config import _keychain_secret
            return _keychain_secret(service, "ymir")
        except Exception as e:  # noqa: BLE001 — a missing keychain is "no token"
            _log.warning("clover token lookup failed for service %r: %s", service, e)
            return ""
    # A bare value is treated as an env var name, never as an inline secret:
    # secrets do not belong in config.json. CLOVER_API_TOKEN is the last
    # resort, matching what ymir/cloverapi.py resolves on its own.
    return os.environ.get(ref, "") or os.environ.get("CLOVER_API_TOKEN", "")


def build_client(cfg: dict, token: str) -> ClientAdapter:
    """Instantiate the parallel client, tolerating its exact signature."""
    if _clover is None:
        raise ClientUnavailable(
            "the Clover API client (ymir/cloverapi.py) isn't available"
            + (f" — {_CLOVER_ERR}" if _CLOVER_ERR else "")
        )
    factory = None
    for name in _FACTORIES:
        candidate = getattr(_clover, name, None)
        if callable(candidate):
            factory = candidate
            break
    if factory is None:
        raise ClientUnavailable(
            "ymir/cloverapi.py exposes no client factory "
            f"(looked for: {', '.join(_FACTORIES)})"
        )
    base = BASE_SANDBOX if cfg.get("sandbox") else BASE_PROD
    attempts = (
        lambda: factory(merchant_id=cfg["merchant_id"], token=token, base_url=base),
        lambda: factory(merchant_id=cfg["merchant_id"], token=token),
        lambda: factory(cfg["merchant_id"], token),
        lambda: factory(),
    )
    last: Exception | None = None
    for attempt in attempts:
        try:
            return ClientAdapter(attempt())
        except TypeError as e:  # wrong signature — try the next shape
            last = e
    raise ClientUnavailable(f"couldn't construct the Clover client: {last}")


def _is_not_found(exc: Exception) -> bool:
    """A 404, in whatever shape the client raises it.

    Clover answers 404 for an employee with NO SHIFTS. That is data, not an
    error, and treating it as one would make the labor report look broken
    every time somebody didn't work.
    """
    for attr in ("status", "status_code", "code", "http_status"):
        try:
            if int(getattr(exc, attr)) == 404:
                return True
        except (TypeError, ValueError, AttributeError):
            pass
    text = str(exc).lower()
    return "404" in text or "not found" in text


# --------------------------------------------------------------------------- #
# state (atomic, DATA/) — the debounce that keeps proactive features quiet
# --------------------------------------------------------------------------- #

def _load_state(path: Path) -> dict:
    obj, status = load_json_state(path, expect=dict, label=path.name)
    if status == "ok" and isinstance(obj, dict):
        return obj
    return {}


def _save_state(path: Path, obj: dict) -> None:
    try:
        write_json_atomic(path, obj)
    except OSError as e:
        _log.warning("billys state write failed (%s): %s", path.name, e)


# --------------------------------------------------------------------------- #
# the plugin
# --------------------------------------------------------------------------- #

class BillysPlugin(Plugin):
    name = "billys"
    intents = ("billys", "clover", "possales")
    description = (
        "Billy's Corner, the family restaurant on Clover POS: sales today / "
        "this week / last month, comparisons to a past day, what's selling, "
        "labor + tips by employee, and low-stock alerts."
    )
    timeout = 240.0

    def catalog_entries(self) -> list[dict]:
        return [
            {"intent": "billys",
             "description": "Billy's Corner restaurant numbers: how did we do "
                            "today / this week / last month, compared to a past "
                            "day, what's selling, labor and tips, low stock."},
            {"intent": "clover",
             "description": "Clover POS reads for the family business: sales "
                            "totals, tickets, average ticket, hourly shape."},
            {"intent": "possales",
             "description": "Point-of-sale sales summary for the restaurant "
                            "(gross, ticket count, top items, tips)."},
        ]

    # ------------------------------------------------------------- config -- #

    def _cfg(self, ctx: Context) -> dict:
        raw = (getattr(ctx, "extras", None) or {}).get("billys", {}) or {}

        def _num(key, default, lo, hi, cast=int):
            try:
                val = cast(raw.get(key, default))
            except (TypeError, ValueError):
                return default
            return max(lo, min(hi, val))

        return {
            "enabled": raw.get("enabled") is True,
            "merchant_id": str(raw.get("merchant_id") or "").strip(),
            "token_ref": str(raw.get("token_ref") or "keychain:ymir-clover-token"),
            "timezone": str(raw.get("timezone") or _DEFAULT_TZ),
            "day_start_hour": _num("day_start_hour", 4, 0, 23),
            "summary_hour": _num("summary_hour", 3, 0, 23),
            "low_stock_threshold": _num("low_stock_threshold", 3, 0, 100_000),
            "low_stock_check_hours": _num("low_stock_check_hours", 6.0, 0.25, 48.0, float),
            "low_stock_cooldown_hours": _num("low_stock_cooldown_hours", 72.0, 0.0,
                                             24 * 30.0, float),
            "sandbox": raw.get("sandbox") is True,
        }

    # Test seam: overridden in tests to inject a fake client.
    def _client(self, cfg: dict) -> ClientAdapter:
        token = _resolve_token(cfg["token_ref"])
        if not token:
            raise ClientUnavailable(_TOKEN_MSG)
        return build_client(cfg, token)

    # ------------------------------------------------------------ startup -- #

    async def startup(self, ctx: Context) -> None:
        """Register the proactive jobs — and only when actually armed.

        Disabled, or with no merchant id, this registers NOTHING: a plugin
        that is off must not put jobs on the scheduler.
        """
        cfg = self._cfg(ctx)
        if not cfg["enabled"]:
            _log.info("billys disabled — no jobs registered")
            return
        if not cfg["merchant_id"]:
            _log.warning("billys enabled but no merchant_id — no jobs registered")
            return
        if ctx.scheduler is None:
            return

        async def summary_job():
            await self.nightly_summary(ctx)

        async def low_stock_job():
            await self.low_stock_sweep(ctx)

        ctx.scheduler.register(
            "billys_nightly_summary", summary_job, at_hour=cfg["summary_hour"]
        )
        ctx.scheduler.register(
            "billys_low_stock", low_stock_job,
            every_hours=cfg["low_stock_check_hours"],
        )

    # --------------------------------------------------------- fetch layer -- #

    async def _fetch_range(self, ctx: Context, client: ClientAdapter, op: str,
                           start_ms: int, end_ms: int) -> list[dict]:
        """Fetch a time range in <=89-day chunks, deduped by id.

        The 90-day filter ceiling is enforced SILENTLY by the server — it
        adjusts the window and returns a plausible, wrong answer. Chunking is
        the only defense, and it is cheap, so this module does it even though
        the client does too.
        """
        out: list[dict] = []
        seen: set[str] = set()
        cursor = int(start_ms)
        end_ms = int(end_ms)
        span = _CHUNK_DAYS * MS_PER_DAY
        while cursor < end_ms:
            chunk_end = min(cursor + span, end_ms)
            # Plans are half-open [start, end); Clover filters are inclusive on
            # both sides. Subtract one millisecond so the next business day's
            # first instant is never counted in the previous day.
            payload = await ctx.tasks.run_sync(
                client.call, op, cursor, chunk_end - 1)
            for rec in _rows(payload):
                rid = rec.get("id")
                if rid is not None:
                    key = str(rid)
                    if key in seen:
                        continue
                    seen.add(key)
                out.append(rec)
            cursor = chunk_end
        return out

    async def _window_summary(self, ctx: Context, client: ClientAdapter, cfg: dict,
                              tz, start_ms: int, end_ms: int) -> dict:
        orders = await self._fetch_range(ctx, client, "orders", start_ms, end_ms)
        try:
            payments = await self._fetch_range(ctx, client, "payments", start_ms, end_ms)
        except ClientUnavailable:
            payments = []  # tips are a bonus; the sales total stands without them
        return compute_summary(orders, payments, tz, cfg["day_start_hour"])

    # -------------------------------------------------------------- report -- #

    async def sales_report(self, ctx: Context, client: ClientAdapter, cfg: dict,
                           plan: dict, *, top_n: int = 5) -> str:
        tz = _tz(cfg["timezone"])
        summary = await self._window_summary(
            ctx, client, cfg, tz, plan["start"], plan["end"]
        )
        prior = prior_label = None
        cmp_plan = plan.get("compare")
        if cmp_plan:
            prior = await self._window_summary(
                ctx, client, cfg, tz, cmp_plan["start"], cmp_plan["end"]
            )
            prior_label = cmp_plan.get("label", "")
        return format_summary(
            summary, plan["label"], prior=prior, prior_label=prior_label or "",
            top_n=top_n, partial=plan.get("partial", False),
        )

    async def items_report(self, ctx: Context, client: ClientAdapter, cfg: dict,
                           plan: dict) -> str:
        tz = _tz(cfg["timezone"])
        summary = await self._window_summary(
            ctx, client, cfg, tz, plan["start"], plan["end"]
        )
        top = summary.get("top_items") or []
        if not top:
            return f"Nothing rung up yet for {plan['label']}."
        lines = [f"What's selling — {plan['label']}"]
        for rec in top[:12]:
            lines.append(f"  • {rec['name']} ×{rec['qty']} ({_fmt_money(rec['cents'])})")
        slow = [r for r in top if r["qty"] <= 1]
        if len(top) > 12:
            lines.append(f"  …and {len(top) - 12} more items")
        if slow and len(top) > 6:
            lines.append(f"Barely moved: {', '.join(r['name'] for r in slow[-3:])}")
        capped = summary.get("item_capped_orders", 0)
        if capped:
            lines.append(
                f"⚠ {capped} big order{'s' if capped != 1 else ''} may have hit "
                "Clover's 100-line-item cap — these counts are a floor."
            )
        return "\n".join(lines)

    # --------------------------------------------------------------- labor -- #

    def _shift_hours(self, shifts: list[dict], start: int, end: int,
                     now: int) -> tuple[int, int, bool]:
        """(seconds inside the window, shifts counted, any still open).

        `in_time` / `out_time` are snake_case here while the rest of the API
        is camelCase; both spellings are accepted. A shift with no out_time is
        still running, so it counts up to now (clamped to the window).
        """
        seconds = 0
        counted = 0
        open_shift = False
        for sh in shifts:
            if _is_deleted(sh):
                continue
            t_in = _ms(_first(sh, "in_time", "inTime"))
            if t_in is None:
                continue
            t_out = _ms(_first(sh, "out_time", "outTime"))
            if t_out is None:
                t_out = min(now, end)
                open_shift = True
            overlap = min(int(t_out), end) - max(int(t_in), start)
            if overlap <= 0:
                continue
            seconds += overlap // 1000
            counted += 1
        return seconds, counted, open_shift

    async def _shifts_by_employee(self, ctx: Context, client: ClientAdapter,
                                  employee_ids: list[str], start: int,
                                  end: int) -> tuple[dict[str, list[dict]], int]:
        """Shifts keyed by employee id, plus a count of failed lookups.

        Two shapes, because the client may offer either. A merchant-wide
        window read is one request and is used when available. The documented
        per-employee endpoint is a loop, and it is the ugly one: spacing
        between calls so the 16 req/s per-token ceiling is never approached,
        and a 404 that means "this person has no shifts" rather than a failure.
        """
        mode, fn = client.shift_source()
        if mode is None:
            raise ClientUnavailable("the Clover client has no shifts operation yet")

        out: dict[str, list[dict]] = {}
        if mode == "range":
            for sh in _rows(await ctx.tasks.run_sync(fn, start, end)):
                emp = sh.get("employee")
                eid = (str(emp.get("id") or "") if isinstance(emp, dict)
                       else str(_first(sh, "employeeId", "employee_id") or ""))
                if eid:
                    out.setdefault(eid, []).append(sh)
            return out, 0

        errors = 0
        for idx, eid in enumerate(employee_ids):
            if idx:
                # 250 ms between per-employee calls — cheap insurance against
                # the 16 req/s per-token ceiling and the 429 it earns.
                await asyncio.sleep(_EMPLOYEE_SPACING_S)
            try:
                out[eid] = _rows(await ctx.tasks.run_sync(fn, eid, start, end))
            except Exception as e:  # noqa: BLE001 — one employee can't sink the report
                if _is_not_found(e):
                    out[eid] = []  # 404 == no shifts, not an error
                else:
                    errors += 1
                    _log.warning("shift fetch failed for employee %s: %s", eid, e)
        return out, errors

    async def labor_report(self, ctx: Context, client: ClientAdapter, cfg: dict,
                           plan: dict) -> str:
        """Hours from shifts, tips from payments, joined per employee."""
        tz = _tz(cfg["timezone"])
        start, end = int(plan["start"]), int(plan["end"])
        now = _now_ms()

        try:
            employees = _rows(await ctx.tasks.run_sync(client.call, "employees"))
        except ClientUnavailable as e:
            return f"Can't read the staff list: {e}"

        employees = [e for e in employees if not _is_deleted(e)][:_MAX_EMPLOYEES]
        if not employees:
            return "No employees on the Clover account."

        summary = await self._window_summary(ctx, client, cfg, tz, start, end)
        tips_by_emp = summary.get("tips_by_employee", {})

        names = {str(e.get("id") or ""): str(e.get("name") or e.get("nickname")
                                             or e.get("id") or "?")
                 for e in employees if e.get("id")}
        try:
            shifts_by_emp, errors = await self._shifts_by_employee(
                ctx, client, list(names), start, end
            )
        except ClientUnavailable as e:
            return f"Can't read shifts: {e}"

        rows: list[dict] = []
        for eid, name in names.items():
            seconds, counted, open_shift = self._shift_hours(
                shifts_by_emp.get(eid, []), start, end, now
            )
            emp_tips = tips_by_emp.get(eid, {})
            if not counted and not emp_tips:
                continue
            rows.append({
                "name": name, "hours": seconds / 3600.0, "shifts": counted,
                "tips": emp_tips.get("tips", 0), "sales": emp_tips.get("collected", 0),
                "open": open_shift,
            })

        if not rows:
            return f"Nobody clocked in for {plan['label']}."

        rows.sort(key=lambda r: -r["hours"])
        lines = [f"Labor + tips — {plan['label']}"]
        total_hours = 0.0
        total_tips = 0
        for r in rows:
            total_hours += r["hours"]
            total_tips += r["tips"]
            tail = " (still clocked in)" if r["open"] else ""
            lines.append(
                f"  • {r['name']} — {r['hours']:.1f}h, {_fmt_money(r['tips'])} tips"
                f"{tail}"
            )
        lines.append(
            f"Total {total_hours:.1f}h, {_fmt_money(total_tips)} tips"
        )
        gross = summary.get("gross_cents", 0)
        if total_hours > 0 and gross:
            lines.append(
                f"Sales per labor hour: {_fmt_money(int(gross / total_hours))}"
            )
        if errors:
            lines.append(f"({errors} employee lookup(s) failed — numbers are a floor.)")
        return "\n".join(lines)

    # ----------------------------------------------------------- low stock -- #

    def _low_items(self, client: ClientAdapter, threshold: int) -> list[dict]:
        """Items at or below their alert threshold.

        Prefers the first-class low-stock filter (April 2026: `itemStock.
        stockAlertThreshold` plus `GET /items?filter=lowStock=true`, North
        America only) and falls back to reading items and filtering locally
        where that isn't available.
        """
        if client.has("low_stock_items"):
            raw = _rows(client.call("low_stock_items"))
            fallback = False
        else:
            raw = _rows(client.call("items"))
            fallback = True

        out: list[dict] = []
        for it in raw:
            if _is_deleted(it) or bool(it.get("hidden")):
                continue
            stock = it.get("itemStock")
            qty = None
            limit = None
            if isinstance(stock, dict):
                qty = _first(stock, "quantity", "stockCount", "count")
                limit = _first(stock, "stockAlertThreshold", "stock_alert_threshold")
            if qty is None:
                qty = _first(it, "stockCount", "quantity")
            if qty is None:
                continue
            try:
                qty_n = float(qty)
            except (TypeError, ValueError):
                continue
            try:
                limit_n = float(limit) if limit is not None else float(threshold)
            except (TypeError, ValueError):
                limit_n = float(threshold)
            if fallback and qty_n > limit_n:
                continue
            out.append({
                "id": str(it.get("id") or it.get("name") or ""),
                "name": str(it.get("name") or "(unnamed)"),
                "qty": qty_n,
                "threshold": limit_n,
            })
        out.sort(key=lambda r: (r["qty"], r["name"]))
        return out

    async def low_stock_report(self, ctx: Context, client: ClientAdapter,
                               cfg: dict) -> str:
        items = await ctx.tasks.run_sync(
            self._low_items, client, cfg["low_stock_threshold"]
        )
        if not items:
            return "Nothing is low on stock right now."
        lines = ["Running low at Billy's:"]
        for it in items[:20]:
            qty = int(it["qty"]) if float(it["qty"]).is_integer() else it["qty"]
            lines.append(f"  • {it['name']} — {qty} left")
        if len(items) > 20:
            lines.append(f"  …and {len(items) - 20} more")
        return "\n".join(lines)

    async def low_stock_sweep(self, ctx: Context) -> None:
        """Scheduled job: alert on newly-low items, debounced per item.

        Best-effort by contract — any failure is logged and swallowed so the
        scheduler loop is never affected.
        """
        try:
            cfg = self._cfg(ctx)
            if not cfg["enabled"] or not cfg["merchant_id"]:
                return
            chat = getattr(getattr(ctx.config, "imessage", None), "chat_identifier", "")
            if not chat:
                return
            client = self._client(cfg)
            items = await ctx.tasks.run_sync(
                self._low_items, client, cfg["low_stock_threshold"]
            )

            state = _load_state(STATE_LOWSTOCK)
            seen = state.get("items")
            if not isinstance(seen, dict):
                seen = {}
            now = time.time()
            cooldown = float(cfg["low_stock_cooldown_hours"]) * 3600.0

            current_ids = {it["id"] for it in items}
            # An item that climbed back above its threshold forgets its
            # cooldown, so the NEXT time it dips it alerts immediately.
            seen = {k: v for k, v in seen.items() if k in current_ids}

            fresh = []
            for it in items:
                prev = seen.get(it["id"]) or {}
                last = prev.get("ts")
                try:
                    last = float(last)
                except (TypeError, ValueError):
                    last = None
                if last is not None and (now - last) < cooldown:
                    continue  # already nagged about this one recently
                fresh.append(it)
                seen[it["id"]] = {"ts": now, "qty": it["qty"], "name": it["name"]}

            if not fresh:
                # Still persist, so items that recovered lose their cooldown.
                _save_state(STATE_LOWSTOCK, {"items": seen, "checked": now})
                return

            lines = ["🧺 Low stock at Billy's:"]
            for it in fresh[:20]:
                qty = int(it["qty"]) if float(it["qty"]).is_integer() else it["qty"]
                lines.append(f"  • {it['name']} — {qty} left")
            if len(fresh) > 20:
                lines.append(f"  …and {len(fresh) - 20} more")
            # Notify FIRST, record SECOND: a send that fails must be retried on
            # the next sweep, not silently marked as delivered.
            await ctx.notify(chat, Reply(text="\n".join(lines)))
            _save_state(STATE_LOWSTOCK, {"items": seen, "checked": now})
        except ClientUnavailable as e:
            _log.warning("billys low-stock sweep skipped: %s", e)
        except Exception:  # noqa: BLE001 — a job body never crashes the loop
            _log.exception("billys low-stock sweep failed")

    # ----------------------------------------------------- nightly summary -- #

    async def nightly_summary(self, ctx: Context) -> None:
        """Scheduled job: the day's numbers, once, at the configured hour.

        Reports the business day CURRENTLY IN PROGRESS, which is the right
        answer at both ends: at 11pm that's today, and at 3am (with a 4am day
        start) that's yesterday's still-open day. Debounced on the business
        date through atomic state in DATA/, so a restart at the summary hour
        can't send it twice.
        """
        try:
            cfg = self._cfg(ctx)
            if not cfg["enabled"] or not cfg["merchant_id"]:
                return
            chat = getattr(getattr(ctx.config, "imessage", None), "chat_identifier", "")
            if not chat:
                return
            tz = _tz(cfg["timezone"])
            now = _now_ms()
            date = _business_date(now, tz, cfg["day_start_hour"])
            key = date.isoformat()

            state = _load_state(STATE_SUMMARY)
            if state.get("last_date") == key:
                return  # already sent for this business day

            start, end = _day_window(date, tz, cfg["day_start_hour"])
            end = min(end, now)
            prev = date - _dt.timedelta(days=7)
            p_start, p_end = _day_window(prev, tz, cfg["day_start_hour"])

            client = self._client(cfg)
            plan = {
                "label": _label_for(date), "start": start, "end": end,
                "partial": False,
                "compare": {"label": f"last {date.strftime('%a')}",
                            "start": p_start, "end": p_end},
            }
            text = await self.sales_report(ctx, client, cfg, plan)
            await ctx.notify(chat, Reply(text=text))
            _save_state(STATE_SUMMARY, {"last_date": key, "last_ts": time.time()})
        except ClientUnavailable as e:
            _log.warning("billys nightly summary skipped: %s", e)
        except Exception:  # noqa: BLE001 — a job body never crashes the loop
            _log.exception("billys nightly summary failed")

    # -------------------------------------------------------------- handle -- #

    async def handle(self, msg: Message, params: dict, ctx: Context) -> Reply:
        try:
            cfg = self._cfg(ctx)
            if not cfg["enabled"]:
                return Reply(text=_DISABLED_MSG)
            if not cfg["merchant_id"]:
                return Reply(text=(
                    "Billy's Corner is armed but has no merchant id. Add "
                    "\"merchant_id\" to the \"billys\" block in config.json "
                    "(it's the mId in the Clover Dashboard URL)."
                ))

            text = (params.get("query") or params.get("command") or msg.text or "")
            tz = _tz(cfg["timezone"])
            plan = parse_question(text, tz, cfg["day_start_hour"], _now_ms())

            try:
                client = self._client(cfg)
            except ClientUnavailable as e:
                return Reply(text=f"Clover isn't wired up yet: {e}")

            if plan["mode"] == "lowstock":
                return Reply(text=await self.low_stock_report(ctx, client, cfg))
            if plan["mode"] == "labor":
                return Reply(text=await self.labor_report(ctx, client, cfg, plan))
            if plan["mode"] == "items":
                return Reply(text=await self.items_report(ctx, client, cfg, plan))
            return Reply(text=await self.sales_report(ctx, client, cfg, plan))
        except ClientUnavailable as e:
            return Reply(text=f"Clover isn't wired up yet: {e}")
        except Exception as e:  # noqa: BLE001 — never raise into the dispatcher
            _log.exception("billys handler failed")
            return Reply(text=f"Sorry, the Billy's Corner handler hit a snag: {e}")
