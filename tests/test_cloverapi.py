"""Offline tests for ymir.cloverapi — the Clover Platform API client.

NOTHING here touches the network: every test case patches
``urllib.request.urlopen`` to blow up, and the client is driven through an
injected fake transport that replays recorded-shape Clover JSON.

Each of the API's dangerous behaviours gets a test that would fail if the
handling were removed:

  * 90-day silent truncation  → TestChunker, TestRangedReadsAreChunked
  * mandatory User-Agent      → TestHeaders
  * 429 / rate limits         → TestRateLimit
  * limit/offset pagination   → TestPagination
  * nested-collection 100 cap → TestNestedLineItemCap
  * expand quirks             → TestExpandQuirks
  * epoch-ms + business day   → TestTimeHelpers
  * integer cents             → TestMoneyHelpers
  * soft deletes              → TestSoftDeletes
  * token secrecy             → TestTokenNeverLeaks

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_cloverapi -v
"""

from __future__ import annotations

import datetime as _dt
import json
import logging
import unittest
import urllib.parse
import urllib.request
from unittest import mock
from zoneinfo import ZoneInfo

from ymir import cloverapi as cv

TOKEN = "aa11bb22-cc33-dd44-ee55-ff6677889900"  # fake, shaped like a real one
MID = "BILLYSCORNER1"
DAY = cv.DAY_MS


# --------------------------------------------------------------------------- #
# fakes
# --------------------------------------------------------------------------- #

class FakeTransport:
    """Records every request and replays whatever ``handler`` returns.

    Signature mirrors the real transport seam: (method, url, headers, body)
    -> (status, headers, text). This is the ONLY way the client can reach out.
    """

    def __init__(self, handler):
        self.handler = handler
        self.calls: list[dict] = []

    def __call__(self, method, url, headers, body=None, timeout=None):
        self.calls.append({"method": method, "url": url, "headers": headers})
        out = self.handler(url, len(self.calls))
        if isinstance(out, tuple):
            status, hdrs, payload = out
        else:
            status, hdrs, payload = 200, {}, out
        text = payload if isinstance(payload, str) else json.dumps(payload)
        return status, hdrs, text

    # -- helpers over the recorded calls -- #
    def queries(self) -> list[list[tuple[str, str]]]:
        return [urllib.parse.parse_qsl(urllib.parse.urlsplit(c["url"]).query)
                for c in self.calls]

    def paths(self) -> list[str]:
        return [urllib.parse.urlsplit(c["url"]).path for c in self.calls]


def elements(rows):
    return {"elements": list(rows), "href": "https://example.invalid"}


class Base(unittest.TestCase):
    """Every test runs with real egress booby-trapped."""

    def setUp(self):
        p = mock.patch.object(
            urllib.request, "urlopen",
            side_effect=AssertionError("network access attempted in a test"))
        p.start()
        self.addCleanup(p.stop)
        self.slept: list[float] = []

    def client(self, handler, **kw):
        self.transport = FakeTransport(handler)
        return cv.CloverClient(MID, TOKEN, transport=self.transport,
                               sleep=self.slept.append, **kw)


def window_of(query) -> tuple[int, int]:
    """Pull (lo, hi) out of the two `filter` params of a ranged request."""
    lo = hi = None
    for k, v in query:
        if k != "filter":
            continue
        if ">=" in v:
            lo = int(v.split(">=")[1])
        elif "<=" in v:
            hi = int(v.split("<=")[1])
    return lo, hi


# --------------------------------------------------------------------------- #
# gotcha #1 — the 90-day silent truncation
# --------------------------------------------------------------------------- #

class TestChunker(Base):

    def test_300_days_exact_window_boundaries(self):
        start = 1_700_000_000_000
        end = start + 300 * DAY - 1          # exactly 300 days, inclusive
        got = cv.chunk_range(start, end)
        self.assertEqual(got, [
            (start, start + 90 * DAY - 1),
            (start + 90 * DAY, start + 180 * DAY - 1),
            (start + 180 * DAY, start + 270 * DAY - 1),
            (start + 270 * DAY, end),
        ])

    def test_windows_are_gapless_non_overlapping_and_within_90_days(self):
        start, end = 1_600_000_000_000, 1_600_000_000_000 + 365 * DAY
        got = cv.chunk_range(start, end)
        self.assertEqual(got[0][0], start)
        self.assertEqual(got[-1][1], end)
        for lo, hi in got:
            self.assertLessEqual(hi - lo + 1, cv.MAX_WINDOW_MS)
            self.assertLessEqual(lo, hi)
        for (_, hi), (lo2, _) in zip(got, got[1:]):
            self.assertEqual(lo2, hi + 1)     # no gap, no overlap

    def test_exactly_90_days_is_one_window(self):
        start = 1_000
        got = cv.chunk_range(start, start + 90 * DAY - 1)
        self.assertEqual(len(got), 1)

    def test_one_ms_past_90_days_splits(self):
        start = 1_000
        got = cv.chunk_range(start, start + 90 * DAY)
        self.assertEqual(len(got), 2)
        self.assertEqual(got[1], (start + 90 * DAY, start + 90 * DAY))

    def test_same_instant_is_one_window(self):
        self.assertEqual(cv.chunk_range(42, 42), [(42, 42)])

    def test_reversed_range_raises(self):
        with self.assertRaises(ValueError):
            cv.chunk_range(100, 99)


class TestRangedReadsAreChunked(Base):

    def test_a_year_of_orders_is_assembled_from_90_day_chunks(self):
        start = 1_700_000_000_000
        end = start + 365 * DAY - 1

        def handler(url, n):
            lo, hi = window_of(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
            # one order per chunk, id encodes the window it came from
            return elements([{"id": f"o{lo}", "total": 100, "lineItems": elements([])}])

        c = self.client(handler)
        orders = c.orders_in_range(start, end)

        expected = cv.chunk_range(start, end)
        self.assertEqual(len(expected), 5)                     # 90+90+90+90+5 days
        self.assertEqual([window_of(q) for q in self.transport.queries()], expected)
        self.assertEqual(len(orders), 5)                       # every chunk contributes
        for lo, hi in expected:
            self.assertLessEqual(hi - lo + 1, cv.MAX_WINDOW_MS)

    def test_payments_and_shifts_are_chunked_too(self):
        start, end = 0, 200 * DAY
        for method in ("payments_in_range", "shifts_in_range"):
            with self.subTest(method=method):
                c = self.client(lambda url, n: elements([]))
                getattr(c, method)(start, end)
                windows = [window_of(q) for q in self.transport.queries()]
                self.assertEqual(windows, cv.chunk_range(start, end))
                self.assertEqual(len(windows), 3)

    def test_bad_time_field_is_refused(self):
        c = self.client(lambda url, n: elements([]))
        with self.assertRaises(ValueError):
            c.orders_in_range(0, DAY, time_field="whenever")

    def test_shifts_use_their_documented_snake_case_time_fields(self):
        c = self.client(lambda url, n: elements([]))
        c.shifts_in_range(1000, 2000)
        filters = [v for q in self.transport.queries()
                   for k, v in q if k == "filter"]
        self.assertEqual(filters, ["in_time>=1000", "in_time<=2000"])
        self.transport.calls.clear()
        c.shifts_in_range(1000, 2000, time_field="out_time")
        filters = [v for q in self.transport.queries()
                   for k, v in q if k == "filter"]
        self.assertEqual(filters, ["out_time>=1000", "out_time<=2000"])
        with self.assertRaises(ValueError):
            c.shifts_in_range(1000, 2000, time_field="createdTime")

    def test_time_filter_uses_epoch_ms_not_seconds(self):
        c = self.client(lambda url, n: elements([]))
        c.orders_in_range(1_700_000_000_000, 1_700_000_600_000)
        filters = [v for q in self.transport.queries() for k, v in q if k == "filter"]
        self.assertIn("createdTime>=1700000000000", filters)
        self.assertIn("createdTime<=1700000600000", filters)


# --------------------------------------------------------------------------- #
# gotcha #2 — the mandatory User-Agent
# --------------------------------------------------------------------------- #

class TestHeaders(Base):

    def test_every_request_carries_user_agent_and_bearer(self):
        c = self.client(lambda url, n: elements([]) if "/orders" in url
                        or "/items" in url or "/employees" in url
                        or "/payments" in url or "/shifts" in url else {"id": MID})
        c.merchant_info()
        c.orders_in_range(0, DAY)
        c.payments_in_range(0, DAY)
        c.items()
        c.low_stock_items()
        c.employees()
        c.shifts_in_range(0, DAY)

        self.assertGreaterEqual(len(self.transport.calls), 7)
        for call in self.transport.calls:
            self.assertEqual(call["headers"].get("User-Agent"), cv.USER_AGENT)
            self.assertTrue(call["headers"]["Authorization"].startswith("Bearer "))

    def test_user_agent_is_non_empty(self):
        self.assertTrue(cv.USER_AGENT.strip())

    def test_retry_attempts_also_carry_the_user_agent(self):
        def handler(url, n):
            return (200, {}, {"id": MID}) if n > 2 else (429, {}, "slow down")

        c = self.client(handler)
        c.merchant_info()
        self.assertEqual(len(self.transport.calls), 3)
        for call in self.transport.calls:
            self.assertEqual(call["headers"].get("User-Agent"), cv.USER_AGENT)

    def test_base_url_defaults_to_production_and_sandbox_is_selectable(self):
        self.assertTrue(self.client(lambda u, n: {}).base_url.startswith(cv.BASE_PRODUCTION))
        sandbox = cv.CloverClient(MID, TOKEN, base_url=cv.BASE_SANDBOX,
                                  transport=lambda *a, **k: (200, {}, "{}"))
        self.assertEqual(sandbox.base_url, cv.BASE_SANDBOX)

    def test_paths_are_merchant_scoped(self):
        c = self.client(lambda url, n: elements([]))
        c.employees()
        self.assertEqual(self.transport.paths()[0], f"/v3/merchants/{MID}/employees")


# --------------------------------------------------------------------------- #
# gotcha #3 — 429 handling
# --------------------------------------------------------------------------- #

class TestRateLimit(Base):

    def test_backs_off_exponentially_then_succeeds(self):
        def handler(url, n):
            if n <= 3:
                return (429, {}, "rate limited")
            return (200, {}, {"id": MID, "name": "Billy's Corner"})

        c = self.client(handler, backoff_base=0.5)
        got = c.merchant_info()

        self.assertEqual(got["name"], "Billy's Corner")
        self.assertEqual(self.slept, [0.5, 1.0, 2.0])            # exponential
        self.assertEqual(len(self.transport.calls), 4)

    def test_retry_after_header_is_honoured(self):
        def handler(url, n):
            return (429, {"retry-after": "7"}, "") if n == 1 else (200, {}, {"id": MID})

        c = self.client(handler, backoff_base=0.5)
        c.merchant_info()
        self.assertEqual(self.slept, [7.0])

    def test_backoff_is_capped(self):
        def handler(url, n):
            return (429, {"retry-after": "900"}, "") if n == 1 else (200, {}, {"id": MID})

        c = self.client(handler, backoff_cap=3.0)
        c.merchant_info()
        self.assertEqual(self.slept, [3.0])

    def test_clean_exception_when_retries_run_out(self):
        c = self.client(lambda url, n: (429, {}, "still limited"), max_retries=2)
        with self.assertRaises(cv.CloverRateLimitError) as ctx:
            c.merchant_info()
        self.assertEqual(len(self.transport.calls), 3)           # 1 try + 2 retries
        self.assertEqual(len(self.slept), 2)
        self.assertIn("429", str(ctx.exception))
        self.assertIn("3 attempts", str(ctx.exception))

    def test_server_errors_retry_then_raise_http_error(self):
        c = self.client(lambda url, n: (503, {}, "boom"), max_retries=1)
        with self.assertRaises(cv.CloverHTTPError):
            c.merchant_info()
        self.assertEqual(len(self.transport.calls), 2)

    def test_auth_failure_is_not_retried(self):
        c = self.client(lambda url, n: (401, {}, "unauthorized"))
        with self.assertRaises(cv.CloverAuthError):
            c.merchant_info()
        self.assertEqual(len(self.transport.calls), 1)

    def test_zero_retries_raises_immediately(self):
        c = self.client(lambda url, n: (429, {}, ""), max_retries=0)
        with self.assertRaises(cv.CloverRateLimitError):
            c.merchant_info()
        self.assertEqual(len(self.transport.calls), 1)
        self.assertEqual(self.slept, [])


# --------------------------------------------------------------------------- #
# gotcha #4 — pagination
# --------------------------------------------------------------------------- #

def paged(total: int):
    """Handler serving ``total`` records, honouring limit/offset like Clover."""
    def handler(url, n):
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
        limit, offset = int(q.get("limit", 100)), int(q.get("offset", 0))
        return elements([{"id": f"r{i}"}
                         for i in range(offset, min(offset + limit, total))])
    return handler


class TestPagination(Base):

    def test_250_records_all_come_back(self):
        c = self.client(paged(250))
        rows = c.employees()

        self.assertEqual(len(rows), 250)
        self.assertEqual([r["id"] for r in rows], [f"r{i}" for i in range(250)])
        offsets = [int(dict(q)["offset"]) for q in self.transport.queries()]
        self.assertEqual(offsets, [0, 100, 200])
        self.assertTrue(all(int(dict(q)["limit"]) == 100 for q in self.transport.queries()))

    def test_exact_multiple_of_page_size_fetches_the_empty_tail(self):
        c = self.client(paged(200))
        rows = c.employees()
        self.assertEqual(len(rows), 200)
        self.assertEqual(len(self.transport.calls), 3)           # 100, 100, 0

    def test_page_size_is_clamped_to_the_1000_hard_max(self):
        c = self.client(paged(10), page_size=5000)
        c.employees()
        self.assertEqual(int(dict(self.transport.queries()[0])["limit"]), cv.PAGE_MAX)

    def test_limit_is_clamped_even_when_page_size_is_set_after_construction(self):
        c = self.client(paged(10))
        c.page_size = 5000                                       # bypasses __init__
        c.employees()
        self.assertEqual(int(dict(self.transport.queries()[0])["limit"]), cv.PAGE_MAX)

    def test_page_size_floor(self):
        c = self.client(paged(3), page_size=0)
        self.assertEqual(len(c.employees()), 3)

    def test_pagination_applies_inside_every_time_chunk(self):
        # 150 orders per chunk over 180 days => 2 chunks x 2 pages each
        def handler(url, n):
            q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
            lo = window_of(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))[0]
            limit, offset = int(q["limit"]), int(q["offset"])
            rows = [{"id": f"{lo}-{i}", "lineItems": elements([])}
                    for i in range(offset, min(offset + limit, 150))]
            return elements(rows)

        c = self.client(handler)
        orders = c.orders_in_range(0, 180 * DAY - 1)
        self.assertEqual(len(orders), 300)
        self.assertEqual(len(self.transport.calls), 4)


class TestNestedLineItemCap(Base):
    """Nested collections cannot paginate and silently stop at 100."""

    def test_order_at_the_nested_cap_is_refetched_from_the_subresource(self):
        capped = [{"id": f"li{i}"} for i in range(cv.NESTED_CAP)]

        def handler(url, n):
            if "/line_items" in url:
                q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
                limit, offset = int(q["limit"]), int(q["offset"])
                return elements([{"id": f"li{i}"}
                                 for i in range(offset, min(offset + limit, 150))])
            return elements([{"id": "ORD1", "lineItems": elements(capped)}])

        c = self.client(handler)
        orders = c.orders_in_range(0, DAY)

        self.assertEqual(len(orders[0]["lineItems"]["elements"]), 150)
        self.assertTrue(any("/orders/ORD1/line_items" in p for p in self.transport.paths()))

    def test_small_order_is_not_refetched(self):
        def handler(url, n):
            self.assertNotIn("/line_items", url)
            return elements([{"id": "ORD2", "lineItems": elements([{"id": "li0"}])}])

        c = self.client(handler)
        orders = c.orders_in_range(0, DAY)
        self.assertEqual(len(orders[0]["lineItems"]["elements"]), 1)
        self.assertEqual(len(self.transport.calls), 1)


# --------------------------------------------------------------------------- #
# gotcha #5 — expand quirks
# --------------------------------------------------------------------------- #

class TestExpandQuirks(Base):

    def test_order_level_discounts_under_line_items_is_refused(self):
        c = self.client(lambda url, n: elements([]))
        with self.assertRaises(cv.CloverExpandError) as ctx:
            c.order_line_items("ORD1", expand=["discounts"])
        msg = str(ctx.exception)
        self.assertIn("order_detail", msg)
        self.assertIn("expand=lineItems&expand=discounts", msg)
        self.assertEqual(self.transport.calls, [])       # refused before any I/O

    def test_order_detail_asks_the_right_way(self):
        c = self.client(lambda url, n: {"id": "ORD1", "lineItems": elements([])})
        c.order_detail("ORD1")
        expands = [v for k, v in self.transport.queries()[0] if k == "expand"]
        self.assertEqual(expands, ["lineItems", "discounts", "payments"])
        self.assertLessEqual(len(expands), cv.MAX_EXPANDS)

    def test_more_than_three_expansions_is_refused(self):
        with self.assertRaises(cv.CloverExpandError):
            cv.validate_expand(["a", "b", "c", "d"])

    def test_three_expansions_are_allowed(self):
        self.assertEqual(cv.validate_expand(["a", "b", "c"]), ["a", "b", "c"])

    def test_depth_beyond_two_levels_is_refused(self):
        self.assertEqual(cv.validate_expand(["lineItems.modifications"]),
                         ["lineItems.modifications"])
        with self.assertRaises(cv.CloverExpandError):
            cv.validate_expand(["a.b.c"])

    def test_nested_safe_expansion_still_allowed(self):
        c = self.client(lambda url, n: elements([]))
        c.order_line_items("ORD1", expand=["modifications"])
        self.assertEqual([v for k, v in self.transport.queries()[0] if k == "expand"],
                         ["modifications"])

    def test_items_expand_is_validated(self):
        c = self.client(lambda url, n: elements([]))
        with self.assertRaises(cv.CloverExpandError):
            c.items(expand=["a", "b", "c", "d"])


# --------------------------------------------------------------------------- #
# gotcha #6 — time and money
# --------------------------------------------------------------------------- #

class TestTimeHelpers(Base):

    def test_epoch_roundtrip_is_exact(self):
        utc = _dt.timezone.utc
        self.assertEqual(cv.to_epoch_ms(_dt.datetime(1970, 1, 1, tzinfo=utc)), 0)
        self.assertEqual(cv.to_epoch_ms(_dt.datetime(1970, 1, 1, 0, 0, 0, 1000, tzinfo=utc)), 1)
        ms = 1_753_800_123_456
        self.assertEqual(cv.to_epoch_ms(cv.from_epoch_ms(ms, "America/Chicago")), ms)

    def test_naive_datetime_is_refused(self):
        with self.assertRaises(ValueError):
            cv.to_epoch_ms(_dt.datetime(2026, 7, 29, 12, 0, 0))

    def test_sub_second_truncates_not_rounds(self):
        d = _dt.datetime(1970, 1, 1, 0, 0, 0, 1999, tzinfo=_dt.timezone.utc)
        self.assertEqual(cv.to_epoch_ms(d), 1)

    def test_business_day_is_merchant_local_not_machine_local(self):
        start, end = cv.business_day_bounds("2026-07-15", "America/Chicago")
        self.assertEqual(end - start + 1, DAY)
        local = cv.from_epoch_ms(start, "America/Chicago")
        self.assertEqual((local.hour, local.minute, local.second), (0, 0, 0))
        self.assertEqual(local.date(), _dt.date(2026, 7, 15))
        # a different merchant zone gives a different absolute window
        self.assertNotEqual(cv.business_day_bounds("2026-07-15", "Asia/Tokyo"), (start, end))

    def test_dst_spring_forward_day_is_23_hours(self):
        start, end = cv.business_day_bounds(_dt.date(2026, 3, 8), "America/Chicago")
        self.assertEqual(end - start + 1, 23 * 3600 * 1000)

    def test_dst_fall_back_day_is_25_hours(self):
        start, end = cv.business_day_bounds(_dt.date(2026, 11, 1), "America/Chicago")
        self.assertEqual(end - start + 1, 25 * 3600 * 1000)

    def test_consecutive_business_days_do_not_overlap(self):
        a = cv.business_day_bounds("2026-03-07", "America/Chicago")
        b = cv.business_day_bounds("2026-03-08", "America/Chicago")
        self.assertEqual(b[0], a[1] + 1)

    def test_business_day_feeds_a_ranged_read_directly(self):
        start, end = cv.business_day_bounds("2026-07-15", "America/Chicago")
        c = self.client(lambda url, n: elements([]))
        c.payments_in_range(start, end)
        self.assertEqual(window_of(self.transport.queries()[0]), (start, end))

    def test_from_epoch_ms_uses_the_zone_it_is_given(self):
        chi = cv.from_epoch_ms(1_753_800_000_000, "America/Chicago")
        tok = cv.from_epoch_ms(1_753_800_000_000, "Asia/Tokyo")
        self.assertEqual(chi.tzinfo, ZoneInfo("America/Chicago"))
        self.assertEqual(chi.timestamp(), tok.timestamp())
        self.assertNotEqual(chi.hour, tok.hour)


class TestMoneyHelpers(Base):

    def test_formatting_boundaries(self):
        self.assertEqual(cv.format_cents(0), "$0.00")
        self.assertEqual(cv.format_cents(5), "$0.05")
        self.assertEqual(cv.format_cents(99), "$0.99")
        self.assertEqual(cv.format_cents(100), "$1.00")
        self.assertEqual(cv.format_cents(101), "$1.01")
        self.assertEqual(cv.format_cents(123456789), "$1,234,567.89")
        self.assertEqual(cv.format_cents(-5), "-$0.05")
        self.assertEqual(cv.format_cents(-123456), "-$1,234.56")

    def test_floats_are_rejected(self):
        for bad in (1.0, 0.1, 19.99):
            with self.subTest(bad=bad), self.assertRaises(TypeError):
                cv.format_cents(bad)

    def test_bools_are_rejected(self):
        with self.assertRaises(TypeError):
            cv.format_cents(True)

    def test_sum_cents_is_exact_and_rejects_floats(self):
        self.assertEqual(cv.sum_cents([1999, 500, 1]), 2500)
        self.assertEqual(cv.sum_cents([]), 0)
        with self.assertRaises(TypeError):
            cv.sum_cents([100, 0.1])

    def test_parse_money_uses_decimal(self):
        self.assertEqual(cv.parse_money("12.34"), 1234)
        self.assertEqual(cv.parse_money("$1,234.56"), 123456)
        self.assertEqual(cv.parse_money("0.1"), 10)
        self.assertEqual(cv.parse_money("19.99"), 1999)
        self.assertEqual(cv.parse_money("0.005"), 1)        # half-up, not banker's
        self.assertEqual(cv.parse_money(1999), 1999)
        with self.assertRaises(ValueError):
            cv.parse_money("free")

    def test_a_thousand_prices_sum_without_float_drift(self):
        total = cv.sum_cents([1999] * 1000)
        self.assertEqual(total, 1_999_000)
        self.assertEqual(cv.format_cents(total), "$19,990.00")


# --------------------------------------------------------------------------- #
# gotcha #7 — soft deletes
# --------------------------------------------------------------------------- #

class TestSoftDeletes(Base):

    def _rows(self):
        return [{"id": "a"}, {"id": "b", "deletedTime": 1_700_000_000_000}, {"id": "c"}]

    def test_deleted_rows_are_dropped_by_default(self):
        c = self.client(lambda url, n: elements(self._rows()))
        self.assertEqual([r["id"] for r in c.items()], ["a", "c"])

    def test_include_deleted_flag_returns_them(self):
        c = self.client(lambda url, n: elements(self._rows()))
        self.assertEqual([r["id"] for r in c.items(include_deleted=True)], ["a", "b", "c"])

    def test_deleted_orders_and_line_items_are_both_filtered(self):
        def handler(url, n):
            return elements([
                {"id": "ORD1", "lineItems": elements(
                    [{"id": "li1"}, {"id": "li2", "deletedTime": 1}])},
                {"id": "ORD2", "deletedTime": 1, "lineItems": elements([])},
            ])

        c = self.client(handler)
        orders = c.orders_in_range(0, DAY)
        self.assertEqual([o["id"] for o in orders], ["ORD1"])
        self.assertEqual([li["id"] for li in orders[0]["lineItems"]["elements"]], ["li1"])

    def test_pagination_counts_raw_rows_not_filtered_rows(self):
        # A page that is full of soft-deleted rows must still advance the offset.
        def handler(url, n):
            q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
            offset = int(q["offset"])
            if offset == 0:
                return elements([{"id": f"d{i}", "deletedTime": 1} for i in range(100)])
            if offset == 100:
                return elements([{"id": "live"}])
            return elements([])

        c = self.client(handler)
        self.assertEqual([r["id"] for r in c.employees()], ["live"])
        self.assertEqual(len(self.transport.calls), 2)


# --------------------------------------------------------------------------- #
# credentials and secrecy
# --------------------------------------------------------------------------- #

class TestCredentials(Base):

    def test_no_credentials_means_a_clear_error_and_no_request(self):
        with mock.patch.dict("os.environ", {"CLOVER_MERCHANT_ID": "",
                                            "CLOVER_API_TOKEN": ""}, clear=False), \
             mock.patch.object(cv, "_keychain", return_value=""):
            transport = FakeTransport(lambda url, n: {})
            c = cv.CloverClient(transport=transport)
            self.assertFalse(c.configured)
            with self.assertRaises(cv.CloverNotConfigured):
                c.merchant_info()
            self.assertEqual(transport.calls, [])

    def test_token_and_merchant_read_from_environment(self):
        with mock.patch.dict("os.environ",
                             {"CLOVER_MERCHANT_ID": "ENVMID",
                              "CLOVER_API_TOKEN": "env-token-value-1234567890"},
                             clear=False):
            mid, token, base = cv.resolve_credentials()
        self.assertEqual(mid, "ENVMID")
        self.assertEqual(token, "env-token-value-1234567890")
        self.assertEqual(base, cv.BASE_PRODUCTION)

    def test_config_block_beats_environment_and_selects_sandbox(self):
        with mock.patch.dict("os.environ", {"CLOVER_API_TOKEN": "from-env"}, clear=False):
            mid, token, base = cv.resolve_credentials(
                {"merchant_id": "CFGMID", "token": "from-config", "environment": "sandbox"})
        self.assertEqual((mid, token), ("CFGMID", "from-config"))
        self.assertEqual(base, cv.BASE_SANDBOX)

    def test_explicit_credentials_do_not_touch_the_keychain(self):
        # A per-request client must not spawn `security` (subprocess cost, and
        # it can raise a Keychain prompt on a headless daemon).
        with mock.patch.object(cv, "_keychain",
                               side_effect=AssertionError("keychain consulted")) as kc:
            cv.CloverClient(MID, TOKEN, transport=lambda *a, **k: (200, {}, "{}"))
            self.assertEqual(kc.call_count, 0)

    def test_keychain_is_the_last_resort_when_the_token_is_missing(self):
        with mock.patch.dict("os.environ", {"CLOVER_API_TOKEN": ""}, clear=False), \
             mock.patch.object(cv, "_keychain", return_value="keychain-token-value") as kc:
            c = cv.CloverClient(MID, transport=lambda *a, **k: (200, {}, "{}"))
        self.assertTrue(c.configured)
        self.assertEqual(kc.call_count, 1)
        self.assertEqual(kc.call_args[0][0], "ymir-clover-token")

    def test_no_credential_literal_in_the_module(self):
        with open(cv.__file__, encoding="utf-8") as fh:
            src = fh.read()
        self.assertNotIn(TOKEN, src)
        # the only Bearer construction is an f-string over the resolved token
        self.assertIn('f"Bearer {self._token}"', src)


class TestTokenNeverLeaks(Base):
    """A leaked token is full read access to the business."""

    def test_token_absent_from_http_error_messages(self):
        c = self.client(lambda url, n: (400, {}, f"bad request for token {TOKEN}"))
        with self.assertRaises(cv.CloverHTTPError) as ctx:
            c.merchant_info()
        self.assertNotIn(TOKEN, str(ctx.exception))
        self.assertNotIn(TOKEN, repr(ctx.exception))

    def test_token_absent_when_the_transport_raises_with_it(self):
        def handler(url, n):
            raise RuntimeError(f"connection failed using {TOKEN}")

        c = self.client(handler)
        with self.assertRaises(cv.CloverError) as ctx:
            c.merchant_info()
        self.assertNotIn(TOKEN, str(ctx.exception))

    def test_token_absent_from_auth_and_rate_limit_errors(self):
        for status, exc in ((401, cv.CloverAuthError), (429, cv.CloverRateLimitError)):
            with self.subTest(status=status):
                c = self.client(lambda url, n: (status, {}, TOKEN), max_retries=0)
                with self.assertRaises(exc) as ctx:
                    c.merchant_info()
                self.assertNotIn(TOKEN, str(ctx.exception))

    def test_any_clover_error_scrubs_the_token(self):
        self.client(lambda url, n: {})              # registers the token
        self.assertNotIn(TOKEN, str(cv.CloverError(f"oops {TOKEN} oops")))
        self.assertNotIn(TOKEN, str(cv.CloverHTTPError(f"{TOKEN}")))

    def test_token_absent_from_every_log_line(self):
        def handler(url, n):
            return (200, {}, {"id": MID}) if n > 1 else (429, {"retry-after": "1"}, TOKEN)

        c = self.client(handler)
        with self.assertLogs("ymir.cloverapi", level=logging.DEBUG) as cap:
            c.merchant_info()
        self.assertTrue(cap.output)                 # something WAS logged
        for line in cap.output:
            self.assertNotIn(TOKEN, line)

    def test_token_absent_from_repr(self):
        c = self.client(lambda url, n: {})
        self.assertNotIn(TOKEN, repr(c))
        self.assertNotIn(TOKEN, str(vars(c).get("base_url", "")))

    def test_token_is_still_actually_sent(self):
        c = self.client(lambda url, n: {"id": MID})
        c.merchant_info()
        self.assertEqual(self.transport.calls[0]["headers"]["Authorization"],
                         f"Bearer {TOKEN}")

    def test_token_never_appears_in_a_url(self):
        c = self.client(lambda url, n: elements([]))
        c.orders_in_range(0, DAY)
        for call in self.transport.calls:
            self.assertNotIn(TOKEN, call["url"])


# --------------------------------------------------------------------------- #
# shape / no-network guards
# --------------------------------------------------------------------------- #

class TestClientShape(Base):

    def test_low_stock_uses_the_first_class_filter(self):
        c = self.client(lambda url, n: elements([{"id": "i1"}]))
        c.low_stock_items()
        q = self.transport.queries()[0]
        self.assertIn(("filter", "lowStock=true"), q)
        self.assertIn(("expand", "itemStock"), q)

    def test_non_json_response_raises_cleanly(self):
        c = self.client(lambda url, n: (200, {}, "<html>nope</html>"))
        with self.assertRaises(cv.CloverHTTPError):
            c.merchant_info()

    def test_empty_body_is_an_empty_dict(self):
        c = self.client(lambda url, n: (200, {}, ""))
        self.assertEqual(c.merchant_info(), {})

    def test_default_transport_is_the_only_egress_and_is_unused_here(self):
        # Constructed without a transport, the client would use urllib — which
        # setUp has booby-trapped. Prove the seam exists and nothing else does.
        c = cv.CloverClient(MID, TOKEN)
        self.assertIs(c._transport, cv._urllib_transport)
        with self.assertRaises(cv.CloverError):
            c.merchant_info()


if __name__ == "__main__":
    unittest.main()
