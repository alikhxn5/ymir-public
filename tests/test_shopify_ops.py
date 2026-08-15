"""Offline tests for ymir.plugins.shopify's write path (ported from jarvis
tests/test_shopify_ops.py).

No network, no approvals plumbing. We stub the ShopifyClient with the exact
shapes the REST client returns, stub ctx.approvals so the confirmation gate is
forced explicitly, and assert that every write is approval-gated and that
SKU/variant/inventory/location resolution is correct and fail-safe.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_shopify_ops -v
"""

from __future__ import annotations

import asyncio
import unittest

from ymir.events import Message
from ymir.plugins import shopify as so


# --------------------------------------------------------------------------- #
# stubs
# --------------------------------------------------------------------------- #

class StubClient:
    """Mimics ymir.plugins.shopify.ShopifyClient read/write shapes."""

    def __init__(self, products=None, locations=None, raise_on=None):
        self._products = products if products is not None else [
            {"id": 1, "title": "NoSku",
             "variants": [{"id": 9, "sku": "", "price": 5.0,
                           "inventory_quantity": 2, "inventory_item_id": 88}]},
            {"id": 2, "title": "Hat",
             "variants": [{"id": 555, "sku": "WIDGET-1", "price": 9.99,
                           "inventory_quantity": 3, "inventory_item_id": 777}]},
        ]
        self._locations = (
            locations if locations is not None
            else [{"id": 4242, "active": True, "legacy": False, "name": "Main"}]
        )
        self._raise_on = raise_on or set()
        self.writes = []

    def list_products(self, limit=250):
        return self._products

    def inventory_levels(self):
        return [{"sku": "WIDGET-1", "title": "Hat", "available": 3}]

    def shop_info(self):
        return {}

    def sales_summary(self, days=30):
        return {"orders": 0, "revenue": 0.0, "units": 0, "top_skus": []}

    def _request(self, method, path, **kw):
        if path == "locations.json":
            return {"locations": self._locations}
        return {}

    def update_variant_price(self, variant_id, price):
        if "price" in self._raise_on:
            raise RuntimeError("boom")
        self.writes.append(("price", variant_id, price))
        return {"id": variant_id, "price": price}

    def set_inventory(self, inventory_item_id, location_id, available):
        if "inventory" in self._raise_on:
            raise RuntimeError("boom")
        self.writes.append(("inventory", inventory_item_id, location_id, available))
        return {"available": available}

    def create_draft_product(self, title, price):
        if "draft" in self._raise_on:
            raise RuntimeError("boom")
        self.writes.append(("draft", title, price))
        return {"id": 31337, "title": title, "status": "draft"}


class FakeApprovals:
    """Records every prompt; answers with a preset yes/no."""

    def __init__(self, answer=True):
        self.answer = answer
        self.prompts = []

    async def ask(self, chat_id, prompt, notify, timeout=120.0):
        self.prompts.append(prompt)
        return self.answer


class FakeTasks:
    async def run_sync(self, fn, *args, **kwargs):
        return fn(*args, **kwargs)


class FakeCtx:
    """Duck-typed plugins.base.Context: only what the shopify plugin touches."""

    def __init__(self, approvals, extras):
        self.approvals = approvals
        self.tasks = FakeTasks()
        self.extras = extras
        self.notified = []

    async def notify(self, chat_id, reply):
        self.notified.append((chat_id, reply))


_ARMED = {"shopify": {"enabled": True, "store": "my-shop", "token": "shpat_t"}}


def _msg(text: str) -> Message:
    return Message(chat_id="chat-1", text=text, source="imessage")


def _run_write(command: str, extras=None, confirm=True, client=None):
    """Drive the plugin as the brain's 'shop:' gate would: intent shopify_write
    with params={'command': ...}. Returns (reply, approvals, client)."""
    plugin = so.ShopifyPlugin()
    client = client if client is not None else StubClient()
    plugin._build_client = lambda creds: client
    approvals = FakeApprovals(answer=confirm)
    ctx = FakeCtx(approvals, extras if extras is not None else _ARMED)
    reply = asyncio.run(
        plugin.handle(_msg("shop: " + command), {"command": command}, ctx)
    )
    return reply, approvals, client


# --------------------------------------------------------------------------- #
# parsing
# --------------------------------------------------------------------------- #

class ParseTests(unittest.TestCase):
    def test_amount_forgiving(self):
        self.assertEqual(so._parse_amount("$1,299.50"), 1299.50)
        self.assertEqual(so._parse_amount("  19.99 "), 19.99)
        self.assertEqual(so._parse_amount("0"), 0.0)

    def test_amount_rejects_bad(self):
        for bad in ("", "abc", "-5", "1.2.3", None):
            self.assertIsNone(so._parse_amount(bad))

    def test_qty_forgiving_and_strict(self):
        self.assertEqual(so._parse_qty("25"), 25)
        self.assertEqual(so._parse_qty("1,000"), 1000)
        self.assertEqual(so._parse_qty("0"), 0)
        for bad in ("", "2.5", "-3", "abc", None):
            self.assertIsNone(so._parse_qty(bad))


# --------------------------------------------------------------------------- #
# resolution
# --------------------------------------------------------------------------- #

class ResolveTests(unittest.TestCase):
    def test_variant_by_sku_case_insensitive(self):
        v = so._resolve_variant(StubClient(), "widget-1")
        self.assertEqual(v["variant_id"], 555)
        self.assertEqual(v["matched_by"], "sku")

    def test_variant_blank_ident_never_matches_empty_sku(self):
        self.assertIsNone(so._resolve_variant(StubClient(), ""))
        self.assertIsNone(so._resolve_variant(StubClient(), "   "))

    def test_variant_numeric_unknown_flagged_as_fallback(self):
        v = so._resolve_variant(StubClient(), "123456789")
        self.assertEqual(v["matched_by"], "id-fallback")

    def test_inventory_blank_sku_never_mistargets_empty_sku_variant(self):
        # Regression: a blank SKU must NOT resolve to the no-SKU variant (88).
        self.assertIsNone(so._resolve_inventory_item(StubClient(), ""))
        self.assertIsNone(so._resolve_inventory_item(StubClient(), "  "))

    def test_inventory_resolves_location_from_locations_endpoint(self):
        item = so._resolve_inventory_item(StubClient(), "WIDGET-1")
        self.assertEqual(item["inventory_item_id"], 777)
        self.assertEqual(item["location_id"], 4242)

    def test_location_falls_back_to_legacy_primary(self):
        c = StubClient(locations=[])
        c.shop_info = lambda: {"primary_location_id": 99}
        self.assertEqual(so._resolve_location_id(c), 99)

    def test_location_none_when_nothing_resolves(self):
        c = StubClient(locations=[])
        self.assertIsNone(so._resolve_location_id(c))


# --------------------------------------------------------------------------- #
# gating: enabled flag, configuration
# --------------------------------------------------------------------------- #

class GateTests(unittest.TestCase):
    def test_disabled_blocks_and_does_not_write(self):
        extras = {"shopify": {"enabled": False, "store": "s", "token": "t"}}
        reply, approvals, client = _run_write("price WIDGET-1 19.99", extras=extras)
        self.assertIn("off", reply.text.lower())
        self.assertEqual(client.writes, [])
        self.assertEqual(approvals.prompts, [])  # gated before any approval ask

    def test_not_configured_sends_setup(self):
        import os
        saved = {k: os.environ.pop(k, None)
                 for k in ("SHOPIFY_STORE", "SHOPIFY_ADMIN_TOKEN")}
        try:
            extras = {"shopify": {"enabled": True}}  # armed but no creds
            reply, _, client = _run_write("price WIDGET-1 19.99", extras=extras)
        finally:
            for k, v in saved.items():
                if v is not None:
                    os.environ[k] = v
        self.assertIn("isn't connected", reply.text.lower())
        self.assertEqual(client.writes, [])


# --------------------------------------------------------------------------- #
# write paths (each must be approval-gated)
# --------------------------------------------------------------------------- #

class WriteTests(unittest.TestCase):
    def test_price_confirmed_writes(self):
        reply, approvals, client = _run_write("price WIDGET-1 $19.99", confirm=True)
        self.assertEqual(client.writes, [("price", 555, "19.99")])
        self.assertEqual(len(approvals.prompts), 1)
        self.assertIn("19.99", approvals.prompts[0])
        self.assertTrue(approvals.prompts[0].startswith("About to "))
        self.assertIn("✅", reply.text)

    def test_price_declined_does_not_write(self):
        reply, approvals, client = _run_write("price WIDGET-1 19.99", confirm=False)
        self.assertEqual(client.writes, [])
        self.assertIn("cancelled", reply.text.lower())

    def test_price_unverified_id_warns_in_confirmation(self):
        reply, approvals, client = _run_write("price 999999 19.99", confirm=False)
        self.assertIn("UNVERIFIED", approvals.prompts[0])

    def test_inventory_confirmed_writes_with_location(self):
        reply, approvals, client = _run_write("inventory WIDGET-1 25", confirm=True)
        self.assertEqual(client.writes, [("inventory", 777, 4242, 25)])
        self.assertTrue(approvals.prompts[0].startswith("About to "))

    def test_inventory_declined_does_not_write(self):
        reply, approvals, client = _run_write("inventory WIDGET-1 25", confirm=False)
        self.assertEqual(client.writes, [])
        self.assertIn("unchanged", reply.text.lower())

    def test_inventory_no_location_blocks_write(self):
        c = StubClient(locations=[])  # nothing resolves a location
        reply, approvals, client = _run_write("inventory WIDGET-1 25",
                                              confirm=True, client=c)
        self.assertEqual(client.writes, [])
        self.assertIn("location", reply.text.lower())

    def test_draft_confirmed_creates_draft(self):
        reply, approvals, client = _run_write('draft "Cool Hat" 24.99', confirm=True)
        self.assertEqual(client.writes, [("draft", "Cool Hat", "24.99")])
        self.assertIn("DRAFT", approvals.prompts[0])

    def test_draft_declined_does_not_create(self):
        reply, approvals, client = _run_write('draft "Cool Hat" 24.99', confirm=False)
        self.assertEqual(client.writes, [])
        self.assertIn("no product created", reply.text.lower())

    def test_write_api_error_is_friendly_not_raised(self):
        c = StubClient(raise_on={"price"})
        reply, approvals, client = _run_write("price WIDGET-1 19.99",
                                              confirm=True, client=c)
        self.assertIn("failed", reply.text.lower())


# --------------------------------------------------------------------------- #
# never raises; bad input lists usage
# --------------------------------------------------------------------------- #

class RobustnessTests(unittest.TestCase):
    def test_empty_command_sends_usage(self):
        reply, _, client = _run_write("")
        self.assertIn("commands i understand", reply.text.lower())
        self.assertEqual(client.writes, [])

    def test_unknown_verb_sends_usage(self):
        reply, _, client = _run_write("frobnicate X 1")
        self.assertIn("unrecognized", reply.text.lower())
        self.assertEqual(client.writes, [])

    def test_bad_price_value_no_write(self):
        reply, approvals, client = _run_write("price WIDGET-1 abc")
        self.assertIn("isn't a valid price", reply.text)
        self.assertEqual(client.writes, [])
        self.assertEqual(approvals.prompts, [])

    def test_handle_never_raises(self):
        # Force an exception inside the write path; handle() must degrade.
        plugin = so.ShopifyPlugin()

        def _boom(creds):
            raise RuntimeError("kaboom")

        plugin._write = _boom  # wrong arity on purpose -> TypeError inside
        ctx = FakeCtx(FakeApprovals(), _ARMED)
        reply = asyncio.run(
            plugin.handle(_msg("shop: price X 1"), {"command": "price X 1"}, ctx)
        )
        self.assertIn("snag", reply.text.lower())


if __name__ == "__main__":
    unittest.main()
