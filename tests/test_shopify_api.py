"""Offline tests for ymir.plugins.shopify's REST client (ported from
jarvis tests/test_shopify_api.py).

No network. We blank out the Shopify environment and assert that configured() is False and that every read method raises the
friendly 'not configured' RuntimeError. Write methods are likewise gated.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_shopify_api -v
"""

from __future__ import annotations

import io
import json
import unittest
import urllib.error
from unittest import mock

from ymir.plugins import shopify as shopify_api


class _FakeResp(io.BytesIO):
    """Minimal context-manager stand-in for an http.client.HTTPResponse."""

    def __init__(self, data: bytes, headers: dict | None = None):
        super().__init__(data)
        # http.client.HTTPResponse exposes `.headers` (an email.message.Message,
        # which is dict-like). A plain dict is close enough for our parser.
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


def _ok(body: dict):
    """Build a fake urlopen that returns ``body`` as JSON and records requests."""
    seen: list = []

    def _urlopen(req, timeout=None):  # noqa: ANN001 - test shim
        seen.append(req)
        return _FakeResp(json.dumps(body).encode("utf-8"))

    _urlopen.seen = seen  # type: ignore[attr-defined]
    return _urlopen


def _router(routes: dict):
    """Build a fake urlopen that dispatches on the request path.

    ``routes`` maps a path substring (e.g. "products.json") to either a single
    ``(body, headers)`` tuple or a *list* of such tuples that are returned in
    order on successive calls (so pagination can be exercised). ``headers`` may
    carry a ``Link`` entry to drive the next-page cursor. The matched URL is
    used verbatim for the next request, so the page_info round-trip works.
    """
    seen: list = []
    # Per-path call counters for list-style (paginated) routes.
    counters: dict = {}

    def _pick(key: str):
        entry = routes[key]
        if isinstance(entry, list):
            i = counters.get(key, 0)
            counters[key] = min(i + 1, len(entry) - 1)
            return entry[i]
        return entry

    def _urlopen(req, timeout=None):  # noqa: ANN001 - test shim
        seen.append(req)
        url = req.full_url
        for key in routes:
            if key in url:
                body, headers = _pick(key)
                return _FakeResp(json.dumps(body).encode("utf-8"), headers)
        raise AssertionError(f"no route for {url}")

    _urlopen.seen = seen  # type: ignore[attr-defined]
    return _urlopen


class NotConfiguredTests(unittest.TestCase):
    def setUp(self):
        # Ensure no real env vars leak in.
        import os

        self._saved = {}
        for k in ("SHOPIFY_STORE", "SHOPIFY_ADMIN_TOKEN"):
            self._saved[k] = os.environ.pop(k, None)

    def tearDown(self):
        import os

        for k, v in self._saved.items():
            if v is not None:
                os.environ[k] = v
            else:
                os.environ.pop(k, None)

    def test_configured_false_without_env(self):
        self.assertFalse(shopify_api.configured())

    def test_reads_raise_not_configured(self):
        c = shopify_api.ShopifyClient()
        for call in (
            lambda: c.shop_info(),
            lambda: c.list_products(),
            lambda: c.list_orders(),
            lambda: c.sales_summary(),
            lambda: c.inventory_levels(),
        ):
            with self.assertRaises(RuntimeError) as cm:
                call()
            self.assertIn("not configured", str(cm.exception).lower())

    def test_writes_raise_not_configured(self):
        c = shopify_api.ShopifyClient()
        for call in (
            lambda: c.update_variant_price(1, 9.99),
            lambda: c.create_draft_product("X", 9.99),
            lambda: c.set_inventory(1, 2, 3),
        ):
            with self.assertRaises(RuntimeError) as cm:
                call()
            self.assertIn("not configured", str(cm.exception).lower())

    def test_explicit_args_still_build_a_host(self):
        # A bare handle is normalised to *.myshopify.com; with a token present,
        # configured() on the client level is reflected by store/token being set.
        c = shopify_api.ShopifyClient(store="my-shop", token="shpat_x")
        self.assertEqual(c.store, "my-shop.myshopify.com")
        self.assertTrue(c.token)


class MockedReadTests(unittest.TestCase):
    """Read paths with urlopen mocked — no network."""

    def setUp(self):
        self.client = shopify_api.ShopifyClient(store="my-shop", token="shpat_secret")

    def test_url_and_token_header(self):
        fake = _ok({"shop": {"name": "My Shop", "primary_location_id": 42}})
        with mock.patch("urllib.request.urlopen", fake):
            info = self.client.shop_info()
        self.assertEqual(info["name"], "My Shop")
        req = fake.seen[0]
        # Correct host + pinned API version + path.
        self.assertEqual(
            req.full_url,
            f"https://my-shop.myshopify.com/admin/api/{shopify_api.API_VERSION}/shop.json",
        )
        # Token is sent in the auth header (case-insensitive lookup).
        hdrs = {k.lower(): v for k, v in req.header_items()}
        self.assertEqual(hdrs.get("x-shopify-access-token"), "shpat_secret")

    def test_list_products_shape_includes_inventory_item_id(self):
        body = {
            "products": [
                {
                    "id": 1,
                    "title": "Widget",
                    "variants": [
                        {
                            "id": 11,
                            "sku": "W-1",
                            "price": "19.99",
                            "inventory_quantity": 7,
                            "inventory_item_id": 555,
                        }
                    ],
                }
            ]
        }
        with mock.patch("urllib.request.urlopen", _ok(body)):
            products = self.client.list_products()
        self.assertEqual(len(products), 1)
        v = products[0]["variants"][0]
        # The handler's _resolve_inventory_item depends on these exact keys.
        self.assertEqual(v["id"], 11)
        self.assertEqual(v["sku"], "W-1")
        self.assertEqual(v["price"], 19.99)
        self.assertEqual(v["inventory_quantity"], 7)
        self.assertEqual(v["inventory_item_id"], 555)

    def test_sales_summary_aggregates(self):
        body = {
            "orders": [
                {
                    "total_price": "30.00",
                    "line_items": [
                        {"sku": "A", "quantity": 2, "title": "Aye"},
                        {"sku": "B", "quantity": 1, "title": "Bee"},
                    ],
                },
                {
                    "total_price": "10.00",
                    "line_items": [{"sku": "A", "quantity": 3, "title": "Aye"}],
                },
            ]
        }
        with mock.patch("urllib.request.urlopen", _ok(body)):
            summary = self.client.sales_summary(days=7)
        self.assertEqual(summary["orders"], 2)
        self.assertEqual(summary["revenue"], 40.0)
        self.assertEqual(summary["units"], 6)
        # Top SKU is "A" with 5 units.
        self.assertEqual(summary["top_skus"][0], {"sku": "A", "units": 5})

    def test_http_error_is_wrapped_without_token(self):
        def _raise(req, timeout=None):  # noqa: ANN001
            raise urllib.error.HTTPError(
                req.full_url, 401, "Unauthorized", {}, io.BytesIO(b'{"errors":"bad"}')
            )

        with mock.patch("urllib.request.urlopen", _raise):
            with self.assertRaises(RuntimeError) as cm:
                self.client.shop_info()
        msg = str(cm.exception)
        self.assertIn("401", msg)
        # The secret token must never appear in a surfaced error string.
        self.assertNotIn("shpat_secret", msg)


class NotConfiguredMakesNoCallTests(unittest.TestCase):
    """The not-configured guard must short-circuit *before* any network I/O."""

    def test_no_urlopen_when_unconfigured(self):
        client = shopify_api.ShopifyClient(store="", token="")

        def _boom(*a, **k):
            raise AssertionError("urlopen must not be called when unconfigured")

        with mock.patch("urllib.request.urlopen", _boom):
            with self.assertRaises(RuntimeError):
                client.list_products()


class PaginationTests(unittest.TestCase):
    """list_products / list_orders must follow the Link cursor header so large
    stores aren't silently truncated at one 250-item page."""

    def setUp(self):
        self.client = shopify_api.ShopifyClient(store="my-shop", token="shpat_secret")

    def test_list_products_follows_link_header(self):
        page1 = (
            {"products": [{"id": 1, "title": "A", "variants": []}]},
            {"Link": (
                '<https://my-shop.myshopify.com/admin/api/'
                f'{shopify_api.API_VERSION}/products.json?limit=250&page_info=NEXT>; '
                'rel="next"'
            )},
        )
        page2 = (
            {"products": [{"id": 2, "title": "B", "variants": []}]},
            {},  # no Link -> stop
        )
        fake = _router({"products.json": [page1, page2]})
        with mock.patch("urllib.request.urlopen", fake):
            products = self.client.list_products(limit=250)
        # Both pages are merged; pagination did not stop at the first page.
        self.assertEqual([p["id"] for p in products], [1, 2])
        # Two GETs: the initial page + one cursor follow.
        product_calls = [r for r in fake.seen if "products.json" in r.full_url]
        self.assertEqual(len(product_calls), 2)
        # The follow request used the absolute page_info URL verbatim.
        self.assertIn("page_info=NEXT", product_calls[1].full_url)

    def test_list_orders_follows_link_header(self):
        page1 = (
            {"orders": [{"id": 10, "total_price": "5.00", "line_items": []}]},
            {"Link": (
                '<https://my-shop.myshopify.com/admin/api/'
                f'{shopify_api.API_VERSION}/orders.json?limit=250&page_info=P2>; rel="next"'
            )},
        )
        page2 = (
            {"orders": [{"id": 11, "total_price": "7.00", "line_items": []}]},
            {},
        )
        fake = _router({"orders.json": [page1, page2]})
        with mock.patch("urllib.request.urlopen", fake):
            orders = self.client.list_orders(days=30)
        self.assertEqual([o["id"] for o in orders], [10, 11])

    def test_next_page_url_parser(self):
        # Only the rel="next" target is returned; rel="previous" is ignored.
        link = (
            '<https://x/admin/api/v/products.json?page_info=PREV>; rel="previous", '
            '<https://x/admin/api/v/products.json?page_info=NEXT>; rel="next"'
        )
        self.assertEqual(
            shopify_api.ShopifyClient._next_page_url(link),
            "https://x/admin/api/v/products.json?page_info=NEXT",
        )
        self.assertIsNone(shopify_api.ShopifyClient._next_page_url(None))
        self.assertIsNone(shopify_api.ShopifyClient._next_page_url(""))
        # A header with only a previous link yields no next page.
        self.assertIsNone(
            shopify_api.ShopifyClient._next_page_url('<https://x>; rel="previous"')
        )

    def test_large_store_not_truncated_by_inventory_levels(self):
        # 300 variants across products; without pagination this would cap at 250.
        products_pages = []
        for page in range(2):
            prods = []
            base = page * 150
            for i in range(150):
                vid = base + i
                prods.append({
                    "id": vid,
                    "title": f"P{vid}",
                    "variants": [{
                        "id": vid,
                        "sku": f"SKU-{vid}",
                        "price": "1.00",
                        "inventory_quantity": vid,
                        "inventory_item_id": 1000 + vid,
                    }],
                })
            if page == 0:
                hdr = {"Link": (
                    '<https://my-shop.myshopify.com/admin/api/'
                    f'{shopify_api.API_VERSION}/products.json?limit=250&page_info=PG2>; '
                    'rel="next"'
                )}
            else:
                hdr = {}
            products_pages.append(({"products": prods}, hdr))
        # inventory_levels.json returns nothing -> fall back to variant qty.
        fake = _router({
            "products.json": products_pages,
            "inventory_levels.json": ({"inventory_levels": []}, {}),
        })
        with mock.patch("urllib.request.urlopen", fake):
            levels = self.client.inventory_levels()
        self.assertEqual(len(levels), 300)  # not truncated to 250


class InventoryLevelsContractTests(unittest.TestCase):
    """inventory_levels() must emit location_id + inventory_item_id so the
    handler's location-resolution loop can match, and should source available
    from the real inventory_levels.json endpoint when possible."""

    def setUp(self):
        self.client = shopify_api.ShopifyClient(store="my-shop", token="shpat_secret")

    def test_includes_location_id_from_real_endpoint(self):
        products = {
            "products": [{
                "id": 1, "title": "Widget",
                "variants": [{
                    "id": 11, "sku": "W-1", "price": "9.99",
                    "inventory_quantity": 3, "inventory_item_id": 555,
                }],
            }],
        }
        levels = {
            "inventory_levels": [
                {"inventory_item_id": 555, "location_id": 99, "available": 42},
            ],
        }
        fake = _router({
            "products.json": (products, {}),
            "inventory_levels.json": (levels, {}),
        })
        with mock.patch("urllib.request.urlopen", fake):
            out = self.client.inventory_levels()
        self.assertEqual(len(out), 1)
        rec = out[0]
        self.assertEqual(rec["sku"], "W-1")
        self.assertEqual(rec["title"], "Widget")
        # available + location_id come from the real endpoint, not the variant.
        self.assertEqual(rec["available"], 42)
        self.assertEqual(rec["location_id"], 99)
        self.assertEqual(rec["inventory_item_id"], 555)

    def test_falls_back_to_variant_qty_when_endpoint_empty(self):
        products = {
            "products": [{
                "id": 1, "title": "Widget",
                "variants": [{
                    "id": 11, "sku": "W-1", "price": "9.99",
                    "inventory_quantity": 7, "inventory_item_id": 555,
                }],
            }],
        }
        fake = _router({
            "products.json": (products, {}),
            "inventory_levels.json": ({"inventory_levels": []}, {}),
        })
        with mock.patch("urllib.request.urlopen", fake):
            out = self.client.inventory_levels()
        rec = out[0]
        self.assertEqual(rec["available"], 7)   # variant fallback
        self.assertIsNone(rec["location_id"])   # no location resolvable


class SalesSummaryRevenueTests(unittest.TestCase):
    """Revenue must exclude cancelled orders and prefer the refund-adjusted
    current_total_price over the gross total_price."""

    def setUp(self):
        self.client = shopify_api.ShopifyClient(store="my-shop", token="shpat_secret")

    def test_excludes_cancelled_and_prefers_current_total(self):
        body = {"orders": [
            {  # live order, refunded down from 30 to 25
                "total_price": "30.00", "current_total_price": "25.00",
                "line_items": [{"sku": "A", "quantity": 2}],
            },
            {  # cancelled -> excluded entirely (revenue, orders, units)
                "total_price": "100.00", "current_total_price": "100.00",
                "cancelled_at": "2026-06-01T00:00:00Z",
                "line_items": [{"sku": "B", "quantity": 9}],
            },
            {  # no current_total_price -> falls back to total_price
                "total_price": "10.00",
                "line_items": [{"sku": "A", "quantity": 1}],
            },
        ]}
        with mock.patch("urllib.request.urlopen", _ok(body)):
            summary = self.client.sales_summary(days=7)
        # Only the two non-cancelled orders count.
        self.assertEqual(summary["orders"], 2)
        # 25.00 (refund-adjusted) + 10.00 (fallback) = 35.00; the cancelled
        # 100.00 is not counted.
        self.assertEqual(summary["revenue"], 35.0)
        # Units exclude the cancelled order's 9 units (2 + 1 = 3).
        self.assertEqual(summary["units"], 3)
        self.assertEqual(summary["top_skus"][0], {"sku": "A", "units": 3})


class DaysClampTests(unittest.TestCase):
    """Non-positive / bad days must default to 30, not collapse to a now-anchored
    empty window."""

    def setUp(self):
        self.client = shopify_api.ShopifyClient(store="my-shop", token="shpat_secret")

    def _created_at_min(self, fake):
        import urllib.parse as up
        req = [r for r in fake.seen if "orders.json" in r.full_url][0]
        q = up.parse_qs(up.urlsplit(req.full_url).query)
        return q["created_at_min"][0]

    def test_zero_days_defaults_to_30(self):
        import datetime as dt
        fake = _ok({"orders": []})
        with mock.patch("urllib.request.urlopen", fake):
            self.client.list_orders(days=0)
        cam = self._created_at_min(fake)
        since = dt.datetime.fromisoformat(cam)
        now = dt.datetime.now(dt.timezone.utc)
        delta_days = (now - since).total_seconds() / 86400.0
        # ~30 days back (not ~0). Allow slack for clock + second-rounding.
        self.assertGreater(delta_days, 29.0)
        self.assertLess(delta_days, 31.0)

    def test_negative_and_garbage_days_default_to_30(self):
        import datetime as dt
        for bad in (-5, "oops"):
            fake = _ok({"orders": []})
            with mock.patch("urllib.request.urlopen", fake):
                self.client.list_orders(days=bad)  # type: ignore[arg-type]
            since = dt.datetime.fromisoformat(self._created_at_min(fake))
            delta_days = (dt.datetime.now(dt.timezone.utc) - since).total_seconds() / 86400.0
            self.assertGreater(delta_days, 29.0)
            self.assertLess(delta_days, 31.0)


if __name__ == "__main__":
    unittest.main()
