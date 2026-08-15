"""Commerce Phase-0 foundation — helper library (NOT a Plugin).

Everything here is read-only / non-mutating in Phase 0. It provides three
pieces the Ledger digest (and every later phase) builds on:

1. ``GraphQLClient`` — a thin Shopify **Admin GraphQL** wrapper. GraphQL only
   (REST is legacy, maintenance-mode since Oct 2024 and mandatory-GraphQL for
   new apps since Apr 2025 — brief §3.1). It is version-pinned to
   ``API_VERSION``, tracks per-request cost by reading
   ``extensions.cost.throttleStatus`` (brief §3.3) and backs off *before* it
   would 429. Credentials come from config extras / env / the macOS Keychain
   like the rest of Ymir — never hard-coded. With no credentials, every method
   returns a clear "not configured" sentinel and NEVER crashes.

   The HTTP transport is INJECTABLE (``transport=...``): the default is a
   stdlib-urllib POST, but tests pass a fake so no real network call is ever
   made. The client's only egress is that transport seam.

2. ``AuditStore`` — an append-only SQLite log in ``DATA/`` with columns
   ``(ts, agent, action, args_json, before_json, after_json, result)``. Phase 0
   only ever logs reads, but the write API is built now for later phases
   (brief §4: "append-only audit log of every mutation with before/after
   state"). Exposes ``append`` + ``read`` only — no update, no delete.

3. ``format_approval_card`` — a PURE function that renders the exact iMessage
   text a later phase will send for owner approval. Per brief §4 it always
   surfaces the anti-social-engineering fields: action, $ amount, reversibility,
   who requested it, and the agent's recommendation. Phase 0 never sends it.

Plus ``format_ledger_digest`` — the plain-text Ledger brief formatter.

No secret is ever logged. All blocking work in the plugin goes through
``ctx.tasks.run_sync``; the functions here are sync and side-effect-light.
"""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

from .. import log
from ..config import DATA

_log = log.get("plugins.commerce_core")

# Pinned Admin API version — re-validate all operations on a quarterly bump
# (brief §3.6). GraphQL only; there is deliberately no REST path here.
API_VERSION = "2025-07"

_HTTP_TIMEOUT = 30

# Standard-tier throttle math (brief §3.3): 1,000-point bucket, ~100 pts/s
# restore. We back off when the remaining budget can't cover the next request.
_SAFETY_FLOOR = 50.0  # keep at least this much budget in reserve

_AUDIT_DB = DATA / "commerce_audit.sqlite3"


# --------------------------------------------------------------------------- #
# not-configured sentinel
# --------------------------------------------------------------------------- #

_NOT_CONFIGURED_REASON = (
    "Shopify commerce isn't configured. Add a least-privilege custom-app "
    "Admin API token (scopes: read_products, read_orders, read_reports) and "
    "your shop domain — put them in config.json's \"commerce\" block "
    "(shop_domain) plus the SHOPIFY_ADMIN_TOKEN env var or the "
    "ymir-shopify-token Keychain item."
)


def _not_configured() -> dict:
    """The sentinel every client method returns when creds are missing."""
    return {"error": "not_configured", "message": _NOT_CONFIGURED_REASON}


def is_not_configured(result: Any) -> bool:
    """True iff ``result`` is a not-configured sentinel from this module."""
    return isinstance(result, dict) and result.get("error") == "not_configured"


# --------------------------------------------------------------------------- #
# credential resolution (config extras → env → Keychain — never hard-coded)
# --------------------------------------------------------------------------- #

def _keychain(service: str, account: str = "ymir") -> str:
    """Read a secret from the macOS Keychain, or '' — mirrors config._keychain_secret."""
    import subprocess
    try:
        r = subprocess.run(
            ["security", "find-generic-password", "-s", service, "-a", account, "-w"],
            capture_output=True, text=True, timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return r.stdout.strip() if r.returncode == 0 else ""


def resolve_credentials(creds: dict | None = None) -> tuple[str, str]:
    """Resolve (shop_domain, token) from, in order: the passed config block,
    environment variables, then the macOS Keychain. Returns ('', '') when
    nothing is configured. Never raises; never logs the token."""
    creds = creds or {}
    domain = (
        str(creds.get("shop_domain") or creds.get("store") or "").strip()
        or os.environ.get("SHOPIFY_STORE", "").strip()
    )
    token = (
        str(creds.get("token") or "").strip()
        or os.environ.get("SHOPIFY_ADMIN_TOKEN", "").strip()
        or _keychain("ymir-shopify-token")
    )
    return domain, token


def _normalise_domain(domain: str) -> str:
    """Coerce a handle / bare name / URL to the *.myshopify.com host."""
    domain = (domain or "").strip()
    if not domain:
        return ""
    if "://" in domain:
        domain = urllib.parse.urlsplit(domain).netloc or domain.split("://", 1)[1]
    domain = domain.strip("/")
    if domain and "." not in domain:
        domain = f"{domain}.myshopify.com"
    return domain


# --------------------------------------------------------------------------- #
# cost / throttle parsing + backoff
# --------------------------------------------------------------------------- #

def parse_cost(envelope: dict | None) -> dict:
    """Pull the cost/throttle numbers out of a GraphQL response envelope.

    Reads ``extensions.cost`` (incl. ``throttleStatus``) per brief §3.3.
    Missing keys degrade to None — never raises.
    """
    ext = (envelope or {}).get("extensions") or {}
    cost = ext.get("cost") or {}
    throttle = cost.get("throttleStatus") or {}
    return {
        "requested_query_cost": cost.get("requestedQueryCost"),
        "actual_query_cost": cost.get("actualQueryCost"),
        "maximum_available": throttle.get("maximumAvailable"),
        "currently_available": throttle.get("currentlyAvailable"),
        "restore_rate": throttle.get("restoreRate"),
    }


def backoff_seconds(cost: dict | None) -> float:
    """Seconds to wait before the NEXT request given the last cost reading.

    If the remaining budget can't cover the next expected request (plus a
    safety floor), wait long enough for the bucket to restore that deficit.
    Returns 0.0 when the budget is healthy. Defensive against missing numbers.
    """
    if not cost:
        return 0.0
    available = cost.get("currently_available")
    restore = cost.get("restore_rate")
    if available is None or restore in (None, 0):
        return 0.0
    # Expect the next request to cost about as much as the last one asked for.
    expected = cost.get("requested_query_cost") or cost.get("actual_query_cost") or 0
    needed = float(expected) + _SAFETY_FLOOR
    deficit = needed - float(available)
    if deficit <= 0:
        return 0.0
    return round(deficit / float(restore), 3)


# --------------------------------------------------------------------------- #
# GraphQL client (Admin API, version-pinned, injectable transport)
# --------------------------------------------------------------------------- #

def _default_transport(url: str, headers: dict, body: bytes) -> dict:
    """Real stdlib POST. Only reached when no transport is injected AND
    credentials exist. Tests inject a fake so this never runs offline."""
    req = urllib.request.Request(url, data=body, method="POST", headers=headers)
    with urllib.request.urlopen(req, timeout=_HTTP_TIMEOUT) as r:  # noqa: S310
        raw = r.read().decode("utf-8")
    return json.loads(raw) if raw else {}


class GraphQLClient:
    """Thin Shopify Admin **GraphQL** client (sync — callers wrap in run_sync).

    Version-pinned to ``API_VERSION``. Tracks cost via
    ``extensions.cost.throttleStatus`` and backs off before it would throttle.
    The transport is injectable so it is 100% testable offline; the real one
    is only ever built when credentials resolve.
    """

    def __init__(
        self,
        shop_domain: str | None = None,
        token: str | None = None,
        *,
        transport: Callable[[str, dict, bytes], dict] | None = None,
        sleep: Callable[[float], None] | None = None,
    ):
        # When neither is passed, fall back to env/Keychain resolution.
        if shop_domain is None and token is None:
            shop_domain, token = resolve_credentials()
        self.shop_domain = _normalise_domain(shop_domain or "")
        self._token = (token or "").strip()
        self._transport = transport or _default_transport
        self._sleep = sleep or time.sleep
        self.last_cost: dict | None = None

    @property
    def configured(self) -> bool:
        return bool(self.shop_domain and self._token)

    def _endpoint(self) -> str:
        return f"https://{self.shop_domain}/admin/api/{API_VERSION}/graphql.json"

    def query(self, query: str, variables: dict | None = None) -> dict:
        """Execute a GraphQL operation. Returns the parsed envelope, or a
        not-configured sentinel when creds are missing. Never raises out —
        transport/parse errors come back as an {"error": ...} dict."""
        if not self.configured:
            return _not_configured()

        # Back off BEFORE issuing if the last reading says the budget is thin
        # (brief §3.3: back off pre-429). The hook is injectable for tests.
        wait = backoff_seconds(self.last_cost)
        if wait > 0:
            _log.info("commerce: throttle backoff %ss", wait)
            self._sleep(wait)

        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-Shopify-Access-Token": self._token,  # never logged
        }
        payload = {"query": query}
        if variables:
            payload["variables"] = variables
        body = json.dumps(payload).encode("utf-8")

        try:
            envelope = self._transport(self._endpoint(), headers, body)
        except Exception as e:  # noqa: BLE001 — surface as data, never crash
            _log.info("commerce: transport error: %s", e)
            return {"error": "transport", "message": str(e)}

        if not isinstance(envelope, dict):
            return {"error": "bad_response", "message": "non-dict GraphQL response"}

        self.last_cost = parse_cost(envelope)
        return envelope

    # -- convenience READS (Phase 0) -------------------------------------- #
    # Each returns a small, already-shaped dict for the digest, or the
    # not-configured sentinel. All read-only — no mutations anywhere.

    def shop_info(self) -> dict:
        env = self.query("{ shop { name currencyCode myshopifyDomain } }")
        if is_not_configured(env):
            return env
        shop = (((env or {}).get("data") or {}).get("shop")) or {}
        return {
            "name": shop.get("name"),
            "currencyCode": shop.get("currencyCode"),
            "domain": shop.get("myshopifyDomain"),
        }

    def orders_summary(self, days: int = 30) -> dict:
        q = (
            "query($q: String!) { orders(first: 100, query: $q) { edges { node {"
            " name displayFinancialStatus"
            " totalPriceSet { shopMoney { amount currencyCode } } } } } }"
        )
        since = time.strftime(
            "%Y-%m-%d", time.gmtime(time.time() - max(1, int(days)) * 86400)
        )
        env = self.query(q, {"q": f"created_at:>={since}"})
        if is_not_configured(env):
            return env
        edges = (((env.get("data") or {}).get("orders") or {}).get("edges")) or []
        revenue = 0.0
        currency = None
        for e in edges:
            node = e.get("node") or {}
            money = ((node.get("totalPriceSet") or {}).get("shopMoney")) or {}
            try:
                revenue += float(money.get("amount") or 0)
            except (TypeError, ValueError):
                pass
            currency = currency or money.get("currencyCode")
        return {"orders": len(edges), "revenue": round(revenue, 2),
                "currency": currency}

    def inventory_levels(self) -> dict:
        q = (
            "{ productVariants(first: 100) { edges { node {"
            " sku inventoryQuantity product { title } } } } }"
        )
        env = self.query(q)
        if is_not_configured(env):
            return env
        edges = (((env.get("data") or {}).get("productVariants") or {}).get("edges")) or []
        low: list[dict] = []
        count = 0
        for e in edges:
            node = e.get("node") or {}
            count += 1
            qty = node.get("inventoryQuantity")
            if isinstance(qty, (int, float)) and qty <= 5:
                low.append({"sku": node.get("sku") or "(no sku)",
                            "title": ((node.get("product") or {}).get("title")) or "",
                            "available": qty})
        return {"variants": count, "low_stock": low}

    def analytics_summary(self, days: int = 30) -> dict:
        # ShopifyQL (shopifyqlQuery) needs read_reports + Level-2
        # protected-customer-data access (brief §1). Phase 0 keeps this as a
        # labelled placeholder so the digest degrades gracefully until the
        # owner provisions the scope.
        if not self.configured:
            return _not_configured()
        return {"note": "ShopifyQL analytics needs read_reports scope "
                        "(+ Level-2 customer-data access)."}


# --------------------------------------------------------------------------- #
# append-only audit store
# --------------------------------------------------------------------------- #

class AuditStore:
    """Append-only SQLite action log. Phase 0 logs reads; later phases log
    every mutation with before/after state (brief §4). No update/delete API."""

    def __init__(self, path: Path | str | None = None):
        self.path = Path(path) if path is not None else _AUDIT_DB
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self):
        """A closing() context manager over a fresh connection. `with
        sqlite3.connect(...) as c` only commits/rolls back — it does NOT close,
        so each call leaked a handle. contextlib.closing guarantees the close."""
        conn = sqlite3.connect(str(self.path))
        conn.row_factory = sqlite3.Row
        return contextlib.closing(conn)

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS audit ("
                " id INTEGER PRIMARY KEY AUTOINCREMENT,"
                " ts TEXT NOT NULL,"
                " agent TEXT NOT NULL,"
                " action TEXT NOT NULL,"
                " args_json TEXT,"
                " before_json TEXT,"
                " after_json TEXT,"
                " result TEXT )"
            )
            conn.commit()

    @staticmethod
    def _dump(value: Any) -> str | None:
        if value is None:
            return None
        try:
            return json.dumps(value, default=str, sort_keys=True)
        except (TypeError, ValueError):
            return json.dumps(str(value))

    def append(
        self,
        *,
        agent: str,
        action: str,
        args: Any = None,
        before: Any = None,
        after: Any = None,
        result: str = "",
    ) -> int:
        """Append one immutable row; returns its rowid. Each append commits
        (atomic + durable) so a crash/restart never loses a logged action."""
        ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        with self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO audit (ts, agent, action, args_json, before_json,"
                " after_json, result) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (ts, str(agent), str(action), self._dump(args),
                 self._dump(before), self._dump(after), str(result)),
            )
            conn.commit()
            return int(cur.lastrowid)

    def read(self, *, agent: str | None = None, limit: int = 100) -> list[dict]:
        """Read back rows, newest first. Optional filter by agent."""
        sql = "SELECT * FROM audit"
        params: list[Any] = []
        if agent is not None:
            sql += " WHERE agent = ?"
            params.append(agent)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(int(limit))
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]


# --------------------------------------------------------------------------- #
# approval-card formatter (PURE — never sends anything in Phase 0)
# --------------------------------------------------------------------------- #

_UNKNOWN = "unknown"


def format_approval_card(
    action: str = "",
    amount: str | None = None,
    reversibility: str | None = None,
    requested_by: str | None = None,
    recommendation: str | None = None,
) -> str:
    """Render the owner-approval iMessage card. PURE (deterministic, no I/O).

    Per brief §4 the card ALWAYS surfaces the anti-social-engineering fields so
    provenance is visible before the owner taps yes: action, $ amount,
    reversibility, who requested it, and the agent's recommendation. Later
    phases send this text; Phase 0 only formats it.
    """
    def _v(x: str | None) -> str:
        x = (x or "").strip()
        return x or _UNKNOWN

    lines = [
        "⚠ APPROVAL NEEDED",
        f"Action: {_v(action)}",
        f"Amount: {_v(amount)}",
        f"Reversibility: {_v(reversibility)}",
        f"Requested by: {_v(requested_by)}",
        f"Recommendation: {_v(recommendation)}",
        "Reply YES to approve, NO to cancel.",
    ]
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# ledger digest formatter (plain-text iMessage brief)
# --------------------------------------------------------------------------- #

def _money(v: Any, currency: str | None = None) -> str:
    try:
        s = f"{float(v):,.2f}"
    except (TypeError, ValueError):
        return str(v)
    return f"{s} {currency}" if currency else s


def format_ledger_digest(
    shop: Any,
    orders: Any,
    inventory: Any,
    analytics: Any,
    days: int = 30,
) -> str:
    """Fuse the read summaries into ONE tight plain-text iMessage brief.

    Tolerates not-configured sentinels for any source (renders a sane line
    instead of blowing up). No markdown — this goes to a phone.
    """
    lines: list[str] = []

    name = None
    if isinstance(shop, dict) and not is_not_configured(shop):
        name = shop.get("name")
    header = f"Commerce Ledger — {name}" if name else "Commerce Ledger"
    lines.append(header)

    # Orders / revenue
    if isinstance(orders, dict) and not is_not_configured(orders):
        n = orders.get("orders", 0)
        rev = _money(orders.get("revenue", 0), orders.get("currency"))
        lines.append(f"Last {days}d: {n} orders, {rev} revenue.")
    else:
        lines.append(f"Last {days}d: orders unavailable.")

    # Inventory / low stock
    if isinstance(inventory, dict) and not is_not_configured(inventory):
        variants = inventory.get("variants", 0)
        low = inventory.get("low_stock") or []
        lines.append(f"Inventory: {variants} variants tracked.")
        if low:
            lines.append("Low stock:")
            for item in low[:10]:
                lines.append(
                    f"- {item.get('sku', '?')}: {item.get('available')} left"
                )
    else:
        lines.append("Inventory: unavailable.")

    # Analytics note (ShopifyQL gated on read_reports)
    if isinstance(analytics, dict) and not is_not_configured(analytics):
        note = analytics.get("note")
        if note:
            lines.append(f"Analytics: {note}")

    return "\n".join(lines)
