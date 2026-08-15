"""Clover Platform API client (Billy's Corner) — stdlib, sync, offline-testable.

Auth is a merchant-generated API token from the live Dashboard (Settings →
Business Operations → API tokens): persistent, merchant-scoped, Bearer header,
no OAuth. The token comes from a config block, the environment, or the macOS
Keychain — never a literal in this file, and never a log line (see ``_Redactor``
and ``CloverError``, which scrub every message they carry).

The API's sharp edges are handled STRUCTURALLY here, not by convention:

* **90-day silent truncation.** Time filters return at most 90 days and the
  server *adjusts the window instead of erroring*. Every ranged read goes
  through :func:`chunk_range`, so a caller asking for a year gets a year.
* **User-Agent** is mandatory (Apr 2026). It is welded into ``_headers`` —
  there is no request path that can omit it.
* **429 / rate limits.** ``_request`` honours ``Retry-After`` and escalates
  exponentially for a bounded number of attempts, then raises.
* **Pagination.** ``_paginate`` follows ``limit``/``offset`` to exhaustion with
  the 1000 hard max enforced. Nested collections *cannot* paginate and silently
  cap at 100, so an order whose expanded ``lineItems`` hits that cap is
  re-fetched from the paginated sub-resource.
* **Expand quirks.** Max three expansions, two levels deep. Order-level
  discounts do not exist under ``/line_items``; asking for them there raises
  with the correct call to make instead of returning quietly wrong totals.
* **Time and money.** Timestamps are epoch MILLISECONDS UTC; money is integer
  CENTS. The business-day helper demands the merchant timezone explicitly so a
  daily total can never silently use the machine's zone.
* **Soft deletes.** Records keep ``deletedTime`` and still ship in responses;
  they are dropped unless ``include_deleted=True``.

There is no Reporting API (totals are derived), no refund processing, and no
webhooks (poll instead). The HTTP transport is injectable, so the tests never
touch the network.
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Iterable, Sequence
from zoneinfo import ZoneInfo

from . import log

_log = log.get("cloverapi")

BASE_PRODUCTION = "https://api.clover.com"
BASE_SANDBOX = "https://apisandbox.dev.clover.com"

#: Mandatory since April 2026 on every Clover surface. Set in exactly one place.
USER_AGENT = "Ymir/1.0 (+https://github.com/alikhxn5/ymir; BillysCorner-POS)"

DAY_MS = 86_400_000
MAX_WINDOW_MS = 90 * DAY_MS      # gotcha #1: the silent-truncation ceiling
PAGE_MAX = 1000                  # gotcha #4: hard server max for `limit`
PAGE_DEFAULT = 100
NESTED_CAP = 100                 # nested collections silently stop here
MAX_EXPANDS = 3                  # gotcha #5
MAX_EXPAND_DEPTH = 2
TIME_FIELDS = ("createdTime", "clientCreatedTime", "modifiedTime")
#: The shifts endpoint has its own snake_case filter contract. It does not
#: expose the generic createdTime fields used by orders and payments.
SHIFT_TIME_FIELDS = (
    "in_time", "out_time", "in_and_override_time",
    "out_and_override_time", "override_in_time",
)
#: Expansions that only resolve on the ORDER resource, never under /line_items.
ORDER_LEVEL_EXPANDS = frozenset({"discounts", "payments", "refunds", "credits"})

_TIMEOUT = 30
_MAX_PAGES = 10_000              # runaway-pagination guard
_EPOCH = _dt.datetime(1970, 1, 1, tzinfo=_dt.timezone.utc)

__all__ = [
    "CloverClient", "CloverError", "CloverAuthError", "CloverExpandError",
    "CloverHTTPError", "CloverNotConfigured", "CloverRateLimitError",
    "business_day_bounds", "chunk_range", "format_cents", "from_epoch_ms",
    "parse_money", "resolve_credentials", "sum_cents", "to_epoch_ms",
]


# --------------------------------------------------------------------------- #
# secret redaction — a leaked token is full read access to the business
# --------------------------------------------------------------------------- #

class _Redactor:
    """Exact-match scrubber for every secret this process has ever held."""

    def __init__(self) -> None:
        self._secrets: set[str] = set()

    def add(self, secret: str | None) -> None:
        secret = (secret or "").strip()
        if len(secret) >= 8:        # too short to be a token; too risky to mask
            self._secrets.add(secret)

    def scrub(self, text: Any) -> str:
        out = str(text)
        for s in self._secrets:
            out = out.replace(s, "[redacted]")
        return log.scrub(out)       # + repo-wide token-shaped-run redaction

    def __call__(self, text: Any) -> str:
        return self.scrub(text)


REDACT = _Redactor()


class CloverError(RuntimeError):
    """Base error. Scrubs secrets out of its own message, always."""

    def __init__(self, *args: Any):
        super().__init__(*(REDACT.scrub(a) for a in args))

    def __str__(self) -> str:  # belt and braces for subclasses/args mutation
        return REDACT.scrub(super().__str__())


class CloverNotConfigured(CloverError):
    """No merchant id / token resolvable."""


class CloverAuthError(CloverError):
    """401/403 — token missing the role, revoked, or 2FA not on the account."""


class CloverHTTPError(CloverError):
    """Non-retryable (or retry-exhausted) HTTP failure."""


class CloverRateLimitError(CloverError):
    """429 persisted past the retry budget."""


class CloverExpandError(CloverError, ValueError):
    """An expand that the API would silently answer wrong."""


# --------------------------------------------------------------------------- #
# credentials — config block → env → Keychain. Never a literal, never logged.
# --------------------------------------------------------------------------- #

def _keychain(service: str, account: str = "ymir") -> str:
    try:
        r = subprocess.run(
            ["security", "find-generic-password", "-s", service, "-a", account, "-w"],
            capture_output=True, text=True, timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return r.stdout.strip() if r.returncode == 0 else ""


def base_url_for(block: dict | None = None) -> str:
    """Production unless the config block / CLOVER_ENV says sandbox."""
    block = block or {}
    env = str(block.get("environment") or os.environ.get("CLOVER_ENV", "") or "production").strip().lower()
    base = BASE_SANDBOX if env.startswith("sandbox") else BASE_PRODUCTION
    return str(block.get("base_url") or base).rstrip("/")


def resolve_credentials(block: dict | None = None) -> tuple[str, str, str]:
    """Return ``(merchant_id, token, base_url)``; empty strings when unset.

    Only reached when a credential is actually missing — passing both explicitly
    must not spawn the Keychain helper (it costs a subprocess and can prompt).
    """
    block = block or {}
    mid = str(block.get("merchant_id") or "").strip() or os.environ.get("CLOVER_MERCHANT_ID", "").strip()
    token = (
        str(block.get("token") or "").strip()
        or os.environ.get("CLOVER_API_TOKEN", "").strip()
        or _keychain("ymir-clover-token")
    )
    return mid, token, base_url_for(block)


# --------------------------------------------------------------------------- #
# time — epoch MILLISECONDS UTC, merchant timezone always explicit
# --------------------------------------------------------------------------- #

def to_epoch_ms(when: _dt.datetime) -> int:
    """Aware datetime → epoch ms (exact integer math). Naive input is refused:
    guessing the machine's zone is how daily totals go wrong."""
    if when.tzinfo is None or when.utcoffset() is None:
        raise ValueError("naive datetime — pass a timezone-aware value (merchant tz)")
    d = when - _EPOCH
    return d.days * DAY_MS + d.seconds * 1000 + d.microseconds // 1000


def from_epoch_ms(ms: int, tz: str) -> _dt.datetime:
    """Epoch ms → aware datetime in ``tz`` (IANA name, e.g. America/Chicago)."""
    return (_EPOCH + _dt.timedelta(milliseconds=int(ms))).astimezone(ZoneInfo(tz))


def business_day_bounds(day: _dt.date | str, tz: str) -> tuple[int, int]:
    """Inclusive ``(start_ms, end_ms)`` for one merchant-local business day.

    DST-correct: both ends are wall-clock midnight in ``tz``, so a spring-forward
    day is 23h and a fall-back day is 25h.
    """
    if isinstance(day, str):
        day = _dt.date.fromisoformat(day)
    zone = ZoneInfo(tz)
    start = _dt.datetime.combine(day, _dt.time.min, tzinfo=zone)
    nxt = _dt.datetime.combine(day + _dt.timedelta(days=1), _dt.time.min, tzinfo=zone)
    return to_epoch_ms(start), to_epoch_ms(nxt) - 1


def chunk_range(start_ms: int, end_ms: int, window_ms: int = MAX_WINDOW_MS) -> list[tuple[int, int]]:
    """Split an inclusive ms range into contiguous windows of ``window_ms`` or
    less. THE function that stops the 90-day silent truncation from returning
    quietly wrong numbers — windows are gapless, non-overlapping, and ordered.
    """
    start_ms, end_ms = int(start_ms), int(end_ms)
    if end_ms < start_ms:
        raise ValueError(f"end_ms {end_ms} precedes start_ms {start_ms}")
    if window_ms <= 0:
        raise ValueError("window_ms must be positive")
    out: list[tuple[int, int]] = []
    lo = start_ms
    while lo <= end_ms:
        hi = min(lo + window_ms - 1, end_ms)
        out.append((lo, hi))
        lo = hi + 1
    return out


# --------------------------------------------------------------------------- #
# money — integer cents everywhere, never a float
# --------------------------------------------------------------------------- #

def _check_cents(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"money must be integer cents, got {type(value).__name__}")
    return value


def format_cents(cents: int, currency: str = "$") -> str:
    """1234 → ``$12.34``; -5 → ``-$0.05``. Integer-only, no float rounding."""
    cents = _check_cents(cents)
    sign, v = ("-", -cents) if cents < 0 else ("", cents)
    return f"{sign}{currency}{v // 100:,}.{v % 100:02d}"


def parse_money(text: str | int) -> int:
    """``"12.34"`` → 1234, via Decimal. Half-up on a third decimal place."""
    if isinstance(text, int) and not isinstance(text, bool):
        return text
    try:
        d = Decimal(str(text).replace("$", "").replace(",", "").strip())
    except InvalidOperation:
        raise ValueError(f"not a money amount: {text!r}") from None
    return int((d * 100).quantize(Decimal("1"), rounding="ROUND_HALF_UP"))


def sum_cents(values: Iterable[Any]) -> int:
    """Total a column of integer cents, rejecting floats loudly."""
    return sum(_check_cents(v) for v in values)


# --------------------------------------------------------------------------- #
# expand validation (gotcha #5)
# --------------------------------------------------------------------------- #

def validate_expand(expands: Sequence[str], *, nested: bool = False) -> list[str]:
    """Enforce ≤3 expansions, ≤2 levels deep, and block order-level expansions
    on a nested (``/line_items``) endpoint where the API returns nothing."""
    exp = [str(e).strip() for e in expands if str(e).strip()]
    if len(exp) > MAX_EXPANDS:
        raise CloverExpandError(f"at most {MAX_EXPANDS} expansions, asked for {len(exp)}: {exp}")
    for e in exp:
        if e.count(".") + 1 > MAX_EXPAND_DEPTH:
            raise CloverExpandError(f"expand '{e}' is deeper than {MAX_EXPAND_DEPTH} levels")
        if nested and e.split(".")[0] in ORDER_LEVEL_EXPANDS:
            raise CloverExpandError(
                f"'{e}' is an order-level expansion and never appears under "
                f"/line_items. Use order_detail(order_id) — GET /orders/{{id}}"
                "?expand=lineItems&expand=discounts — or your totals will not "
                "match the receipt."
            )
    return exp


# --------------------------------------------------------------------------- #
# transport
# --------------------------------------------------------------------------- #

def _urllib_transport(method: str, url: str, headers: dict, body: bytes | None,
                      timeout: float = _TIMEOUT) -> tuple[int, dict, str]:
    """Real egress. Returns ``(status, lowercased_headers, text)``; HTTP error
    statuses come back as data so the retry logic owns the decision."""
    req = urllib.request.Request(url, data=body, method=method.upper(), headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310
            hdrs = {str(k).lower(): str(v) for k, v in dict(r.headers).items()}
            return int(getattr(r, "status", 200) or 200), hdrs, r.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        hdrs = {str(k).lower(): str(v) for k, v in dict(getattr(e, "headers", {}) or {}).items()}
        try:
            detail = e.read().decode("utf-8", errors="replace")[:500]
        except Exception:  # noqa: BLE001
            detail = ""
        return int(e.code), hdrs, detail
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise CloverHTTPError(f"clover transport error: {e}") from None


def _drop_deleted(rows: Iterable[dict], include_deleted: bool) -> list[dict]:
    """Gotcha #7: soft-deleted records still ship in responses."""
    rows = [r for r in rows if isinstance(r, dict)]
    return rows if include_deleted else [r for r in rows if not r.get("deletedTime")]


def _retry_after(headers: dict) -> float:
    try:
        return max(0.0, float(headers.get("retry-after") or 0))
    except (TypeError, ValueError):
        return 0.0


class CloverClient:
    """Read-oriented Clover client. Sync — plugins wrap calls in ``run_sync``."""

    def __init__(
        self,
        merchant_id: str | None = None,
        token: str | None = None,
        *,
        base_url: str | None = None,
        config: dict | None = None,
        transport: Callable[..., tuple[int, dict, str]] | None = None,
        sleep: Callable[[float], None] | None = None,
        page_size: int = PAGE_DEFAULT,
        max_retries: int = 5,
        backoff_base: float = 0.5,
        backoff_cap: float = 30.0,
    ):
        mid, tok = str(merchant_id or "").strip(), str(token or "").strip()
        if not (mid and tok):           # only then consult config/env/Keychain
            r_mid, r_token, _ = resolve_credentials(config)
            mid, tok = mid or r_mid, tok or r_token
        self.merchant_id, self._token = mid, tok
        REDACT.add(self._token)
        self.base_url = (base_url or base_url_for(config) or BASE_PRODUCTION).rstrip("/")
        self._transport = transport or _urllib_transport
        self._sleep = sleep or time.sleep
        self.page_size = max(1, min(int(page_size), PAGE_MAX))
        self.max_retries = max(0, int(max_retries))
        self.backoff_base = float(backoff_base)
        self.backoff_cap = float(backoff_cap)

    # -- plumbing ---------------------------------------------------------- #

    @property
    def configured(self) -> bool:
        return bool(self.merchant_id and self._token)

    def __repr__(self) -> str:  # never render the token
        return f"CloverClient(merchant_id={self.merchant_id!r}, base_url={self.base_url!r})"

    def _headers(self) -> dict:
        """The ONLY header factory — User-Agent cannot be forgotten."""
        return {
            "Authorization": f"Bearer {self._token}",
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
        }

    def _url(self, path: str, params: Sequence[tuple[str, Any]] | None = None) -> str:
        url = f"{self.base_url}/{path.lstrip('/')}"
        if params:
            url += "?" + urllib.parse.urlencode([(k, v) for k, v in params if v is not None])
        return url

    def _request(self, path: str, params: Sequence[tuple[str, Any]] | None = None) -> Any:
        """GET with mandatory headers, Retry-After + exponential backoff on 429
        and 5xx, and a clear exception when the retry budget is spent."""
        if not self.configured:
            raise CloverNotConfigured(
                "Clover isn't configured. Set the merchant id and an API token "
                "(Dashboard → Settings → Business Operations → API tokens) via "
                "the 'clover' config block, CLOVER_MERCHANT_ID/CLOVER_API_TOKEN, "
                "or the ymir-clover-token Keychain item."
            )
        url = self._url(path, params)
        for attempt in range(self.max_retries + 1):
            try:
                status, headers, text = self._transport("GET", url, self._headers(), None)
            except CloverError:
                raise                       # already scrubbed
            except Exception as e:          # noqa: BLE001 — scrub before it escapes
                raise CloverHTTPError(f"clover transport error on {path}: {e}") from None
            if status == 429 or 500 <= status < 600:
                if attempt >= self.max_retries:
                    err = CloverRateLimitError if status == 429 else CloverHTTPError
                    raise err(f"clover HTTP {status} on {path} after "
                              f"{self.max_retries + 1} attempts; giving up")
                delay = min(self.backoff_cap,
                            max(_retry_after(headers), self.backoff_base * (2 ** attempt)))
                _log.info("clover: HTTP %s on %s, backoff %.2fs (attempt %d)",
                          status, REDACT.scrub(path), delay, attempt + 1)
                self._sleep(delay)
                continue
            if status in (401, 403):
                raise CloverAuthError(
                    f"clover HTTP {status} on {path}: token rejected — needs an "
                    "Admin-role token with 2FA enabled on that account"
                )
            if status >= 400:
                raise CloverHTTPError(f"clover HTTP {status} on {path}: {text[:200]}")
            if not text:
                return {}
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                raise CloverHTTPError(f"clover returned non-JSON on {path}") from None
        raise CloverHTTPError(f"clover request to {path} exhausted retries")  # pragma: no cover

    def _paginate(self, path: str, params: Sequence[tuple[str, Any]] = (), *,
                  include_deleted: bool = False) -> list[dict]:
        """Follow ``limit``/``offset`` to exhaustion, respecting the 1000 max."""
        limit = min(self.page_size, PAGE_MAX)
        out: list[dict] = []
        offset = 0
        for _ in range(_MAX_PAGES):
            page = self._request(path, list(params) + [("limit", limit), ("offset", offset)])
            rows = page.get("elements") if isinstance(page, dict) else page
            rows = rows if isinstance(rows, list) else []
            out.extend(_drop_deleted(rows, include_deleted))
            if len(rows) < limit:
                return out
            offset += limit
        raise CloverHTTPError(f"pagination on {path} exceeded {_MAX_PAGES} pages")

    def _ranged(self, path: str, start_ms: int, end_ms: int, *, time_field: str,
                params: Sequence[tuple[str, Any]] = (),
                include_deleted: bool = False,
                allowed_time_fields: Sequence[str] = TIME_FIELDS) -> list[dict]:
        """Chunked ranged read — transparent to the caller (gotcha #1)."""
        if time_field not in allowed_time_fields:
            raise ValueError(
                f"time_field must be one of {tuple(allowed_time_fields)},"
                f" got {time_field!r}")
        seen: dict[Any, dict] = {}
        for i, (lo, hi) in enumerate(chunk_range(start_ms, end_ms)):
            window = [("filter", f"{time_field}>={lo}"), ("filter", f"{time_field}<={hi}")]
            for row in self._paginate(path, list(params) + window,
                                      include_deleted=include_deleted):
                seen[row.get("id") or f"_anon:{i}:{len(seen)}"] = row
        return list(seen.values())

    # -- reads -------------------------------------------------------------- #

    def merchant_info(self) -> dict:
        return self._request(f"/v3/merchants/{self.merchant_id}")

    def orders_in_range(self, start_ms: int, end_ms: int, *, include_deleted: bool = False,
                        with_line_items: bool = True,
                        time_field: str = "createdTime") -> list[dict]:
        """Orders over any span, with line items. Chunked to ≤90-day windows and
        paginated; any order whose nested lineItems hit the 100 cap is re-fetched
        from the paginated sub-resource so nothing is silently missing."""
        params = [("expand", "lineItems")] if with_line_items else []
        orders = self._ranged(f"/v3/merchants/{self.merchant_id}/orders", start_ms, end_ms,
                              time_field=time_field, params=params,
                              include_deleted=include_deleted)
        if with_line_items:
            for order in orders:
                rows = (order.get("lineItems") or {}).get("elements") or []
                if len(rows) >= NESTED_CAP and order.get("id"):
                    rows = self.order_line_items(order["id"], include_deleted=include_deleted)
                else:
                    rows = _drop_deleted(rows, include_deleted)
                order["lineItems"] = {"elements": rows}
        return orders

    def order_detail(self, order_id: str, *, include_deleted: bool = False) -> dict:
        """One order with the expansions that make totals match the receipt.
        Order-level discounts live HERE, not under /line_items."""
        exp = validate_expand(["lineItems", "discounts", "payments"])
        order = self._request(f"/v3/merchants/{self.merchant_id}/orders/{order_id}",
                              [("expand", e) for e in exp])
        rows = (order.get("lineItems") or {}).get("elements") or []
        if len(rows) >= NESTED_CAP:
            rows = self.order_line_items(order_id, include_deleted=include_deleted)
        order["lineItems"] = {"elements": _drop_deleted(rows, include_deleted)}
        return order

    def order_line_items(self, order_id: str, *, include_deleted: bool = False,
                         expand: Sequence[str] = ()) -> list[dict]:
        """The paginated line-item sub-resource (the fix for the nested-100 cap).
        Order-level expansions are rejected here — see :func:`validate_expand`."""
        exp = validate_expand(expand, nested=True)
        return self._paginate(f"/v3/merchants/{self.merchant_id}/orders/{order_id}/line_items",
                              [("expand", e) for e in exp], include_deleted=include_deleted)

    def payments_in_range(self, start_ms: int, end_ms: int, *, include_deleted: bool = False,
                          time_field: str = "createdTime") -> list[dict]:
        return self._ranged(f"/v3/merchants/{self.merchant_id}/payments", start_ms, end_ms,
                            time_field=time_field, include_deleted=include_deleted)

    def items(self, *, include_deleted: bool = False, expand: Sequence[str] = ()) -> list[dict]:
        exp = validate_expand(expand)
        return self._paginate(f"/v3/merchants/{self.merchant_id}/items",
                              [("expand", e) for e in exp], include_deleted=include_deleted)

    def low_stock_items(self, *, include_deleted: bool = False) -> list[dict]:
        """First-class since Apr 2026 (North America): filter=lowStock=true,
        driven by each item's stockAlertThreshold."""
        return self._paginate(f"/v3/merchants/{self.merchant_id}/items",
                              [("filter", "lowStock=true"), ("expand", "itemStock")],
                              include_deleted=include_deleted)

    def employees(self, *, include_deleted: bool = False) -> list[dict]:
        return self._paginate(f"/v3/merchants/{self.merchant_id}/employees",
                              include_deleted=include_deleted)

    def shifts_in_range(self, start_ms: int, end_ms: int, *, include_deleted: bool = False,
                        time_field: str = "in_time") -> list[dict]:
        return self._ranged(f"/v3/merchants/{self.merchant_id}/shifts", start_ms, end_ms,
                            time_field=time_field, include_deleted=include_deleted,
                            allowed_time_fields=SHIFT_TIME_FIELDS)
