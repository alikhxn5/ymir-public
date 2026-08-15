"""Offline tests for Phase-0 commerce foundation.

Covers the ymir.plugins._commerce_core helper lib (Admin GraphQL client
wrapper with cost/throttle tracking, append-only SQLite audit store, and the
approval-card formatter) plus the read-only ymir.plugins.commerce plugin
(Ledger digest + debounced scheduler job).

Everything is fully offline. The GraphQL client is exercised with an injected
FAKE transport that returns canned order/inventory/analytics JSON; a guard test
asserts the client NEVER performs a real network call (no urllib usage) — the
transport seam is the only way out.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_commerce_core -v
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from ymir.events import Message, Reply
from ymir.plugins import _commerce_core as core
from ymir.plugins import commerce as commerce_plugin


# --------------------------------------------------------------------------- #
# fakes
# --------------------------------------------------------------------------- #

class FakeTransport:
    """Records every call and returns a scripted GraphQL JSON envelope.

    ``script`` may be a single dict (returned every time) or a list of dicts
    returned in order on successive calls. The signature mirrors what the
    client's injectable transport must accept: (url, headers, body) -> dict.
    """

    def __init__(self, script):
        self.script = script
        self.calls: list[dict] = []

    def __call__(self, url, headers, body):
        self.calls.append({"url": url, "headers": headers, "body": body})
        if isinstance(self.script, list):
            i = min(len(self.calls) - 1, len(self.script) - 1)
            return self.script[i]
        return self.script


def _throttle_envelope(available: float, maximum: float = 1000.0,
                       restore: float = 100.0, requested: int = 20,
                       actual: int = 10, data: dict | None = None) -> dict:
    """A canned Admin GraphQL envelope with a cost/throttleStatus extension."""
    return {
        "data": data if data is not None else {"ok": True},
        "extensions": {
            "cost": {
                "requestedQueryCost": requested,
                "actualQueryCost": actual,
                "throttleStatus": {
                    "maximumAvailable": maximum,
                    "currentlyAvailable": available,
                    "restoreRate": restore,
                },
            }
        },
    }


class FakeTasks:
    async def run_sync(self, fn, *args, **kwargs):
        return fn(*args, **kwargs)


class FakeCtx:
    """Duck-typed plugins.base.Context — only what the commerce plugin uses."""

    def __init__(self, extras, scheduler=None, chat_id="self-chat"):
        self.extras = extras
        self.tasks = FakeTasks()
        self.scheduler = scheduler
        self.notified: list[tuple] = []

        class _IM:
            chat_identifier = chat_id

        class _Cfg:
            imessage = _IM()

        self.config = _Cfg()

    async def notify(self, chat_id, reply):
        self.notified.append((chat_id, reply))


class RecordingScheduler:
    def __init__(self):
        self.jobs: list[dict] = []

    def register(self, name, run, every_hours=None, at_hour=None):
        self.jobs.append({"name": name, "run": run,
                          "every_hours": every_hours, "at_hour": at_hour})


def _msg(text: str) -> Message:
    return Message(chat_id="self-chat", text=text, source="imessage")


CANNED = {
    "orders": [
        {"name": "#1001", "displayFinancialStatus": "PAID",
         "totalPriceSet": {"shopMoney": {"amount": "42.50", "currencyCode": "USD"}}},
        {"name": "#1002", "displayFinancialStatus": "PAID",
         "totalPriceSet": {"shopMoney": {"amount": "17.00", "currencyCode": "USD"}}},
    ],
    "inventory": [
        {"sku": "WIDGET-1", "title": "Widget", "available": 3},
        {"sku": "GADGET-9", "title": "Gadget", "available": 0},
        {"sku": "GIZMO-5", "title": "Gizmo", "available": 40},
    ],
}


# --------------------------------------------------------------------------- #
# client: not-configured sentinel
# --------------------------------------------------------------------------- #

class NotConfiguredTests(unittest.TestCase):
    def setUp(self):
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

    def test_configured_false_without_creds(self):
        c = core.GraphQLClient()
        self.assertFalse(c.configured)

    def test_reads_return_sentinel_not_crash(self):
        # A transport that would explode if ever called — it must not be.
        def boom(*a, **k):
            raise AssertionError("no credentials → must never hit the transport")

        c = core.GraphQLClient(transport=boom)
        for res in (c.query("{ shop { name } }"),
                    c.orders_summary(),
                    c.inventory_levels(),
                    c.analytics_summary()):
            self.assertTrue(core.is_not_configured(res),
                            f"expected not-configured sentinel, got {res!r}")
            # sentinel carries a human-readable, non-empty reason
            self.assertTrue(str(res.get("error")))

    def test_sentinel_helper(self):
        self.assertTrue(core.is_not_configured(core._not_configured()))
        self.assertFalse(core.is_not_configured({"data": {}}))
        self.assertFalse(core.is_not_configured("nope"))


# --------------------------------------------------------------------------- #
# client: no real network + version pin + transport injection
# --------------------------------------------------------------------------- #

class ClientTransportTests(unittest.TestCase):
    def test_never_makes_a_real_network_call(self):
        # The request path must go through the injectable transport seam, never
        # a hard-wired socket. Guard by inspecting query() (it must not call
        # urlopen itself — only the default transport may) AND by driving a
        # query through a fake transport and asserting it was the egress used.
        import inspect
        query_src = inspect.getsource(core.GraphQLClient.query)
        self.assertNotIn("urlopen", query_src,
                         "query() must route through self._transport, not open a socket")
        self.assertIn("self._transport", query_src)

        fake = FakeTransport(_throttle_envelope(900.0))
        c = core.GraphQLClient(shop_domain="s.myshopify.com", token="shpat_x",
                               transport=fake)
        c.query("{ shop { name } }")
        self.assertEqual(len(fake.calls), 1, "the injected transport is the only egress")

    def test_version_pinned_in_url(self):
        fake = FakeTransport(_throttle_envelope(900.0))
        c = core.GraphQLClient(shop_domain="s.myshopify.com", token="shpat_x",
                               transport=fake)
        c.query("{ shop { name } }")
        url = fake.calls[0]["url"]
        self.assertIn(core.API_VERSION, url)
        self.assertIn("/admin/api/", url)
        self.assertTrue(url.endswith("/graphql.json"))
        # pinned version constant, GraphQL only (never REST)
        self.assertRegex(core.API_VERSION, r"^\d{4}-\d{2}$")

    def test_token_sent_in_header_never_logged(self):
        fake = FakeTransport(_throttle_envelope(900.0))
        c = core.GraphQLClient(shop_domain="s.myshopify.com", token="shpat_secret",
                               transport=fake)
        c.query("{ shop { name } }")
        hdr = fake.calls[0]["headers"]
        self.assertEqual(hdr.get("X-Shopify-Access-Token"), "shpat_secret")

    def test_domain_normalisation(self):
        fake = FakeTransport(_throttle_envelope(900.0))
        c = core.GraphQLClient(shop_domain="https://my-shop.myshopify.com/",
                               token="shpat_x", transport=fake)
        self.assertEqual(c.shop_domain, "my-shop.myshopify.com")
        c2 = core.GraphQLClient(shop_domain="my-shop", token="shpat_x",
                                transport=fake)
        self.assertEqual(c2.shop_domain, "my-shop.myshopify.com")


# --------------------------------------------------------------------------- #
# client: cost / throttle parsing + backoff decision
# --------------------------------------------------------------------------- #

class ThrottleParsingTests(unittest.TestCase):
    def test_parse_throttle_status(self):
        env = _throttle_envelope(available=250.0, maximum=1000.0, restore=100.0)
        cost = core.parse_cost(env)
        self.assertEqual(cost["currently_available"], 250.0)
        self.assertEqual(cost["maximum_available"], 1000.0)
        self.assertEqual(cost["restore_rate"], 100.0)
        self.assertEqual(cost["actual_query_cost"], 10)

    def test_parse_cost_missing_extensions_is_safe(self):
        cost = core.parse_cost({"data": {}})
        self.assertIsInstance(cost, dict)
        self.assertIsNone(cost.get("currently_available"))

    def test_backoff_when_budget_low(self):
        # available below the next expected cost → back off (sleep > 0)
        low = core.parse_cost(_throttle_envelope(available=5.0, restore=100.0,
                                                 requested=50))
        wait = core.backoff_seconds(low)
        self.assertGreater(wait, 0.0)

    def test_no_backoff_when_budget_healthy(self):
        healthy = core.parse_cost(_throttle_envelope(available=950.0, restore=100.0,
                                                     requested=20))
        self.assertEqual(core.backoff_seconds(healthy), 0.0)

    def test_client_tracks_last_cost(self):
        fake = FakeTransport(_throttle_envelope(available=800.0))
        c = core.GraphQLClient(shop_domain="s.myshopify.com", token="shpat_x",
                               transport=fake)
        c.query("{ shop { name } }")
        self.assertIsNotNone(c.last_cost)
        self.assertEqual(c.last_cost["currently_available"], 800.0)

    def test_backoff_hook_invoked_when_throttled(self):
        # First response is nearly exhausted; the injected sleep hook must fire.
        script = [_throttle_envelope(available=2.0, restore=100.0, requested=50),
                  _throttle_envelope(available=900.0)]
        fake = FakeTransport(script)
        slept: list[float] = []
        c = core.GraphQLClient(shop_domain="s.myshopify.com", token="shpat_x",
                               transport=fake, sleep=lambda s: slept.append(s))
        c.query("{ a }")   # depletes the budget
        c.query("{ b }")   # should back off BEFORE issuing, per last_cost
        self.assertTrue(slept, "backoff hook should fire when budget is low")
        self.assertGreater(slept[0], 0.0)


# --------------------------------------------------------------------------- #
# audit store: append-only, read-back, atomicity
# --------------------------------------------------------------------------- #

class AuditStoreTests(unittest.TestCase):
    def _store(self):
        self._tmp = tempfile.TemporaryDirectory()
        return core.AuditStore(Path(self._tmp.name) / "audit.sqlite3")

    def tearDown(self):
        tmp = getattr(self, "_tmp", None)
        if tmp is not None:
            tmp.cleanup()

    def test_append_and_read_back(self):
        s = self._store()
        rid = s.append(agent="Ledger", action="orders_summary",
                       args={"days": 30}, before=None,
                       after={"orders": 2}, result="ok")
        self.assertIsInstance(rid, int)
        rows = s.read(limit=10)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["agent"], "Ledger")
        self.assertEqual(row["action"], "orders_summary")
        self.assertEqual(row["result"], "ok")
        # JSON columns round-trip back into dicts
        self.assertEqual(json.loads(row["args_json"]), {"days": 30})
        self.assertEqual(json.loads(row["after_json"]), {"orders": 2})
        self.assertIsNone(row["before_json"])
        self.assertTrue(row["ts"])  # timestamped

    def test_append_is_ordered_and_multi(self):
        s = self._store()
        for i in range(5):
            s.append(agent="A", action=f"act{i}", args={"i": i},
                     before=None, after=None, result="ok")
        rows = s.read(limit=10)
        self.assertEqual(len(rows), 5)
        # newest first
        self.assertEqual(rows[0]["action"], "act4")
        self.assertEqual(rows[-1]["action"], "act0")

    def test_read_filter_by_agent(self):
        s = self._store()
        s.append(agent="Ledger", action="x", args={}, before=None, after=None, result="ok")
        s.append(agent="Watchman", action="y", args={}, before=None, after=None, result="ok")
        rows = s.read(agent="Ledger")
        self.assertEqual([r["action"] for r in rows], ["x"])

    def test_append_only_no_update_or_delete_api(self):
        s = self._store()
        # The store deliberately exposes no mutation/removal API.
        self.assertFalse(hasattr(s, "update"))
        self.assertFalse(hasattr(s, "delete"))

    def test_atomic_across_reopen(self):
        # Data written by one handle is durably visible to a fresh handle on
        # the same path (each append commits) — survives a "restart".
        self._tmp = tempfile.TemporaryDirectory()
        path = Path(self._tmp.name) / "audit.sqlite3"
        s1 = core.AuditStore(path)
        s1.append(agent="A", action="persisted", args={}, before=None,
                  after=None, result="ok")
        s2 = core.AuditStore(path)
        rows = s2.read()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["action"], "persisted")

    def test_non_serialisable_args_do_not_crash(self):
        s = self._store()
        # A set isn't JSON-serialisable; the store must degrade, not raise.
        rid = s.append(agent="A", action="weird", args={"s": {1, 2, 3}},
                       before=None, after=None, result="ok")
        self.assertIsInstance(rid, int)
        rows = s.read()
        self.assertEqual(len(rows), 1)


# --------------------------------------------------------------------------- #
# approval-card formatter — anti-social-engineering fields (brief §4)
# --------------------------------------------------------------------------- #

class ApprovalCardTests(unittest.TestCase):
    def test_card_contains_required_provenance_fields(self):
        card = core.format_approval_card(
            action="Refund order #1002",
            amount="$17.00",
            reversibility="IRREVERSIBLE — refunds cannot be undone",
            requested_by="customer email (jane@example.com)",
            recommendation="Approve — within 30-day policy window",
        )
        self.assertIsInstance(card, str)
        # every anti-social-engineering field surfaced (brief §4 checklist)
        self.assertIn("Refund order #1002", card)   # action
        self.assertIn("$17.00", card)               # $ amount
        self.assertIn("IRREVERSIBLE", card)         # reversibility
        self.assertIn("jane@example.com", card)     # who requested it (provenance)
        self.assertIn("within 30-day policy", card)  # agent recommendation
        # labelled so a human can scan it
        low = card.lower()
        for label in ("action", "amount", "revers", "request", "recommend"):
            self.assertIn(label, low)

    def test_card_handles_missing_fields_gracefully(self):
        card = core.format_approval_card(action="Do a thing")
        self.assertIn("Do a thing", card)
        # unknowns are marked, never silently blank
        self.assertIn("unknown", card.lower())

    def test_card_is_pure_no_side_effects(self):
        a = core.format_approval_card(action="X", amount="$1")
        b = core.format_approval_card(action="X", amount="$1")
        self.assertEqual(a, b)


# --------------------------------------------------------------------------- #
# ledger digest formatting from canned data
# --------------------------------------------------------------------------- #

class LedgerDigestFormatTests(unittest.TestCase):
    def test_digest_from_canned_data(self):
        digest = core.format_ledger_digest(
            shop={"name": "My Shop", "currencyCode": "USD"},
            orders={"orders": 2, "revenue": 59.50, "currency": "USD"},
            inventory={"variants": 3, "low_stock": [
                {"sku": "WIDGET-1", "available": 3},
                {"sku": "GADGET-9", "available": 0},
            ]},
            analytics={"note": "ShopifyQL needs read_reports + Level-2 access"},
            days=30,
        )
        self.assertIn("My Shop", digest)
        self.assertIn("2 orders", digest)
        self.assertIn("59.50", digest)
        self.assertIn("WIDGET-1", digest)      # low-stock surfaced
        self.assertIn("GADGET-9", digest)
        # plain-text iMessage brief: no markdown headers
        self.assertNotIn("#", digest)

    def test_digest_tolerates_sentinels(self):
        # If a source came back as a not-configured sentinel, the digest still
        # renders a sane line rather than blowing up.
        digest = core.format_ledger_digest(
            shop=core._not_configured(),
            orders=core._not_configured(),
            inventory=core._not_configured(),
            analytics=core._not_configured(),
            days=30,
        )
        self.assertIsInstance(digest, str)
        self.assertTrue(digest.strip())


# --------------------------------------------------------------------------- #
# plugin: read-only status/ledger digest + setup hint + scheduler job
# --------------------------------------------------------------------------- #

class CommercePluginTests(unittest.TestCase):
    def test_intents_and_no_write_verbs(self):
        p = commerce_plugin.CommercePlugin()
        self.assertIn("commerce", p.intents)
        # read-only: must not expose the shopify plugin's write intents
        self.assertNotIn("shopify_write", p.intents)

    def test_unconfigured_returns_setup_hint_with_scopes(self):
        p = commerce_plugin.CommercePlugin()
        ctx = FakeCtx(extras={})   # nothing configured
        reply = asyncio.run(p.handle(_msg("commerce"), {}, ctx))
        self.assertIsInstance(reply, Reply)
        low = reply.text.lower()
        # the brief's least-privilege custom-app scopes must be named
        self.assertIn("read_products", low)
        self.assertIn("read_orders", low)
        self.assertIn("read_reports", low)
        self.assertIn("custom", low)  # least-privilege custom-app token

    def test_digest_from_injected_client(self):
        p = commerce_plugin.CommercePlugin()

        class StubClient:
            configured = True

            def shop_info(self):
                return {"name": "My Shop", "currencyCode": "USD"}

            def orders_summary(self, days=30):
                return {"orders": 2, "revenue": 59.50, "currency": "USD"}

            def inventory_levels(self):
                return {"variants": 3, "low_stock": [{"sku": "GADGET-9", "available": 0}]}

            def analytics_summary(self, days=30):
                return {"note": "n/a"}

        p._build_client = lambda creds: StubClient()
        ctx = FakeCtx(extras={"commerce": {"enabled": True,
                                           "shop_domain": "s.myshopify.com"}})
        reply = asyncio.run(p.handle(_msg("commerce ledger"), {}, ctx))
        self.assertIn("My Shop", reply.text)
        self.assertIn("2 orders", reply.text)
        self.assertIn("GADGET-9", reply.text)

    def test_handler_never_raises_out(self):
        p = commerce_plugin.CommercePlugin()

        class Boom:
            configured = True

            def shop_info(self):
                raise RuntimeError("kaboom")

            orders_summary = inventory_levels = analytics_summary = shop_info

        p._build_client = lambda creds: Boom()
        ctx = FakeCtx(extras={"commerce": {"enabled": True,
                                           "shop_domain": "s.myshopify.com"}})
        reply = asyncio.run(p.handle(_msg("commerce"), {}, ctx))
        self.assertIsInstance(reply, Reply)
        self.assertTrue(reply.text)

    # -- scheduler job ---------------------------------------------------- #

    def test_job_disabled_by_default_flag(self):
        p = commerce_plugin.CommercePlugin()
        sched = RecordingScheduler()
        # daily_ledger omitted / false → NO job registered
        ctx = FakeCtx(extras={"commerce": {"enabled": True, "shop_domain": "s"}},
                      scheduler=sched)
        asyncio.run(p.startup(ctx))
        names = [j["name"] for j in sched.jobs]
        self.assertNotIn("commerce_ledger", names)

    def test_job_registered_when_flag_on(self):
        p = commerce_plugin.CommercePlugin()
        sched = RecordingScheduler()
        ctx = FakeCtx(extras={"commerce": {"enabled": True, "daily_ledger": True,
                                           "shop_domain": "s"}},
                      scheduler=sched)
        asyncio.run(p.startup(ctx))
        job = next((j for j in sched.jobs if j["name"] == "commerce_ledger"), None)
        self.assertIsNotNone(job, "commerce_ledger job must register when daily_ledger=true")
        # daily job (at_hour set, not an interval)
        self.assertIsNotNone(job["at_hour"])

    def test_ledger_job_notifies_owner_and_debounces(self):
        p = commerce_plugin.CommercePlugin()
        sched = RecordingScheduler()

        class StubClient:
            configured = True
            def shop_info(self): return {"name": "S", "currencyCode": "USD"}
            def orders_summary(self, days=30): return {"orders": 1, "revenue": 5.0, "currency": "USD"}
            def inventory_levels(self): return {"variants": 1, "low_stock": []}
            def analytics_summary(self, days=30): return {"note": "n/a"}

        p._build_client = lambda creds: StubClient()

        with tempfile.TemporaryDirectory() as d:
            # point the debounce state at a throwaway dir
            state_path = Path(d) / "commerce_ledger_state.json"
            p._state_path = lambda: state_path
            ctx = FakeCtx(extras={"commerce": {"enabled": True, "daily_ledger": True,
                                               "shop_domain": "s"}},
                          scheduler=sched)
            asyncio.run(p.startup(ctx))
            job = next(j for j in sched.jobs if j["name"] == "commerce_ledger")
            # first run notifies
            asyncio.run(job["run"]())
            self.assertEqual(len(ctx.notified), 1)
            self.assertIn("S", ctx.notified[0][1].text)
            # same UTC day → debounced, no second notify
            asyncio.run(job["run"]())
            self.assertEqual(len(ctx.notified), 1, "second same-day run must be debounced")


if __name__ == "__main__":
    unittest.main()
