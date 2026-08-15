"""Billy's Corner (Clover POS) plugin — offline tests against a fake client.

Nothing here touches the network, the real DATA/ dir, or a brain: the fake
context's `brain` raises on ANY attribute access, which is how the "zero brain
calls for anything a query can answer" rule is enforced rather than hoped for.

What is pinned:
  * the day summary excludes a SOFT-DELETED order (Clover keeps returning
    deleted records with a `deletedTime`) and a VOIDED payment;
  * the 4am business-day boundary — a 1:15am ticket belongs to the previous
    day, and the day window runs 4am → 4am;
  * the low-stock alert is debounced per item, and an item that recovers
    loses its cooldown;
  * the labor loop survives the 404 Clover returns for an employee with no
    shifts, and reads `in_time`/`out_time` in snake_case;
  * a disabled plugin registers NO scheduler jobs;
  * long ranges are chunked under the 90-day silent-truncation ceiling;
  * a missing/half-written cloverapi degrades to a message, not a crash.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_billys -v
"""

from __future__ import annotations

import asyncio
import datetime as _dt
import tempfile
import unittest
from pathlib import Path
from zoneinfo import ZoneInfo

from ymir.events import Message
from ymir.plugins import billys
from ymir.plugins.billys import BillysPlugin, ClientAdapter, ClientUnavailable

TZ = ZoneInfo("America/Chicago")
DAY_START = 4

#: captured before setUp zeroes it, so the real spacing is still asserted
REAL_SPACING = billys._EMPLOYEE_SPACING_S


def ms(y, mo, d, h, mi=0) -> int:
    return int(_dt.datetime(y, mo, d, h, mi, tzinfo=TZ).timestamp() * 1000)


# --------------------------------------------------------------------------- #
# fixtures
# --------------------------------------------------------------------------- #

def _li(name, price):
    return {"id": f"li-{name}-{price}", "name": name, "price": price}


ORDERS = [
    # lunch
    {"id": "o1", "total": 1500, "state": "paid", "createdTime": ms(2026, 7, 28, 12, 5),
     "lineItems": {"elements": [_li("Chicken Plate", 1200), _li("Sweet Tea", 300)]}},
    # dinner rush
    {"id": "o2", "total": 4000, "state": "paid", "createdTime": ms(2026, 7, 28, 18, 30),
     "lineItems": {"elements": [_li("Chicken Plate", 1200), _li("Ribs", 2800)]}},
    # 1:15am — still the 28th's business day with a 4am day start
    {"id": "o3", "total": 2500, "state": "paid", "createdTime": ms(2026, 7, 29, 1, 15),
     "lineItems": {"elements": [_li("Ribs", 2500)]}},
    # SOFT DELETED — Clover still returns it; it must not reach a total
    {"id": "o4", "total": 9999, "state": "paid", "createdTime": ms(2026, 7, 28, 13, 0),
     "deletedTime": ms(2026, 7, 28, 13, 5),
     "lineItems": {"elements": [_li("Ghost Combo", 9999)]}},
    # voided order
    {"id": "o5", "total": 5000, "state": "VOIDED", "createdTime": ms(2026, 7, 28, 19, 0),
     "lineItems": {"elements": [_li("Ribs", 5000)]}},
    # a week earlier, for the same-day-last-week comparison
    {"id": "p1", "total": 7000, "state": "paid", "createdTime": ms(2026, 7, 21, 18, 0),
     "lineItems": {"elements": [_li("Ribs", 7000)]}},
]

PAYMENTS = [
    {"id": "pay1", "amount": 1500, "tipAmount": 300, "result": "SUCCESS",
     "createdTime": ms(2026, 7, 28, 12, 6), "employee": {"id": "e1"}},
    {"id": "pay2", "amount": 4000, "tipAmount": 800, "result": "SUCCESS",
     "createdTime": ms(2026, 7, 28, 18, 31), "employee": {"id": "e2"}},
    # VOIDED — must not count toward collected or tips
    {"id": "pay3", "amount": 2500, "tipAmount": 500, "result": "SUCCESS",
     "voided": True, "createdTime": ms(2026, 7, 29, 1, 16), "employee": {"id": "e1"}},
    # failed auth
    {"id": "pay4", "amount": 9999, "tipAmount": 999, "result": "FAILED",
     "createdTime": ms(2026, 7, 28, 14, 0), "employee": {"id": "e1"}},
    # tips for the employee whose shift lookup 404s
    {"id": "pay5", "amount": 0, "tipAmount": 250, "result": "SUCCESS",
     "createdTime": ms(2026, 7, 28, 20, 0), "employee": {"id": "e3"}},
]


class NotFound(Exception):
    """Stand-in for whatever the client raises on an HTTP 404."""

    def __init__(self, msg="404 Not Found"):
        super().__init__(msg)
        self.status = 404


class FakeClover:
    """The surface ymir/cloverapi.py is expected to expose."""

    def __init__(self, orders=None, payments=None, employees=None,
                 shifts=None, low_stock=None):
        self._orders = list(ORDERS if orders is None else orders)
        self._payments = list(PAYMENTS if payments is None else payments)
        self._employees = employees if employees is not None else [
            {"id": "e1", "name": "Jane"},
            {"id": "e2", "name": "Marcus"},
            {"id": "e3", "name": "Nobody"},
        ]
        self._shifts = shifts if shifts is not None else {}
        self._low_stock = list(low_stock or [])
        self.calls: list[tuple] = []

    def _range(self, rows, start, end):
        self.calls.append(("range", start, end))
        return {"elements": [r for r in rows
                             if start <= int(r.get("createdTime", 0)) <= end]}

    def orders(self, start, end):
        self.calls.append(("orders", start, end))
        return self._range(self._orders, start, end)

    def payments(self, start, end):
        self.calls.append(("payments", start, end))
        return self._range(self._payments, start, end)

    def employees(self):
        self.calls.append(("employees",))
        return {"elements": list(self._employees)}

    def shifts(self, employee_id, start, end):
        self.calls.append(("shifts", employee_id, start, end))
        if employee_id not in self._shifts:
            raise NotFound(f"404 no shifts for {employee_id}")
        return {"elements": list(self._shifts[employee_id])}

    def low_stock_items(self):
        self.calls.append(("low_stock_items",))
        return {"elements": list(self._low_stock)}


# --------------------------------------------------------------------------- #
# fake context
# --------------------------------------------------------------------------- #

class FakeTasks:
    async def run_sync(self, fn, *a, **kw):
        return fn(*a, **kw)


class FakeScheduler:
    def __init__(self):
        self.jobs = []

    def register(self, name, run, every_hours=None, at_hour=None):
        self.jobs.append({"name": name, "run": run,
                          "every_hours": every_hours, "at_hour": at_hour})


class FakeIMessage:
    chat_identifier = "me"


class FakeConfig:
    imessage = FakeIMessage()


class NoBrain:
    """Any attribute touch is a test failure: this feature answers from data."""

    def __getattr__(self, item):
        raise AssertionError(
            f"billys must not call the brain (touched brain.{item})"
        )


class FakeCtx:
    def __init__(self, notify, extras):
        self.extras = extras
        self.tasks = FakeTasks()
        self.notify = notify
        self.scheduler = FakeScheduler()
        self.config = FakeConfig()
        self.brain = NoBrain()


def _cfg_block(**over):
    block = {
        "enabled": True,
        "merchant_id": "MERCH123",
        "token_ref": "env:BILLYS_TEST_TOKEN",
        "timezone": "America/Chicago",
        "day_start_hour": DAY_START,
        "summary_hour": 3,
        "low_stock_threshold": 3,
        "low_stock_check_hours": 6,
        "low_stock_cooldown_hours": 72,
    }
    block.update(over)
    return {"billys": block}


class BillysBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        d = Path(self._tmp.name)
        self._orig_summary = billys.STATE_SUMMARY
        self._orig_lowstock = billys.STATE_LOWSTOCK
        self._orig_now = billys._now_ms
        self._orig_spacing = billys._EMPLOYEE_SPACING_S
        billys.STATE_SUMMARY = d / "summary.json"
        billys.STATE_LOWSTOCK = d / "lowstock.json"
        billys._EMPLOYEE_SPACING_S = 0.0  # keep the suite fast
        self.sent: list[str] = []

        async def notify(chat, reply):
            self.sent.append(reply.text)

        self.notify = notify
        self.plugin = BillysPlugin()
        self.client = FakeClover()
        # inject the fake client through the plugin's seam
        self.plugin._client = lambda cfg: ClientAdapter(self.client)

    def tearDown(self):
        billys.STATE_SUMMARY = self._orig_summary
        billys.STATE_LOWSTOCK = self._orig_lowstock
        billys._now_ms = self._orig_now
        billys._EMPLOYEE_SPACING_S = self._orig_spacing
        self._tmp.cleanup()

    def ctx(self, **over):
        return FakeCtx(self.notify, _cfg_block(**over))

    def freeze(self, at_ms: int):
        billys._now_ms = lambda: at_ms


# --------------------------------------------------------------------------- #
# 1. the day summary: soft-deleted order out, voided payment out
# --------------------------------------------------------------------------- #

class SummaryMathTest(BillysBase):
    def _summary(self):
        start, end = billys._day_window(_dt.date(2026, 7, 28), TZ, DAY_START)
        orders = billys._rows(self.client.orders(start, end))
        payments = billys._rows(self.client.payments(start, end))
        return billys.compute_summary(orders, payments, TZ, DAY_START)

    def test_gross_excludes_soft_deleted_and_voided_orders(self):
        s = self._summary()
        # 1500 + 4000 + 2500; the 9999 soft-delete and the 5000 void are out
        self.assertEqual(s["gross_cents"], 8000)
        self.assertEqual(s["tickets"], 3)
        self.assertEqual(s["excluded_orders"], 2)

    def test_soft_deleted_order_items_are_not_in_top_sellers(self):
        names = [r["name"] for r in self._summary()["top_items"]]
        self.assertNotIn("Ghost Combo", names)

    def test_average_ticket(self):
        self.assertEqual(self._summary()["avg_ticket_cents"], 8000 // 3)

    def test_voided_and_failed_payments_do_not_count(self):
        s = self._summary()
        # pay3 is voided ($25 + $5 tip) and pay4 failed ($99.99 + $9.99 tip)
        self.assertEqual(s["collected_cents"], 1500 + 4000 + 0)
        self.assertEqual(s["tips_cents"], 300 + 800 + 250)
        self.assertEqual(s["payments"], 3)
        self.assertEqual(s["excluded_payments"], 2)
        # the voided payment's tip must not be credited to that employee either
        self.assertEqual(s["tips_by_employee"]["e1"]["tips"], 300)

    def test_best_and_worst_hour_use_local_time(self):
        s = self._summary()
        self.assertEqual(s["best_hour"], (18, 4000))
        self.assertEqual(s["worst_hour"], (12, 1500))

    def test_top_items_ranked_by_quantity_then_revenue(self):
        top = self._summary()["top_items"]
        # Ribs and Chicken Plate both sold 2; Ribs brought more money, so it
        # leads. The single Sweet Tea comes last.
        self.assertEqual((top[0]["name"], top[0]["qty"], top[0]["cents"]),
                         ("Ribs", 2, 5300))
        self.assertEqual((top[1]["name"], top[1]["qty"], top[1]["cents"]),
                         ("Chicken Plate", 2, 2400))
        self.assertEqual(top[-1]["name"], "Sweet Tea")

    def test_nested_line_item_cap_is_detected(self):
        big = {"id": "big", "total": 10000, "state": "paid",
               "createdTime": ms(2026, 7, 28, 12, 0),
               "lineItems": {"elements": [_li(f"i{n}", 100) for n in range(100)]}}
        s = billys.compute_summary([big], [], TZ, DAY_START)
        self.assertEqual(s["item_capped_orders"], 1)
        self.assertIn("100-line-item cap", billys.format_summary(s, "today"))

    def test_report_text_shows_the_money(self):
        s = self._summary()
        text = billys.format_summary(s, "Tue Jul 28")
        self.assertIn("$80.00", text)
        self.assertIn("3 tickets", text)
        self.assertIn("Chicken Plate", text)
        self.assertNotIn("Ghost Combo", text)


# --------------------------------------------------------------------------- #
# 2. the 4am business day
# --------------------------------------------------------------------------- #

class BusinessDayTest(BillysBase):
    def test_after_midnight_belongs_to_the_previous_day(self):
        self.assertEqual(
            billys._business_date(ms(2026, 7, 29, 1, 15), TZ, 4),
            _dt.date(2026, 7, 28),
        )

    def test_boundary_is_exclusive_at_the_start_hour(self):
        self.assertEqual(billys._business_date(ms(2026, 7, 29, 3, 59), TZ, 4),
                         _dt.date(2026, 7, 28))
        self.assertEqual(billys._business_date(ms(2026, 7, 29, 4, 0), TZ, 4),
                         _dt.date(2026, 7, 29))

    def test_window_runs_4am_to_4am(self):
        start, end = billys._day_window(_dt.date(2026, 7, 28), TZ, 4)
        self.assertEqual(start, ms(2026, 7, 28, 4))
        self.assertEqual(end, ms(2026, 7, 29, 4))

    def test_late_night_ticket_lands_in_the_right_day(self):
        start, end = billys._day_window(_dt.date(2026, 7, 28), TZ, 4)
        late = ms(2026, 7, 29, 1, 15)
        self.assertTrue(start <= late < end)
        # and NOT in the next day's window
        n_start, _ = billys._day_window(_dt.date(2026, 7, 29), TZ, 4)
        self.assertLess(late, n_start)

    def test_midnight_start_still_works(self):
        self.assertEqual(billys._business_date(ms(2026, 7, 29, 1, 15), TZ, 0),
                         _dt.date(2026, 7, 29))

    def test_summary_for_the_4am_day_picks_up_the_1am_ticket(self):
        self.freeze(ms(2026, 7, 29, 3, 0))
        ctx = self.ctx()
        plan = billys.parse_question("today so far", TZ, DAY_START, billys._now_ms())
        text = asyncio.run(self.plugin.sales_report(
            ctx, ClientAdapter(self.client), self.plugin._cfg(ctx), plan
        ))
        self.assertIn("$80.00", text)  # includes the 1:15am $25 ticket
        self.assertIn("3 tickets", text)


# --------------------------------------------------------------------------- #
# 3. low stock + debounce
# --------------------------------------------------------------------------- #

LOW = [
    {"id": "i1", "name": "Wings", "itemStock": {"quantity": 2, "stockAlertThreshold": 5}},
    {"id": "i2", "name": "Buns", "itemStock": {"quantity": 0, "stockAlertThreshold": 4}},
]


class LowStockTest(BillysBase):
    def setUp(self):
        super().setUp()
        self.client = FakeClover(low_stock=LOW)
        self.plugin._client = lambda cfg: ClientAdapter(self.client)

    def sweep(self, ctx=None):
        asyncio.run(self.plugin.low_stock_sweep(ctx or self.ctx()))

    def test_alerts_once_then_debounces(self):
        ctx = self.ctx()
        self.sweep(ctx)
        self.assertEqual(len(self.sent), 1, self.sent)
        self.assertIn("Wings", self.sent[0])
        self.assertIn("Buns", self.sent[0])

        for _ in range(5):
            self.sweep(ctx)
        self.assertEqual(len(self.sent), 1,
                         f"same items must not nag every sweep: {self.sent}")

    def test_alerts_again_after_the_cooldown(self):
        ctx = self.ctx()
        self.sweep(ctx)
        self.assertEqual(len(self.sent), 1)

        state = billys._load_state(billys.STATE_LOWSTOCK)
        for rec in state["items"].values():
            rec["ts"] = rec["ts"] - (73 * 3600)  # cooldown is 72h
        billys._save_state(billys.STATE_LOWSTOCK, state)

        self.sweep(ctx)
        self.assertEqual(len(self.sent), 2)

    def test_a_new_item_going_low_alerts_immediately(self):
        ctx = self.ctx()
        self.sweep(ctx)
        self.client._low_stock.append(
            {"id": "i3", "name": "Slaw", "itemStock": {"quantity": 1,
                                                       "stockAlertThreshold": 6}}
        )
        self.sweep(ctx)
        self.assertEqual(len(self.sent), 2)
        self.assertIn("Slaw", self.sent[1])
        self.assertNotIn("Wings", self.sent[1])  # still inside its cooldown

    def test_recovered_item_loses_its_cooldown(self):
        ctx = self.ctx()
        self.sweep(ctx)
        self.client._low_stock = []          # restocked
        self.sweep(ctx)
        self.client._low_stock = list(LOW)   # low again, well inside 72h
        self.sweep(ctx)
        self.assertEqual(len(self.sent), 2)
        self.assertIn("Wings", self.sent[1])

    def test_send_failure_is_retried_next_sweep(self):
        async def boom(chat, reply):
            raise RuntimeError("imessage down")

        ctx = FakeCtx(boom, _cfg_block())
        asyncio.run(self.plugin.low_stock_sweep(ctx))  # swallowed, not raised
        ctx.notify = self.notify
        asyncio.run(self.plugin.low_stock_sweep(ctx))
        self.assertEqual(len(self.sent), 1, "a failed send must not be marked delivered")

    def test_deleted_items_are_ignored(self):
        self.client._low_stock = [
            dict(LOW[0], deletedTime=ms(2026, 7, 28, 9)),
        ]
        self.sweep()
        self.assertEqual(self.sent, [])

    def test_falls_back_to_local_filtering_without_the_low_stock_endpoint(self):
        class NoFilterClient(FakeClover):
            low_stock_items = None  # the April-2026 filter isn't available

            def items(self):
                return {"elements": [
                    {"id": "i1", "name": "Wings", "itemStock": {"quantity": 2}},
                    {"id": "i9", "name": "Plenty", "itemStock": {"quantity": 400}},
                ]}

        adapter = ClientAdapter(NoFilterClient())
        rows = self.plugin._low_items(adapter, 3)
        self.assertEqual([r["name"] for r in rows], ["Wings"])


# --------------------------------------------------------------------------- #
# 4. labor + tips, including the 404-means-no-shifts case
# --------------------------------------------------------------------------- #

class LaborTest(BillysBase):
    def setUp(self):
        super().setUp()
        self.client = FakeClover(shifts={
            # snake_case in an otherwise camelCase API
            "e1": [{"id": "s1", "in_time": ms(2026, 7, 28, 10, 0),
                    "out_time": ms(2026, 7, 28, 18, 0)}],
            # e2 works a shift that is still open (no out_time)
            "e2": [{"id": "s2", "in_time": ms(2026, 7, 28, 16, 0)}],
            # e3 is absent from the mapping entirely -> the client raises 404
        })
        self.plugin._client = lambda cfg: ClientAdapter(self.client)

    def _report(self, now=ms(2026, 7, 29, 2, 0)):
        self.freeze(now)
        ctx = self.ctx()
        cfg = self.plugin._cfg(ctx)
        plan = billys.parse_question("labor and tips", TZ, DAY_START, billys._now_ms())
        return asyncio.run(self.plugin.labor_report(
            ctx, ClientAdapter(self.client), cfg, plan
        ))

    def test_404_for_an_employee_with_no_shifts_is_not_an_error(self):
        text = self._report()
        self.assertNotIn("snag", text)
        self.assertNotIn("failed", text)
        self.assertIn("Jane", text)

    def test_hours_from_snake_case_in_time(self):
        self.assertIn("Jane — 8.0h", self._report())

    def test_open_shift_is_counted_up_to_now_and_flagged(self):
        text = self._report(now=ms(2026, 7, 28, 20, 0))
        self.assertIn("Marcus — 4.0h", text)
        self.assertIn("still clocked in", text)

    def test_tips_join_by_employee(self):
        text = self._report()
        self.assertIn("$3.00 tips", text)   # Jane, voided $5 tip excluded
        self.assertIn("$8.00 tips", text)   # Marcus

    def test_employee_with_tips_but_a_404_shift_still_appears(self):
        text = self._report()
        self.assertIn("Nobody — 0.0h, $2.50 tips", text)

    def test_totals_and_sales_per_hour(self):
        text = self._report()
        self.assertIn("Total 18.0h", text)  # 8h + 10h (16:00 -> 02:00 window end)
        self.assertIn("Sales per labor hour", text)

    def test_requests_are_spaced_to_respect_the_rate_limit(self):
        self.assertGreaterEqual(
            REAL_SPACING, 0.25,
            "per-employee shift calls must be spaced >=250ms (16 req/s per token)",
        )

    def test_a_merchant_wide_shift_endpoint_is_used_in_one_call(self):
        """A client that offers `shifts_in_range(start, end)` avoids the loop
        entirely — one request, so no rate-limit exposure at all."""

        class RangeShifts(FakeClover):
            shifts = None  # no per-employee endpoint

            def shifts_in_range(self, start, end):
                self.calls.append(("shifts_in_range", start, end))
                return [
                    {"id": "s1", "employee": {"id": "e1"},
                     "in_time": ms(2026, 7, 28, 10, 0),
                     "out_time": ms(2026, 7, 28, 18, 0)},
                ]

        self.client = RangeShifts()
        text = self._report()
        self.assertIn("Jane — 8.0h", text)
        self.assertEqual(
            sum(1 for c in self.client.calls if c[0] == "shifts_in_range"), 1
        )

    def test_a_client_with_no_shift_operation_says_so(self):
        class NoShifts(FakeClover):
            shifts = None

        self.client = NoShifts()
        self.assertIn("Can't read shifts", self._report())

    def test_one_shift_lookup_failure_does_not_sink_the_report(self):
        class Flaky(FakeClover):
            def shifts(self, employee_id, start, end):
                if employee_id == "e2":
                    raise RuntimeError("500 server error")
                return super().shifts(employee_id, start, end)

        self.client = Flaky(shifts={
            "e1": [{"id": "s1", "in_time": ms(2026, 7, 28, 10, 0),
                    "out_time": ms(2026, 7, 28, 18, 0)}],
        })
        text = self._report()
        self.assertIn("Jane", text)
        self.assertIn("1 employee lookup(s) failed", text)


# --------------------------------------------------------------------------- #
# 5. jobs: none when disabled
# --------------------------------------------------------------------------- #

class StartupTest(BillysBase):
    def test_disabled_registers_no_jobs(self):
        ctx = self.ctx(enabled=False)
        asyncio.run(self.plugin.startup(ctx))
        self.assertEqual(ctx.scheduler.jobs, [])

    def test_enabled_without_a_merchant_id_registers_no_jobs(self):
        ctx = self.ctx(merchant_id="")
        asyncio.run(self.plugin.startup(ctx))
        self.assertEqual(ctx.scheduler.jobs, [])

    def test_missing_config_block_registers_no_jobs(self):
        ctx = FakeCtx(self.notify, {})
        asyncio.run(self.plugin.startup(ctx))
        self.assertEqual(ctx.scheduler.jobs, [])

    def test_armed_registers_the_summary_and_low_stock_jobs(self):
        ctx = self.ctx(summary_hour=3, low_stock_check_hours=6)
        asyncio.run(self.plugin.startup(ctx))
        names = {j["name"]: j for j in ctx.scheduler.jobs}
        self.assertEqual(set(names), {"billys_nightly_summary", "billys_low_stock"})
        self.assertEqual(names["billys_nightly_summary"]["at_hour"], 3)
        self.assertEqual(names["billys_low_stock"]["every_hours"], 6.0)

    def test_disabled_handle_explains_itself(self):
        ctx = self.ctx(enabled=False)
        reply = asyncio.run(self.plugin.handle(
            Message(chat_id="me", text="how did we do today", source="imessage"),
            {}, ctx,
        ))
        self.assertIn("enabled", reply.text)


# --------------------------------------------------------------------------- #
# 6. the nightly summary job
# --------------------------------------------------------------------------- #

class NightlySummaryTest(BillysBase):
    def test_reports_the_business_day_in_progress_and_debounces(self):
        self.freeze(ms(2026, 7, 29, 3, 0))  # 3am, before the 4am rollover
        ctx = self.ctx()
        asyncio.run(self.plugin.nightly_summary(ctx))
        self.assertEqual(len(self.sent), 1, self.sent)
        text = self.sent[0]
        self.assertIn("Jul 28", text)
        self.assertIn("$80.00", text)
        # same-day-last-week comparison: $70.00 on Jul 21
        self.assertIn("$70.00", text)
        self.assertIn("+14.3%", text)

        asyncio.run(self.plugin.nightly_summary(ctx))
        self.assertEqual(len(self.sent), 1, "the summary must send once per day")

    def test_a_client_failure_never_raises_out_of_the_job(self):
        def boom(cfg):
            raise ClientUnavailable("no token yet")

        self.plugin._client = boom
        self.freeze(ms(2026, 7, 29, 3, 0))
        asyncio.run(self.plugin.nightly_summary(self.ctx()))  # must not raise
        self.assertEqual(self.sent, [])

    def test_an_unexpected_error_never_raises_out_of_the_job(self):
        class Broken(FakeClover):
            def orders(self, start, end):
                raise RuntimeError("clover exploded")

        self.client = Broken()
        self.plugin._client = lambda cfg: ClientAdapter(self.client)
        self.freeze(ms(2026, 7, 29, 3, 0))
        asyncio.run(self.plugin.nightly_summary(self.ctx()))
        self.assertEqual(self.sent, [])


# --------------------------------------------------------------------------- #
# 7. the 90-day silent truncation
# --------------------------------------------------------------------------- #

class ChunkingTest(BillysBase):
    def test_a_long_range_is_split_under_the_90_day_ceiling(self):
        ctx = self.ctx()
        start = ms(2026, 1, 1, 4)
        end = ms(2026, 7, 29, 4)  # ~210 days
        asyncio.run(self.plugin._fetch_range(
            ctx, ClientAdapter(self.client), "orders", start, end
        ))
        windows = [(a, b) for (kind, a, b) in self.client.calls if kind == "orders"]
        self.assertGreaterEqual(len(windows), 3)
        for a, b in windows:
            self.assertLessEqual(b - a, 90 * billys.MS_PER_DAY,
                                 "a window may never reach Clover's 90-day cap")
        # contiguous and complete — no silently dropped days
        self.assertEqual(windows[0][0], start)
        self.assertEqual(windows[-1][1], end - 1)
        for prev, nxt in zip(windows, windows[1:]):
            self.assertEqual(prev[1] + 1, nxt[0])

    def test_half_open_business_window_excludes_the_next_day_boundary(self):
        start = ms(2026, 7, 28, 4)
        end = ms(2026, 7, 29, 4)
        client = FakeClover(orders=[
            {"id": "inside", "total": 100, "state": "paid",
             "createdTime": end - 1},
            {"id": "next-day", "total": 200, "state": "paid",
             "createdTime": end},
        ])
        rows = asyncio.run(self.plugin._fetch_range(
            self.ctx(), ClientAdapter(client), "orders", start, end))
        self.assertEqual([r["id"] for r in rows], ["inside"])
        self.assertEqual(
            [(a, b) for kind, a, b in client.calls if kind == "orders"],
            [(start, end - 1)])

    def test_chunk_overlap_is_deduped_by_id(self):
        class Repeats(FakeClover):
            def orders(self, start, end):
                self.calls.append(("orders", start, end))
                return {"elements": [{"id": "dupe", "total": 100, "state": "paid",
                                      "createdTime": start}]}

        client = Repeats()
        rows = asyncio.run(self.plugin._fetch_range(
            self.ctx(), ClientAdapter(client), "orders",
            ms(2026, 1, 1, 4), ms(2026, 7, 29, 4),
        ))
        self.assertEqual(len(rows), 1)


# --------------------------------------------------------------------------- #
# 8. question parsing — deterministic, no brain
# --------------------------------------------------------------------------- #

class ParsingTest(BillysBase):
    NOW = ms(2026, 7, 29, 14, 0)  # a Wednesday

    def parse(self, text):
        return billys.parse_question(text, TZ, DAY_START, self.NOW)

    def test_today_so_far_is_partial_and_ends_now(self):
        p = self.parse("how are we doing today so far")
        self.assertEqual(p["mode"], "sales")
        self.assertTrue(p["partial"])
        self.assertEqual(p["start"], ms(2026, 7, 29, 4))
        self.assertEqual(p["end"], self.NOW)

    def test_this_week(self):
        p = self.parse("how's this week looking")
        self.assertEqual(p["start"], ms(2026, 7, 27, 4))  # Monday
        self.assertEqual(p["end"], self.NOW)
        self.assertIsNotNone(p["compare"])

    def test_last_month_is_a_full_calendar_month(self):
        p = self.parse("what did we do last month")
        self.assertEqual(p["start"], ms(2026, 6, 1, 4))
        self.assertEqual(p["end"], ms(2026, 7, 1, 4))
        self.assertFalse(p["partial"])

    def test_compared_to_last_tuesday(self):
        p = self.parse("how did we do compared to last Tuesday")
        self.assertEqual(p["start"], ms(2026, 7, 29, 4))       # today
        self.assertEqual(p["compare"]["start"], ms(2026, 7, 28, 4))  # Tuesday
        self.assertEqual(p["compare"]["end"], ms(2026, 7, 29, 4))

    def test_a_bare_weekday_reports_that_day_against_the_week_before(self):
        p = self.parse("how was last saturday")
        self.assertEqual(p["start"], ms(2026, 7, 25, 4))
        self.assertEqual(p["compare"]["start"], ms(2026, 7, 18, 4))

    def test_yesterday(self):
        p = self.parse("yesterday's numbers")
        self.assertEqual(p["start"], ms(2026, 7, 28, 4))
        self.assertEqual(p["end"], ms(2026, 7, 29, 4))

    def test_what_is_selling_routes_to_items(self):
        self.assertEqual(self.parse("what's selling")["mode"], "items")
        self.assertEqual(self.parse("top items this week")["mode"], "items")

    def test_labor_and_low_stock_modes(self):
        self.assertEqual(self.parse("what did we pay in labor")["mode"], "labor")
        self.assertEqual(self.parse("how much did we make in tips")["mode"], "labor")
        self.assertEqual(self.parse("what's running low")["mode"], "lowstock")

    def test_handle_answers_without_touching_the_brain(self):
        self.freeze(ms(2026, 7, 29, 3, 0))
        ctx = self.ctx()  # ctx.brain raises on any attribute access
        reply = asyncio.run(self.plugin.handle(
            Message(chat_id="me", text="how did we do today", source="imessage"),
            {}, ctx,
        ))
        self.assertIn("$80.00", reply.text)

    def test_what_is_selling_end_to_end(self):
        self.freeze(ms(2026, 7, 29, 3, 0))
        reply = asyncio.run(self.plugin.handle(
            Message(chat_id="me", text="what's selling today", source="imessage"),
            {}, self.ctx(),
        ))
        self.assertIn("Chicken Plate ×2", reply.text)


# --------------------------------------------------------------------------- #
# 9. the client is written in parallel — degrade, never crash
# --------------------------------------------------------------------------- #

class DefensiveClientTest(BillysBase):
    def test_missing_cloverapi_module_degrades_to_a_message(self):
        orig = billys._clover
        billys._clover = None
        try:
            with self.assertRaises(ClientUnavailable):
                billys.build_client({"merchant_id": "M", "sandbox": False}, "tok")
        finally:
            billys._clover = orig

    def test_missing_operation_names_itself(self):
        class Half:
            def orders(self, a, b):
                return []

        adapter = ClientAdapter(Half())
        self.assertTrue(adapter.has("orders"))
        self.assertFalse(adapter.has("shifts"))
        with self.assertRaises(ClientUnavailable) as cm:
            adapter.call("shifts", "e1", 0, 1)
        self.assertIn("shifts", str(cm.exception))

    def test_handle_reports_an_unavailable_client_instead_of_raising(self):
        def boom(cfg):
            raise ClientUnavailable("ymir/cloverapi.py isn't available")

        self.plugin._client = boom
        reply = asyncio.run(self.plugin.handle(
            Message(chat_id="me", text="sales today", source="imessage"),
            {}, self.ctx(),
        ))
        self.assertIn("isn't wired up yet", reply.text)

    def test_a_missing_payments_endpoint_still_yields_a_sales_total(self):
        class NoPayments(FakeClover):
            payments = None

        self.freeze(ms(2026, 7, 29, 3, 0))
        ctx = self.ctx()
        plan = billys.parse_question("today", TZ, DAY_START, billys._now_ms())
        text = asyncio.run(self.plugin.sales_report(
            ctx, ClientAdapter(NoPayments()), self.plugin._cfg(ctx), plan
        ))
        self.assertIn("$80.00", text)
        self.assertNotIn("Tips", text)

    def test_the_real_cloverapi_surface_resolves(self):
        """Integration guard against the client written in parallel.

        Constructs nothing over the network: both credentials are supplied, so
        the client never shells out to the Keychain and never opens a socket.
        Skipped if that module isn't present, which is exactly the degrade
        path the rest of this class covers.
        """
        try:
            from ymir import cloverapi
        except Exception:  # pragma: no cover - module is another agent's
            self.skipTest("ymir/cloverapi.py not present")
        adapter = ClientAdapter(
            cloverapi.CloverClient(merchant_id="M", token="t")
        )
        for op in ("orders", "payments", "items", "low_stock_items",
                   "employees", "merchant"):
            self.assertTrue(adapter.has(op), f"client exposes no {op} operation")
        mode, fn = adapter.shift_source()
        self.assertIn(mode, ("range", "per_employee"))
        self.assertIsNotNone(fn)

    def test_arity_tells_the_two_shift_shapes_apart(self):
        class PerEmployee:
            def shifts(self, employee_id, start, end):
                return []

        class MerchantWide:
            def shifts(self, start, end):
                return []

        self.assertEqual(ClientAdapter(PerEmployee()).shift_source()[0],
                         "per_employee")
        self.assertEqual(ClientAdapter(MerchantWide()).shift_source()[0], "range")

    def test_discovery_still_finds_the_plugin(self):
        from ymir.plugins.base import Plugin as _P
        self.assertTrue(issubclass(BillysPlugin, _P))
        self.assertEqual(BillysPlugin().intents, ("billys", "clover", "possales"))

    def test_config_defaults_are_safe(self):
        cfg = self.plugin._cfg(FakeCtx(self.notify, {}))
        self.assertFalse(cfg["enabled"])
        self.assertEqual(cfg["merchant_id"], "")
        self.assertEqual(cfg["day_start_hour"], 4)

    def test_only_exact_true_enables_or_selects_sandbox(self):
        for value in (False, None, 0, "false", "true", 1):
            with self.subTest(value=value):
                cfg = self.plugin._cfg(self.ctx(
                    enabled=value, sandbox=value))
                self.assertFalse(cfg["enabled"])
                self.assertFalse(cfg["sandbox"])
        cfg = self.plugin._cfg(self.ctx(enabled=True, sandbox=True))
        self.assertTrue(cfg["enabled"])
        self.assertTrue(cfg["sandbox"])

    def test_garbage_config_values_fall_back(self):
        ctx = self.ctx(day_start_hour="banana", summary_hour=99,
                       timezone="Mars/Olympus")
        cfg = self.plugin._cfg(ctx)
        self.assertEqual(cfg["day_start_hour"], 4)
        self.assertEqual(cfg["summary_hour"], 23)
        self.assertIsNotNone(billys._tz(cfg["timezone"]))


if __name__ == "__main__":
    unittest.main()
