"""Shopify plugin — Admin REST reads and approval-gated writes.
Ported from jarvis.shopify_api + jarvis.handlers.biz (reads) +
jarvis.handlers.shopify_ops (writes).

Intents:
  "shopify"        — READS: shop info, products, sales summary, inventory.
  "shopify_write"  — MUTATIONS via a small explicit grammar (the brain's
                     deterministic "shop:" gate routes here with
                     params={"command": ...}):

        price <variant_id_or_sku> <amount>   update a variant's price
        inventory <sku> <qty>                set a variant's available stock
        draft <title> <price>                create a DRAFT product (never live)

EVERY mutation is gated behind ctx.approvals.ask — the user is texted the
exact change and must reply YES; NO / silence / timeout fail safe to "do
nothing". Writes additionally require an explicit "enabled": true arming
flag in the config block (a configured token alone is NOT enough).

Credentials come from config.json extras:

    "shopify": {"store": "my-shop.myshopify.com", "token": "shpat_...",
                "enabled": false}

(SHOPIFY_STORE / SHOPIFY_ADMIN_TOKEN environment variables are a fallback.)
The token is never logged or echoed. All blocking HTTP goes through
ctx.tasks.run_sync. The handler never raises out to the dispatcher.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from .. import log
from ..events import Message, Reply
from .base import Context, Plugin

_log = log.get("plugins.shopify")

# Pin a stable Admin API version.
API_VERSION = "2024-10"
_TIMEOUT = 30

_NOT_CONFIGURED = (
    "Shopify not configured: put \"shopify\": {\"store\": ..., \"token\": ...} "
    "in config.json (or set SHOPIFY_STORE and SHOPIFY_ADMIN_TOKEN) to connect "
    "your store."
)

_SETUP_MSG = (
    "Shopify isn't connected yet. Add \"shopify\": {\"store\": "
    "\"my-shop.myshopify.com\", \"token\": \"shpat_...\"} to Ymir's "
    "config.json, then try again."
)

_USAGE = (
    "Shopify write commands I understand:\n"
    "• shop: price <variant_id_or_sku> <amount>  — update a variant's price\n"
    "• shop: inventory <sku> <qty>  — set available stock for a SKU\n"
    "• shop: draft <title> <price>  — create a DRAFT product\n"
    "Example:  shop: price WIDGET-1 19.99"
)


# --------------------------------------------------------------------------- #
# config
# --------------------------------------------------------------------------- #

def _env(name: str) -> str | None:
    return os.environ.get(name) or None


def configured(creds: dict | None = None) -> bool:
    """True iff a store host and admin token are resolvable (extras or env)."""
    c = ShopifyClient((creds or {}).get("store"), (creds or {}).get("token"))
    return bool(c.store) and bool(c.token)


# --------------------------------------------------------------------------- #
# client (ported verbatim from jarvis.shopify_api, creds injected)
# --------------------------------------------------------------------------- #

class ShopifyClient:
    """Thin Shopify Admin REST client built on urllib (sync — callers in the
    plugin always go through ctx.tasks.run_sync)."""

    def __init__(self, store: str | None = None, token: str | None = None):
        self.store = (store or _env("SHOPIFY_STORE") or "").strip()
        self.token = token or _env("SHOPIFY_ADMIN_TOKEN") or ""
        # Normalise a bare/handle/URL store to the *.myshopify.com host.
        if self.store:
            if "://" in self.store:
                self.store = (
                    urllib.parse.urlsplit(self.store).netloc
                    or self.store.split("://", 1)[1]
                )
            self.store = self.store.strip("/")
            if self.store and "." not in self.store:
                self.store = f"{self.store}.myshopify.com"

    # -- internals --------------------------------------------------------- #

    def _require(self) -> None:
        if not self.store or not self.token:
            raise RuntimeError(_NOT_CONFIGURED)

    def _url(self, path: str, query: dict[str, Any] | None = None) -> str:
        path = path.lstrip("/")
        url = f"https://{self.store}/admin/api/{API_VERSION}/{path}"
        if query:
            clean = {k: v for k, v in query.items() if v is not None}
            if clean:
                url += "?" + urllib.parse.urlencode(clean)
        return url

    def _request(
        self,
        method: str,
        path: str,
        *,
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Issue a request and return the parsed JSON body.

        For paginated endpoints use :meth:`_request_with_headers` instead so
        the ``Link`` response header (next-page cursor) is visible.
        """
        return self._request_with_headers(method, path, query=query, body=body)[0]

    def _request_with_headers(
        self,
        method: str,
        path: str,
        *,
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        full_url: str | None = None,
    ) -> tuple[dict[str, Any], dict[str, str]]:
        """Like :meth:`_request` but also returns the response headers.

        ``full_url`` lets pagination follow an absolute next-page URL straight
        from a ``Link`` header (which already contains the cursor + query)
        rather than re-deriving it from ``path``/``query``.
        """
        self._require()
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            full_url or self._url(path, query),
            data=data,
            method=method.upper(),
            headers={
                "content-type": "application/json",
                "accept": "application/json",
                "X-Shopify-Access-Token": self.token,
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=_TIMEOUT) as r:
                raw = r.read().decode("utf-8")
                # Response headers are case-insensitive; normalise the few we
                # care about (only the Link cursor) to lower-case keys. Be
                # defensive: a stand-in response object (or one without a Link
                # header) must not break the request.
                headers = {}
                try:
                    raw_headers = getattr(r, "headers", None)
                    if raw_headers is not None:
                        headers = {
                            str(k).lower(): v for k, v in dict(raw_headers).items()
                        }
                except Exception:
                    headers = {}
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode("utf-8", errors="replace")[:500]
            except Exception:
                pass
            raise RuntimeError(
                f"Shopify API HTTP {e.code} on {method.upper()} /{path.lstrip('/')}: "
                f"{detail or e.reason}"
            ) from None
        except (urllib.error.URLError, TimeoutError) as e:
            raise RuntimeError(f"Shopify API transport error: {e}") from None
        if not raw:
            return {}, headers
        try:
            return json.loads(raw), headers
        except json.JSONDecodeError:
            raise RuntimeError("Shopify API returned a non-JSON response") from None

    # Hard cap on pages followed, so a pathological store (or a mock that
    # keeps echoing a next cursor) can never spin forever.
    _MAX_PAGES = 1000

    @staticmethod
    def _next_page_url(link_header: str | None) -> str | None:
        """Return the absolute URL of the rel="next" link, or None.

        Shopify cursor pagination puts the next page only in the ``Link``
        response header; we parse out the ``<...>`` whose ``rel`` is ``next``.
        """
        if not link_header:
            return None
        for part in link_header.split(","):
            seg = part.strip()
            if 'rel="next"' not in seg and "rel=next" not in seg:
                continue
            lt, gt = seg.find("<"), seg.find(">")
            if lt != -1 and gt != -1 and gt > lt:
                return seg[lt + 1 : gt].strip() or None
        return None

    def _pin_next_url(self, next_url: str | None) -> str | None:
        """Host-pin a server-supplied next-page URL to this store.

        The Link header is response data, and _request_with_headers re-sends
        X-Shopify-Access-Token to whatever full_url it is handed — so a
        malicious/compromised response naming another host would exfiltrate
        the admin token. Only follow rel="next" when it is https on EXACTLY
        the configured store host; anything else ends pagination (fail
        closed, keep the pages already fetched). Log the host only — never
        the full URL (its query carries the page cursor).
        """
        if not next_url:
            return None
        try:
            parts = urllib.parse.urlsplit(next_url)
        except ValueError:
            return None
        if parts.scheme.lower() != "https" or parts.netloc.lower() != self.store.lower():
            _log.warning(
                "shopify: dropping cross-host next-page link (host %r != %r)",
                parts.netloc, self.store,
            )
            return None
        return next_url

    def _paginate(
        self,
        path: str,
        root_key: str,
        *,
        query: dict[str, Any] | None = None,
    ) -> list[dict]:
        """GET every page of a list endpoint, following the ``Link`` cursor.

        The first request carries ``query``; subsequent pages are fetched
        straight from the ``rel="next"`` URL (per Shopify's contract you must
        NOT resend the original filters with a ``page_info`` cursor).
        """
        out: list[dict] = []
        body, headers = self._request_with_headers("GET", path, query=query)
        out.extend(body.get(root_key, []) or [])
        next_url = self._pin_next_url(self._next_page_url(headers.get("link")))
        pages = 1
        while next_url and pages < self._MAX_PAGES:
            body, headers = self._request_with_headers("GET", path, full_url=next_url)
            out.extend(body.get(root_key, []) or [])
            next_url = self._pin_next_url(self._next_page_url(headers.get("link")))
            pages += 1
        return out

    @staticmethod
    def _money(val: Any) -> float:
        try:
            return round(float(val), 2)
        except (TypeError, ValueError):
            return 0.0

    # -- READS ------------------------------------------------------------- #

    def shop_info(self) -> dict:
        """Basic store profile (name, domain, currency, ...)."""
        return self._request("GET", "shop.json").get("shop", {}) or {}

    def list_products(self, limit: int = 50) -> list[dict]:
        """Products with their variants (id, sku, price, inventory_quantity).

        ``limit`` is the per-page fetch size (1..250); the full result set is
        returned by following the ``Link`` cursor so callers never silently
        truncate at 250.
        """
        limit = max(1, min(int(limit), 250))
        products = self._paginate("products.json", "products", query={"limit": limit})
        out: list[dict] = []
        for p in products or []:
            variants = []
            for v in p.get("variants", []) or []:
                variants.append(
                    {
                        "id": v.get("id"),
                        "sku": v.get("sku") or "",
                        "price": self._money(v.get("price")),
                        "inventory_quantity": v.get("inventory_quantity"),
                        "inventory_item_id": v.get("inventory_item_id"),
                    }
                )
            out.append(
                {
                    "id": p.get("id"),
                    "title": p.get("title") or "",
                    "variants": variants,
                }
            )
        return out

    def list_orders(self, days: int = 30, status: str = "any") -> list[dict]:
        """Recent orders within the last ``days`` (Shopify order objects).

        Non-positive / non-numeric ``days`` is coerced to a sane 30-day
        default. The full result set is returned by following the ``Link``
        cursor.
        """
        import datetime as _dt

        try:
            days = int(days)
        except (TypeError, ValueError):
            days = 30
        if days <= 0:
            days = 30

        since = _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(days=days)
        return self._paginate(
            "orders.json",
            "orders",
            query={
                "status": status,
                "created_at_min": since.replace(microsecond=0).isoformat(),
                "limit": 250,
            },
        )

    def sales_summary(self, days: int = 30) -> dict:
        """Aggregate orders/revenue/units and the top SKUs over ``days``.

        ``revenue`` is the *net* amount actually collected: cancelled orders
        are skipped entirely, and per remaining order we prefer
        ``current_total_price`` (refund-adjusted) over the gross
        ``total_price``. Note the total still includes tax + shipping.
        """
        all_orders = self.list_orders(days=days, status="any")
        orders = [o for o in all_orders if not o.get("cancelled_at")]
        revenue = 0.0
        units = 0
        sku_units: dict[str, int] = {}
        for o in orders:
            amount = o.get("current_total_price")
            if amount in (None, ""):
                amount = o.get("total_price")
            revenue += self._money(amount)
            for li in o.get("line_items", []) or []:
                qty = int(li.get("quantity") or 0)
                units += qty
                sku = li.get("sku") or li.get("title") or "?"
                sku_units[sku] = sku_units.get(sku, 0) + qty
        top = sorted(sku_units.items(), key=lambda kv: kv[1], reverse=True)[:10]
        return {
            "orders": len(orders),
            "revenue": round(revenue, 2),
            "units": units,
            "top_skus": [{"sku": s, "units": u} for s, u in top],
        }

    def inventory_levels(self) -> list[dict]:
        """Per-variant available counts across all products.

        Each record is ``{sku, title, available, inventory_item_id,
        location_id}``, enriched via the real ``inventory_levels.json``
        endpoint; falls back to the variant's ``inventory_quantity`` with
        ``location_id=None`` when that lookup is unavailable.
        """
        variants: list[tuple[Any, str, Any, Any]] = []  # (iid, sku, title, qty)
        item_ids: list[int] = []
        for p in self.list_products(limit=250):
            title = p.get("title", "")
            for v in p.get("variants", []):
                iid = v.get("inventory_item_id")
                variants.append((iid, v.get("sku") or "", title, v.get("inventory_quantity")))
                if iid is not None:
                    item_ids.append(iid)

        levels_by_item = self._fetch_inventory_levels(item_ids)

        out: list[dict] = []
        for iid, sku, title, qty in variants:
            lvl = levels_by_item.get(iid) if iid is not None else None
            if lvl is not None:
                available = lvl.get("available")
                location_id = lvl.get("location_id")
            else:
                available = qty
                location_id = None
            out.append(
                {
                    "sku": sku,
                    "title": title,
                    "available": available,
                    "inventory_item_id": iid,
                    "location_id": location_id,
                }
            )
        return out

    def _fetch_inventory_levels(self, item_ids: list[int]) -> dict[Any, dict]:
        """Map inventory_item_id -> {available, location_id} via the real
        ``inventory_levels.json`` endpoint. Batches ids (50 per request) and
        follows pagination. Best-effort: returns {} on any error so callers
        can fall back to product-derived quantities."""
        result: dict[Any, dict] = {}
        if not item_ids:
            return result
        try:
            for start in range(0, len(item_ids), 50):
                chunk = item_ids[start : start + 50]
                ids_csv = ",".join(str(i) for i in chunk)
                levels = self._paginate(
                    "inventory_levels.json",
                    "inventory_levels",
                    query={"inventory_item_ids": ids_csv, "limit": 250},
                )
                for lvl in levels:
                    iid = lvl.get("inventory_item_id")
                    if iid is None or iid in result:
                        # Keep the first level per item (one row per location).
                        continue
                    result[iid] = {
                        "available": lvl.get("available"),
                        "location_id": lvl.get("location_id"),
                    }
        except Exception:
            return {}
        return result

    # -- WRITES (caller MUST have won an approval first) -------------------- #

    def update_variant_price(self, variant_id, price) -> dict:
        """Set a variant's price. Caller must confirm before calling."""
        body = {"variant": {"id": variant_id, "price": f"{self._money(price):.2f}"}}
        return self._request(
            "PUT", f"variants/{variant_id}.json", body=body
        ).get("variant", {}) or {}

    def create_draft_product(self, title, price, sku=None, body_html: str = "") -> dict:
        """Create a new product as a DRAFT (never published)."""
        variant: dict[str, Any] = {"price": f"{self._money(price):.2f}"}
        if sku:
            variant["sku"] = sku
        body = {
            "product": {
                "title": title,
                "body_html": body_html,
                "status": "draft",
                "variants": [variant],
            }
        }
        return self._request("POST", "products.json", body=body).get("product", {}) or {}

    def set_inventory(self, inventory_item_id, location_id, available) -> dict:
        """Set absolute available quantity at a location. Caller must confirm."""
        body = {
            "location_id": location_id,
            "inventory_item_id": inventory_item_id,
            "available": int(available),
        }
        return self._request(
            "POST", "inventory_levels/set.json", body=body
        ).get("inventory_level", {}) or {}


# --------------------------------------------------------------------------- #
# parsing + resolution helpers (ported from jarvis.handlers.shopify_ops;
# sync — the plugin runs them via ctx.tasks.run_sync because they hit the API)
# --------------------------------------------------------------------------- #

def _parse_amount(raw: str) -> float | None:
    """Parse a price/amount, tolerating a leading currency symbol and commas.
    Returns a non-negative float, or None if it isn't a valid number."""
    s = (raw or "").strip().lstrip("$").replace(",", "")
    try:
        val = float(s)
    except (TypeError, ValueError):
        return None
    if val < 0:
        return None
    return val


def _parse_qty(raw: str) -> int | None:
    """Parse an integer quantity (>= 0), or None if invalid."""
    s = (raw or "").strip().replace(",", "")
    try:
        val = int(s)
    except (TypeError, ValueError):
        return None
    if val < 0:
        return None
    return val


def _resolve_variant(client, ident: str) -> dict | None:
    """Map a SKU (or bare variant id) to a variant record from the product
    list. Returns {variant_id, sku, title, price, matched_by} on a match, else
    None. A purely-numeric ident that matches no SKU is treated as a raw
    variant id (matched_by="id-fallback") so the caller can warn the user."""
    ident = (ident or "").strip()
    if not ident:  # never let a blank identifier match an empty-SKU variant
        return None
    try:
        products = client.list_products(limit=250)
    except Exception:
        products = []
    for prod in products or []:
        title = prod.get("title") or ""
        for var in prod.get("variants", []) or []:
            sku = (var.get("sku") or "").strip()
            vid = var.get("id")
            if (sku and sku.lower() == ident.lower()) or (vid is not None and str(vid) == ident):
                return {
                    "variant_id": vid,
                    "sku": sku,
                    "title": title,
                    "price": var.get("price"),
                    "matched_by": "sku" if (sku and sku.lower() == ident.lower()) else "id",
                }
    if ident.isdigit():  # fall back to treating it as a raw variant id
        return {"variant_id": int(ident), "sku": "", "title": "", "price": None,
                "matched_by": "id-fallback"}
    return None


def _resolve_location_id(client) -> int | None:
    """Best-effort resolve a store location id to write inventory against:
    active /locations.json first, then anything inventory_levels() surfaces,
    then the legacy shop.json primary_location_id."""
    try:
        payload = client._request("GET", "locations.json")
        locs = (payload or {}).get("locations", []) or []
        active = [x for x in locs if x.get("active", True) and not x.get("legacy")]
        chosen = (active or locs)
        for loc in chosen:
            lid = loc.get("id")
            if lid is not None:
                return int(lid)
    except Exception:
        pass
    try:
        for lvl in client.inventory_levels() or []:
            lid = lvl.get("location_id")
            if lid is not None:
                return int(lid)
    except Exception:
        pass
    try:
        lid = client.shop_info().get("primary_location_id")
        if lid is not None:
            return int(lid)
    except Exception:
        pass
    return None


def _resolve_inventory_item(client, sku: str) -> dict | None:
    """Find the inventory_item_id + a default location_id for a SKU. Returns
    {inventory_item_id, location_id, sku, title, available} or None."""
    sku = (sku or "").strip()
    if not sku:  # never let a blank SKU match an empty-SKU variant
        return None
    try:
        products = client.list_products(limit=250)
    except Exception:
        products = []
    match = None
    for prod in products or []:
        for var in prod.get("variants", []) or []:
            var_sku = (var.get("sku") or "").strip()
            if var_sku and var_sku.lower() == sku.lower():
                match = {
                    "inventory_item_id": var.get("inventory_item_id"),
                    "sku": var_sku,
                    "title": prod.get("title") or "",
                    "available": var.get("inventory_quantity"),
                }
                break
        if match:
            break
    if not match or not match.get("inventory_item_id"):
        return None
    match["location_id"] = _resolve_location_id(client)
    return match


# --------------------------------------------------------------------------- #
# read formatting
# --------------------------------------------------------------------------- #

_READ_CHAR_BUDGET = 3500


def _fmt_money(v) -> str:
    try:
        return f"${float(v):,.2f}"
    except (TypeError, ValueError):
        return str(v)


def _fmt_shop_info(info: dict) -> str:
    if not info:
        return "Couldn't read the shop profile."
    bits = [
        f"Shop: {info.get('name') or '?'}",
        f"Domain: {info.get('domain') or info.get('myshopify_domain') or '?'}",
        f"Currency: {info.get('currency') or '?'}",
    ]
    if info.get("plan_display_name"):
        bits.append(f"Plan: {info['plan_display_name']}")
    if info.get("email"):
        bits.append(f"Email: {info['email']}")
    return "\n".join(bits)


def _fmt_sales(summary: dict, days: int) -> str:
    lines = [
        f"Sales, last {days} days: {summary.get('orders', 0)} orders, "
        f"{_fmt_money(summary.get('revenue', 0))} revenue, "
        f"{summary.get('units', 0)} units."
    ]
    top = summary.get("top_skus") or []
    if top:
        lines.append("Top SKUs:")
        for t in top:
            lines.append(f"• {t.get('sku', '?')}: {t.get('units', 0)} units")
    return "\n".join(lines)


def _fmt_products(products: list[dict]) -> str:
    if not products:
        return "No products in the store."
    lines = [f"{len(products)} product{'s' if len(products) != 1 else ''}:"]
    for p in products:
        for v in p.get("variants", []) or [{}]:
            sku = v.get("sku") or "(no sku)"
            qty = v.get("inventory_quantity")
            qty_str = f", stock {qty}" if qty is not None else ""
            lines.append(
                f"• {p.get('title', '?')} [{sku}] {_fmt_money(v.get('price'))}{qty_str}"
            )
        if sum(len(x) + 1 for x in lines) > _READ_CHAR_BUDGET:
            lines.append("…(truncated)")
            break
    return "\n".join(lines)


def _fmt_inventory(levels: list[dict]) -> str:
    if not levels:
        return "No inventory records found."
    lines = [f"Inventory ({len(levels)} variant{'s' if len(levels) != 1 else ''}):"]
    for lvl in levels:
        sku = lvl.get("sku") or "(no sku)"
        lines.append(f"• {sku} — {lvl.get('title', '')}: {lvl.get('available')}")
        if sum(len(x) + 1 for x in lines) > _READ_CHAR_BUDGET:
            lines.append("…(truncated)")
            break
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# plugin
# --------------------------------------------------------------------------- #

class ShopifyPlugin(Plugin):
    name = "shopify"
    intents = ("shopify", "shopify_write")
    description = (
        "Shopify store: read shop info/products/sales/inventory; confirmed "
        "'shop:' write commands (price, inventory, draft product)."
    )
    timeout = 180.0

    _WRITE_VERBS = ("price", "inventory", "draft")

    def catalog_entries(self) -> list[dict]:
        return [
            {"intent": "shopify",
             "description": "READ the Shopify store: shop info, product list, "
                            "sales summary, inventory levels."},
            {"intent": "shopify_write",
             "description": "MUTATE the Shopify store via explicit commands "
                            "(price <sku> <amount>, inventory <sku> <qty>, "
                            "draft <title> <price>); every change is confirmed "
                            "with the user first."},
        ]

    # Test seam: patched in tests to inject a stub client.
    def _build_client(self, creds: dict) -> ShopifyClient:
        return ShopifyClient(creds.get("store"), creds.get("token"))

    async def handle(self, msg: Message, params: dict, ctx: Context) -> Reply:
        try:
            creds = (ctx.extras or {}).get("shopify", {}) or {}
            raw = (msg.text or "").strip()
            command = (params.get("command") or "").strip()
            text = command or raw
            if text.lower().startswith("shop:"):
                text = text[5:].strip()
            first = (text.split() or [""])[0].lower()
            # Write path iff the brain's deterministic "shop:" gate fired
            # (command param / prefix) or the text leads with a write verb.
            is_write = (
                "command" in params
                or raw.lower().startswith("shop:")
                or first in self._WRITE_VERBS
            )
            if is_write:
                return await self._write(text, creds, msg, ctx)
            return await self._read(text, params, creds, ctx)
        except Exception as e:  # never raise out to the dispatcher
            _log.exception("shopify handler failed")
            return Reply(text=f"Sorry, the Shopify handler hit a snag: {e}")

    # ------------------------------------------------------------- reads -- #

    async def _read(self, text: str, params: dict, creds: dict, ctx: Context) -> Reply:
        if not configured(creds):
            return Reply(text=_SETUP_MSG)
        client = self._build_client(creds)
        low = (text or "").lower()

        try:
            if any(w in low for w in ("sales", "revenue", "orders", "sold")):
                days = self._days(low, params)
                summary = await ctx.tasks.run_sync(client.sales_summary, days)
                return Reply(text=_fmt_sales(summary, days))
            if any(w in low for w in ("inventory", "stock", "in stock")):
                levels = await ctx.tasks.run_sync(client.inventory_levels)
                return Reply(text=_fmt_inventory(levels))
            if "product" in low or "catalog" in low or "listing" in low:
                products = await ctx.tasks.run_sync(client.list_products, 250)
                return Reply(text=_fmt_products(products))
            # Default / "shop info": store profile plus a 30-day pulse.
            info = await ctx.tasks.run_sync(client.shop_info)
            out = _fmt_shop_info(info)
            try:
                summary = await ctx.tasks.run_sync(client.sales_summary, 30)
                out += "\n\n" + _fmt_sales(summary, 30)
            except Exception:
                pass  # profile alone is still a useful answer
            return Reply(text=out)
        except RuntimeError as e:
            return Reply(text=f"⚠ Shopify read failed: {e}")

    @staticmethod
    def _days(low: str, params: dict) -> int:
        try:
            d = int(params.get("days"))
            if d > 0:
                return d
        except (TypeError, ValueError):
            pass
        m = re.search(r"(\d+)\s*day", low)
        if m:
            return max(1, int(m.group(1)))
        if "week" in low:
            return 7
        if "quarter" in low:
            return 90
        if "year" in low:
            return 365
        return 30

    # ------------------------------------------------------------ writes -- #

    async def _write(self, text: str, creds: dict, msg: Message, ctx: Context) -> Reply:
        if not text:
            return Reply(text=_USAGE)

        # Off by default — store-mutating writes require an explicit opt-in
        # flag. A configured token alone is NOT enough; the human must arm
        # writes deliberately (parity with jarvis's shopify.enabled gate).
        if not creds.get("enabled"):
            return Reply(
                text="Shopify writes are off. Set \"enabled\": true in the "
                     "\"shopify\" block of config.json to arm them."
            )

        if not configured(creds):
            return Reply(text=_SETUP_MSG)

        # Tokenize defensively; shlex keeps quoted titles ("Cool Hat") intact.
        try:
            tokens = shlex.split(text)
        except ValueError:
            tokens = text.split()
        if not tokens:
            return Reply(text=_USAGE)

        verb = tokens[0].lower()
        args = tokens[1:]

        try:
            client = self._build_client(creds)
        except Exception as e:
            return Reply(text=f"⚠ Couldn't reach Shopify: {e}")

        if verb == "price":
            return await self._do_price(client, args, msg, ctx)
        if verb == "inventory":
            return await self._do_inventory(client, args, msg, ctx)
        if verb == "draft":
            return await self._do_draft(client, args, msg, ctx)
        return Reply(text=f"Unrecognized command. {_USAGE}")

    # price <variant_id_or_sku> <amount>
    async def _do_price(self, client, args: list[str], msg: Message, ctx: Context) -> Reply:
        if len(args) < 2:
            return Reply(text="Usage:  shop: price <variant_id_or_sku> <amount>\n"
                              "e.g.  shop: price WIDGET-1 19.99")
        ident = args[0]
        amount = _parse_amount(args[1])
        if amount is None:
            return Reply(text=f"'{args[1]}' isn't a valid price. Use a number like 19.99.")

        variant = await ctx.tasks.run_sync(_resolve_variant, client, ident)
        if not variant or variant.get("variant_id") is None:
            return Reply(text=f"Couldn't find a variant for '{ident}'. "
                              "Send a SKU or a numeric variant id.")

        label = variant.get("sku") or variant.get("title") or str(variant["variant_id"])
        old = variant.get("price")
        old_str = f" (was ${old})" if old not in (None, "") else ""
        # If a numeric ident didn't match any known SKU/variant we're writing
        # to a raw, unverified variant id — say so in the approval prompt so a
        # typo can be caught before it changes the wrong product's price.
        unverified = (
            " — NOTE: no matching SKU/product found, this is an UNVERIFIED "
            f"variant id {variant['variant_id']}"
            if variant.get("matched_by") == "id-fallback" else ""
        )

        ok = await ctx.approvals.ask(
            msg.chat_id,
            f"About to set price of {label} to ${amount:.2f}{old_str}{unverified}. Proceed?",
            ctx.notify,
        )
        if not ok:
            return Reply(text="🛑 Cancelled — no price change made.")

        try:
            result = await ctx.tasks.run_sync(
                client.update_variant_price, variant["variant_id"], f"{amount:.2f}"
            )
        except Exception as e:
            return Reply(text=f"❌ Price update failed: {e}")
        new_price = (result or {}).get("price", f"{amount:.2f}")
        return Reply(text=f"✅ Updated {label} → ${new_price}.")

    # inventory <sku> <qty>
    async def _do_inventory(self, client, args: list[str], msg: Message, ctx: Context) -> Reply:
        if len(args) < 2:
            return Reply(text="Usage:  shop: inventory <sku> <qty>\n"
                              "e.g.  shop: inventory WIDGET-1 25")
        sku = args[0]
        qty = _parse_qty(args[1])
        if qty is None:
            return Reply(text=f"'{args[1]}' isn't a valid quantity. "
                              "Use a whole number like 25.")

        item = await ctx.tasks.run_sync(_resolve_inventory_item, client, sku)
        if not item:
            return Reply(text=f"Couldn't find an inventory item for SKU '{sku}'.")
        if item.get("location_id") is None:
            return Reply(text=f"Found SKU '{sku}' but couldn't resolve a "
                              "store location to set stock against.")

        label = item.get("title") or sku
        old = item.get("available")
        old_str = f" (currently {old})" if old not in (None, "") else ""

        ok = await ctx.approvals.ask(
            msg.chat_id,
            f"About to set inventory of {sku} ({label}) to {qty}{old_str}. Proceed?",
            ctx.notify,
        )
        if not ok:
            return Reply(text="🛑 Cancelled — inventory unchanged.")

        try:
            await ctx.tasks.run_sync(
                client.set_inventory, item["inventory_item_id"], item["location_id"], qty
            )
        except Exception as e:
            return Reply(text=f"❌ Inventory update failed: {e}")
        return Reply(text=f"✅ Set {sku} stock to {qty}.")

    # draft <title> <price>
    async def _do_draft(self, client, args: list[str], msg: Message, ctx: Context) -> Reply:
        if len(args) < 2:
            return Reply(text='Usage:  shop: draft <title> <price>\n'
                              'e.g.  shop: draft "Cool Hat" 24.99')
        # Last token is the price; everything before it is the title (handles
        # unquoted multi-word titles too).
        price = _parse_amount(args[-1])
        if price is None:
            return Reply(text=f"'{args[-1]}' isn't a valid price. "
                              "Use a number like 24.99.")
        title = " ".join(args[:-1]).strip()
        if not title:
            return Reply(text='A draft needs a title:  shop: draft "Cool Hat" 24.99')

        ok = await ctx.approvals.ask(
            msg.chat_id,
            f"About to create DRAFT product '{title}' priced at ${price:.2f}. Proceed?",
            ctx.notify,
        )
        if not ok:
            return Reply(text="🛑 Cancelled — no product created.")

        try:
            result = await ctx.tasks.run_sync(
                client.create_draft_product, title, f"{price:.2f}"
            )
        except Exception as e:
            return Reply(text=f"❌ Draft creation failed: {e}")
        pid = (result or {}).get("id")
        pid_str = f" (id {pid})" if pid is not None else ""
        return Reply(text=f"✅ Created draft product '{title}'{pid_str}. "
                          "It's a DRAFT — publish it in Shopify when ready.")
