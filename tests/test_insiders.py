"""insiders: Form 4 XML parsing, cluster/threshold detection, ticker merge,
accession dedupe, baseline-then-gain state transitions, alert formatting,
and the pull-side summary — all offline, no network.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_insiders -v
"""

from __future__ import annotations

import unittest
from datetime import date

from ymir.plugins import insiders as ins


def _form4(
    owner: str = "ROE JANE",
    title: str = "Chief Financial Officer",
    txns: list[tuple[str, str, float, float | None]] | None = None,
    ns: str = "",
) -> str:
    """Synthetic ownershipDocument. txns: (date, code, shares, price|None)."""
    txns = txns if txns is not None else [("2026-07-30", "P", 10000, 50.0)]
    xmlns = f' xmlns="{ns}"' if ns else ""
    body = []
    for d, code, shares, price in txns:
        price_el = (
            f"<transactionPricePerShare><value>{price}</value>"
            "</transactionPricePerShare>"
            if price is not None
            else ""
        )
        body.append(
            "<nonDerivativeTransaction>"
            f"<transactionDate><value>{d}</value></transactionDate>"
            "<transactionCoding>"
            f"<transactionCode>{code}</transactionCode>"
            "</transactionCoding>"
            "<transactionAmounts>"
            f"<transactionShares><value>{shares}</value></transactionShares>"
            f"{price_el}"
            "</transactionAmounts>"
            "</nonDerivativeTransaction>"
        )
    return (
        f'<?xml version="1.0"?><ownershipDocument{xmlns}>'
        "<issuer><issuerTradingSymbol>NVDA</issuerTradingSymbol></issuer>"
        "<reportingOwner>"
        f"<reportingOwnerId><rptOwnerName>{owner}</rptOwnerName>"
        "</reportingOwnerId>"
        "<reportingOwnerRelationship><isOfficer>1</isOfficer>"
        f"<officerTitle>{title}</officerTitle></reportingOwnerRelationship>"
        "</reportingOwner>"
        f"<nonDerivativeTable>{''.join(body)}</nonDerivativeTable>"
        "</ownershipDocument>"
    )


def _row(d: str, name: str, code: str, value: float) -> dict:
    return {"date": d, "name": name, "title": "", "code": code, "value": value}


TODAY = date(2026, 8, 4)


class ParseForm4Test(unittest.TestCase):
    def test_keeps_p_and_s_computes_value(self):
        xml = _form4(txns=[("2026-07-30", "P", 10000, 50.0), ("2026-07-31", "S", 200, 40.0)])
        rows = ins.parse_form4(xml)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["code"], "P")
        self.assertAlmostEqual(rows[0]["value"], 500_000.0)
        self.assertEqual(rows[0]["date"], "2026-07-30")
        self.assertEqual(rows[0]["name"], "ROE JANE")
        self.assertEqual(rows[0]["title"], "Chief Financial Officer")
        self.assertEqual(rows[1]["code"], "S")
        self.assertAlmostEqual(rows[1]["value"], 8_000.0)

    def test_drops_non_ps_codes(self):
        xml = _form4(txns=[("2026-07-30", "M", 5000, 10.0), ("2026-07-30", "A", 100, 1.0)])
        self.assertEqual(ins.parse_form4(xml), [])

    def test_missing_price_is_zero_value(self):
        xml = _form4(txns=[("2026-07-30", "P", 10000, None)])
        rows = ins.parse_form4(xml)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["value"], 0.0)

    def test_namespaced_document_parses(self):
        xml = _form4(ns="http://www.sec.gov/edgar/ownership")
        rows = ins.parse_form4(xml)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["name"], "ROE JANE")

    def test_malformed_xml_returns_empty(self):
        self.assertEqual(ins.parse_form4("<ownershipDocument><broken"), [])
        self.assertEqual(ins.parse_form4(""), [])

    def test_doctype_and_entities_rejected(self):
        # Filer-controlled XML: any DTD (XXE / billion-laughs carrier) is
        # dropped outright — a real Form 4 never declares one.
        bomb = (
            '<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY lol "lol">]>'
            "<ownershipDocument>&lol;</ownershipDocument>"
        )
        self.assertEqual(ins.parse_form4(bomb), [])


class DetectEventsTest(unittest.TestCase):
    def test_two_distinct_buyers_within_week_is_cluster(self):
        rows = [
            _row("2026-08-01", "ROE JANE", "P", 100_000),
            _row("2026-08-03", "DOE JOHN", "P", 50_000),
        ]
        ev = ins.detect_events(rows, 250_000.0, TODAY)
        self.assertTrue(ev["cluster"])
        self.assertEqual(sorted(ev["buyer_totals"]), ["DOE JOHN", "ROE JANE"])

    def test_same_buyer_twice_is_not_cluster(self):
        rows = [
            _row("2026-08-01", "ROE JANE", "P", 100_000),
            _row("2026-08-03", "ROE JANE", "P", 100_000),
        ]
        ev = ins.detect_events(rows, 250_000.0, TODAY)
        self.assertFalse(ev["cluster"])

    def test_buys_outside_window_ignored(self):
        rows = [
            _row("2026-07-20", "ROE JANE", "P", 900_000),
            _row("2026-08-03", "DOE JOHN", "P", 50_000),
        ]
        ev = ins.detect_events(rows, 250_000.0, TODAY)
        self.assertFalse(ev["cluster"])
        self.assertEqual(ev["big_days"], [])

    def test_net_buy_day_above_threshold(self):
        rows = [
            _row("2026-08-01", "ROE JANE", "P", 400_000),
            _row("2026-08-01", "ROE JANE", "S", 100_000),
        ]
        ev = ins.detect_events(rows, 250_000.0, TODAY)
        self.assertEqual(ev["big_days"], [("2026-08-01", 300_000.0)])

    def test_sales_offset_below_threshold(self):
        rows = [
            _row("2026-08-01", "ROE JANE", "P", 300_000),
            _row("2026-08-01", "DOE JOHN", "S", 200_000),
        ]
        ev = ins.detect_events(rows, 250_000.0, TODAY)
        self.assertEqual(ev["big_days"], [])


class FormatAlertTest(unittest.TestCase):
    def test_cluster_message_is_flat_fact(self):
        rows = [
            _row("2026-08-01", "ROE JANE", "P", 500_000),
            _row("2026-08-02", "DOE JOHN", "P", 700_000),
            _row("2026-08-03", "POE RICK", "P", 100_000),
        ]
        ev = ins.detect_events(rows, 250_000.0, TODAY)
        msg = ins.format_alert("NVDA", ev)
        self.assertIn("NVDA insider cluster: 3 buyers", msg)
        self.assertIn("$1.3M net", msg)
        self.assertIn("DOE JOHN $700k", msg)
        for word in ("buy!", "should", "recommend"):
            self.assertNotIn(word, msg.lower())

    def test_net_buy_day_message(self):
        rows = [_row("2026-08-01", "ROE JANE", "P", 400_000)]
        ev = ins.detect_events(rows, 250_000.0, TODAY)
        msg = ins.format_alert("NVDA", ev)
        self.assertIn("net buy", msg)
        self.assertIn("$400k", msg)
        self.assertIn("2026-08-01", msg)

    def test_no_event_returns_none(self):
        ev = ins.detect_events([_row("2026-08-01", "ROE JANE", "P", 1_000)], 250_000.0, TODAY)
        self.assertIsNone(ins.format_alert("NVDA", ev))


class FmtMoneyTest(unittest.TestCase):
    def test_scales(self):
        self.assertEqual(ins._fmt_money(1_200_000), "$1.2M")
        self.assertEqual(ins._fmt_money(500_000), "$500k")
        self.assertEqual(ins._fmt_money(980), "$980")


class MergeTickersTest(unittest.TestCase):
    def test_extras_plus_watchlist_ticker_items(self):
        items = [
            {"type": "ticker", "query": "amd"},
            {"type": "movie", "query": "Dune"},
            {"type": "ticker", "query": "NVDA"},
        ]
        self.assertEqual(ins.merge_tickers(["nvda", "TSLA"], items), ["AMD", "NVDA", "TSLA"])

    def test_absent_watchlist_is_extras_only(self):
        self.assertEqual(ins.merge_tickers(["NVDA"], None), ["NVDA"])

    def test_garbage_rows_ignored(self):
        items = [{"type": "ticker"}, "junk", {"type": "ticker", "query": ""}]
        self.assertEqual(ins.merge_tickers([], items), [])


class NewAccessionsTest(unittest.TestCase):
    def test_only_unseen_kept_in_order(self):
        self.assertEqual(
            ins.new_accessions(["a3", "a2", "a1"], ["a1", "a2"]),
            ["a3"],
        )

    def test_empty_seen_keeps_all(self):
        self.assertEqual(ins.new_accessions(["a2", "a1"], []), ["a2", "a1"])


class ApplyNewRowsTest(unittest.TestCase):
    def test_first_run_baselines_silently(self):
        rows = [
            _row("2026-08-01", "ROE JANE", "P", 500_000),
            _row("2026-08-02", "DOE JOHN", "P", 700_000),
        ]
        entry, alert = ins.apply_new_rows("NVDA", None, rows, ["a1", "a2"], 250_000.0, TODAY)
        self.assertIsNone(alert)  # would be a cluster, but first run is silent
        self.assertTrue(entry["baselined"])
        self.assertEqual(entry["seen"], ["a1", "a2"])
        self.assertEqual(len(entry["rows"]), 2)

    def test_second_run_new_buy_completes_cluster_and_alerts(self):
        entry, _ = ins.apply_new_rows(
            "NVDA", None, [_row("2026-08-01", "ROE JANE", "P", 500_000)], ["a1"], 250_000.0, TODAY
        )
        entry, alert = ins.apply_new_rows(
            "NVDA", entry, [_row("2026-08-03", "DOE JOHN", "P", 700_000)], ["a2"], 250_000.0, TODAY
        )
        self.assertIsNotNone(alert)
        self.assertIn("cluster", alert)
        self.assertEqual(entry["seen"], ["a1", "a2"])

    def test_no_new_rows_never_alerts(self):
        entry, _ = ins.apply_new_rows(
            "NVDA",
            None,
            [
                _row("2026-08-01", "ROE JANE", "P", 500_000),
                _row("2026-08-02", "DOE JOHN", "P", 700_000),
            ],
            ["a1"],
            250_000.0,
            TODAY,
        )
        entry, alert = ins.apply_new_rows("NVDA", entry, [], [], 250_000.0, TODAY)
        self.assertIsNone(alert)  # dedupe: same cluster must not re-fire daily

    def test_new_sale_does_not_alert(self):
        entry, _ = ins.apply_new_rows(
            "NVDA", None, [_row("2026-08-01", "ROE JANE", "P", 500_000)], ["a1"], 250_000.0, TODAY
        )
        entry, alert = ins.apply_new_rows(
            "NVDA", entry, [_row("2026-08-03", "DOE JOHN", "S", 900_000)], ["a2"], 250_000.0, TODAY
        )
        self.assertIsNone(alert)

    def test_old_rows_pruned(self):
        stale = _row("2026-01-01", "OLD GUY", "P", 100)
        entry, _ = ins.apply_new_rows("NVDA", None, [stale], ["a1"], 250_000.0, TODAY)
        entry, _ = ins.apply_new_rows("NVDA", entry, [], [], 250_000.0, TODAY)
        self.assertEqual(entry["rows"], [])


class ExtractTickerTest(unittest.TestCase):
    def test_finds_symbol_in_query(self):
        self.assertEqual(ins.extract_ticker("insider activity for NVDA"), "NVDA")
        self.assertEqual(ins.extract_ticker("any insider buys in amd?"), None)
        self.assertEqual(ins.extract_ticker("show insider buys for BRK.B"), "BRK.B")

    def test_stopwords_not_tickers(self):
        self.assertIsNone(ins.extract_ticker("INSIDER BUYS THIS WEEK"))


class SummarizeTest(unittest.TestCase):
    def test_no_state_says_so(self):
        text = ins.summarize("NVDA", None, TODAY)
        self.assertIn("NVDA", text)
        self.assertIn("no", text.lower())

    def test_summary_counts_window(self):
        entry = {
            "baselined": True,
            "rows": [
                _row("2026-08-01", "ROE JANE", "P", 500_000),
                _row("2026-08-03", "DOE JOHN", "S", 100_000),
                _row("2026-05-01", "OLD GUY", "P", 1),  # outside 90d display cut
            ],
            "seen": ["a1"],
        }
        text = ins.summarize("NVDA", entry, TODAY)
        self.assertIn("NVDA", text)
        self.assertIn("ROE JANE", text)
        self.assertIn("$500k", text)


class SeenEvictionTest(unittest.TestCase):
    """The dedupe cursor must never evict accessions still present in
    EDGAR's live `recent` list — membership there is what makes
    re-processing possible. The old newest-first FIFO eviction livelocked
    any ticker with more Form 4s in the window than SEEN_CAP (NVDA: ~566)."""

    def test_backfill_over_cap_never_reprocesses(self):
        # 400 accessions in `recent`, SEEN_CAP smaller — mirror _tick's loop.
        self.assertLess(ins.SEEN_CAP, 400)
        recent = [f"acc-{i:04d}" for i in range(400)]  # newest first
        entry: dict | None = None
        fetched: dict[str, int] = {}
        for _night in range(80):
            seen = list((entry or {}).get("seen") or [])
            batch = ins.new_accessions(recent, seen)[: ins.MAX_FILINGS_PER_RUN]
            for acc in batch:
                fetched[acc] = fetched.get(acc, 0) + 1
            if not batch:
                continue
            entry, _ = ins.apply_new_rows(
                "NVDA", entry, [], batch, 250_000.0, TODAY, recent_accs=recent
            )
        self.assertEqual(len(fetched), 400)  # the backfill completes
        self.assertEqual(max(fetched.values()), 1)  # and nothing refetches

    def test_dead_accessions_pruned_to_live_list(self):
        entry = {
            "baselined": True,
            "rows": [],
            "seen": ["dead-1", "live-1"],
            "updated": "2026-08-01",
        }
        out, _ = ins.apply_new_rows(
            "NVDA", entry, [], ["live-2"], 250_000.0, TODAY,
            recent_accs=["live-2", "live-1"],
        )
        self.assertEqual(sorted(out["seen"]), ["live-1", "live-2"])

    def test_without_recent_list_cap_still_bounds(self):
        # legacy path (no recent list supplied): SEEN_CAP stays the bound
        entry = {
            "baselined": True,
            "rows": [],
            "seen": [f"a{i}" for i in range(ins.SEEN_CAP + 50)],
            "updated": "2026-08-01",
        }
        out, _ = ins.apply_new_rows("NVDA", entry, [], ["z"], 250_000.0, TODAY)
        self.assertLessEqual(len(out["seen"]), ins.SEEN_CAP)
        self.assertIn("z", out["seen"])


class TickLivelockTest(unittest.TestCase):
    """End-to-end nightly loop with the EDGAR transport mocked: _tick must
    wire the live recent list into apply_new_rows so a high-churn ticker is
    fetched exactly once per accession across many nights."""

    def test_nightly_backfill_never_refetches(self):
        import tempfile
        from pathlib import Path

        recent = [
            {"acc": f"acc-{i:04d}", "doc": "form4.xml", "filed": "2026-01-01"}
            for i in range(400)
        ]
        fetches: dict[str, int] = {}

        def _fake_fetch(cik10, acc, doc):
            fetches[acc] = fetches.get(acc, 0) + 1
            return None  # no XML in the filing: marked done, no rows

        saved = (
            ins.STATE, ins._load_cik_map, ins._recent_form4s,
            ins._fetch_form4_xml, ins._read_watchlist, ins._SLEEP_S,
        )
        with tempfile.TemporaryDirectory() as d:
            ins.STATE = Path(d) / "insiders_state.json"
            ins._load_cik_map = lambda: {"NVDA": "0000000000"}
            ins._recent_form4s = lambda cik: list(recent)
            ins._fetch_form4_xml = _fake_fetch
            ins._read_watchlist = lambda: None
            ins._SLEEP_S = 0.0
            try:
                extras = {"insiders": {"tickers": ["NVDA"]}}
                for _night in range(80):
                    ins.InsidersPlugin._tick(extras, today=TODAY)
            finally:
                (
                    ins.STATE, ins._load_cik_map, ins._recent_form4s,
                    ins._fetch_form4_xml, ins._read_watchlist, ins._SLEEP_S,
                ) = saved
        self.assertEqual(len(fetches), 400)
        self.assertEqual(max(fetches.values()), 1)


if __name__ == "__main__":
    unittest.main()
