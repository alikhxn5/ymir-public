"""congress: index-XML parsing, PTR table extraction (real extracted-text
fixture), scanned-PDF detection, name->bioguide matching, committee roll-up,
debounce/dedupe/amendments, digest formatting, and pull-query selection —
all offline, no network.

Run:  cd <worktree> && ~/ymir/.venv/bin/python -m unittest tests.test_congress -v
"""

from __future__ import annotations

import asyncio
import io
import json
import tempfile
import unittest
import zipfile
from datetime import date, datetime, timezone
from pathlib import Path
from unittest import mock

from ymir.events import Message
from ymir.plugins import congress as cg

FIXTURE = (
    Path(__file__).parent / "fixtures" / "congress_ptr_20034201.txt"
).read_text()

_INDEX_XML = """﻿<?xml version="1.0" encoding="utf-8"?>
<FinancialDisclosure>
  <Member>
    <Prefix>Hon.</Prefix>
    <Last>Gottheimer</Last>
    <First>Josh</First>
    <Suffix />
    <FilingType>P</FilingType>
    <StateDst>NJ05</StateDst>
    <Year>2026</Year>
    <FilingDate>7/9/2026</FilingDate>
    <DocID>20031111</DocID>
  </Member>
  <Member>
    <Prefix>Hon.</Prefix>
    <Last>Gottheimer</Last>
    <First>Josh</First>
    <Suffix />
    <FilingType>P</FilingType>
    <StateDst>NJ05</StateDst>
    <Year>2026</Year>
    <FilingDate>7/9/2026</FilingDate>
    <DocID>20031111</DocID>
  </Member>
  <Member>
    <Prefix>Hon.</Prefix>
    <Last>Fleischmann</Last>
    <First>Charles J. "Chuck"</First>
    <Suffix />
    <FilingType>P</FilingType>
    <StateDst>TN03</StateDst>
    <Year>2026</Year>
    <FilingDate>3/20/2026</FilingDate>
    <DocID>9115704</DocID>
  </Member>
  <Member>
    <Prefix>Hon.</Prefix>
    <Last>Gottheimer</Last>
    <First>Josh</First>
    <Suffix />
    <FilingType>A</FilingType>
    <StateDst>NJ05</StateDst>
    <Year>2026</Year>
    <FilingDate>7/20/2026</FilingDate>
    <DocID>20032222</DocID>
  </Member>
  <Member>
    <Prefix />
    <Last>Abel</Last>
    <First>William P.</First>
    <Suffix />
    <FilingType>C</FilingType>
    <StateDst>TX31</StateDst>
    <Year>2026</Year>
    <FilingDate>5/13/2026</FilingDate>
    <DocID>10078016</DocID>
  </Member>
</FinancialDisclosure>
"""

MEMBERS = [
    {
        "bioguide": "G000583",
        "last": "Gottheimer",
        "first": "Josh",
        "official_full": "Josh Gottheimer",
        "state": "NJ",
        "district": 5,
        "party": "D",
    },
    {
        "bioguide": "F000472",
        "last": "Franklin",
        "first": "Scott",
        "official_full": "C. Scott Franklin",
        "state": "FL",
        "district": 18,
        "party": "R",
    },
    {
        "bioguide": "F000459",
        "last": "Fleischmann",
        "first": "Charles J.",
        "official_full": 'Charles J. "Chuck" Fleischmann',
        "state": "TN",
        "district": 3,
        "party": "R",
    },
    {
        "bioguide": "P000197",
        "last": "Pelosi",
        "first": "Nancy",
        "official_full": "Nancy Pelosi",
        "state": "CA",
        "district": 12,
        "party": "D",
    },
]


def _doc(doc_id, **kw):
    d = {
        "doc_id": doc_id,
        "filing_type": "P",
        "display_name": "Josh Gottheimer",
        "party": "D",
        "state": "NJ",
        "committees": ["Financial Services"],
        "filing_date": "2026-07-09",
        "parsed": True,
        "reason": None,
        "rows": [],
    }
    d.update(kw)
    return d


def _row(ticker, typ="P", date="2026-06-15", amount="$15,001 - $50,000"):
    return {
        "asset": ticker,
        "ticker": ticker,
        "owner": None,
        "type": typ,
        "partial": False,
        "date": date,
        "notif_date": date,
        "amount": amount,
    }


class IndexParseTest(unittest.TestCase):
    def test_parses_all_entries_with_iso_dates(self):
        entries = cg.parse_index_xml(_INDEX_XML)
        self.assertEqual(len(entries), 5)
        e = entries[0]
        self.assertEqual(e["last"], "Gottheimer")
        self.assertEqual(e["first"], "Josh")
        self.assertEqual(e["filing_type"], "P")
        self.assertEqual(e["state_dst"], "NJ05")
        self.assertEqual(e["filing_date"], "2026-07-09")
        self.assertEqual(e["doc_id"], "20031111")

    def test_ptr_entries_filters_and_dedupes(self):
        entries = cg.parse_index_xml(_INDEX_XML)
        ptrs = cg.ptr_entries(entries)
        self.assertEqual([p["doc_id"] for p in ptrs], ["20031111", "9115704"])

    def test_rejects_doctype_and_entities(self):
        # stdlib ET without defusedxml: fail closed on DTD constructs
        evil = '<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "b">]><x>&a;</x>'
        with self.assertRaises(ValueError):
            cg.parse_index_xml(evil)

    def test_plan_updates_new_vs_known(self):
        entries = cg.parse_index_xml(_INDEX_XML)
        new_p, new_a = cg.plan_updates(entries, {})
        self.assertEqual([e["doc_id"] for e in new_p], ["20031111", "9115704"])
        self.assertEqual([e["doc_id"] for e in new_a], ["20032222"])
        known = {"20031111": {}, "9115704": {}, "20032222": {}}
        new_p, new_a = cg.plan_updates(entries, known)
        self.assertEqual(new_p, [])
        self.assertEqual(new_a, [])


class PtrExtractionTest(unittest.TestCase):
    """The fixture is the verbatim pypdf text of the real e-filed PTR
    20034201 (Hon. Mark Alford, MO04, filed 2026-03-31), NULs included."""

    def test_row_count_and_tickers(self):
        rows = cg.extract_ptr_rows(FIXTURE)
        self.assertEqual(
            [r["ticker"] for r in rows],
            ["AMZN", "AAPL", "T", "BRK.B", "DIA", "QQQ", "PYPL", "SPYB", "SPYB"],
        )

    def test_row_fields(self):
        rows = cg.extract_ptr_rows(FIXTURE)
        r = rows[0]
        self.assertIn("Amazon.com", r["asset"])
        self.assertEqual(r["type"], "S")
        self.assertTrue(r["partial"])
        self.assertEqual(r["date"], "2026-03-16")
        self.assertEqual(r["notif_date"], "2026-03-16")
        self.assertEqual(r["amount"], "$1,001 - $15,000")
        self.assertIn("AT&T", rows[2]["asset"])

    def test_no_parens_ticker_fallback(self):
        rows = cg.extract_ptr_rows(FIXTURE)
        self.assertEqual(rows[4]["ticker"], "DIA")  # "NYSEARCA: DIA [OT]"
        self.assertEqual(rows[5]["ticker"], "QQQ")  # "Invesco QQQ [OT]"

    def test_purchase_owner_and_wrapped_amount(self):
        text = (
            "SP Emergent BioSolutions, Inc.\n"
            "(EBS) [ST]\n"
            "P 06/15/2026 07/09/2026 $15,001 -\n"
            "$50,000\n"
        )
        rows = cg.extract_ptr_rows(text)
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual(r["ticker"], "EBS")
        self.assertEqual(r["type"], "P")
        self.assertFalse(r["partial"])
        self.assertEqual(r["owner"], "SP")
        self.assertEqual(r["date"], "2026-06-15")
        self.assertEqual(r["notif_date"], "2026-07-09")
        self.assertEqual(r["amount"], "$15,001 - $50,000")

    def test_bond_rows_type_glued_to_bracket_code(self):
        # verbatim shape from live PTR 20035106 (Beyer, 2026-08-01): the
        # type letter fuses to the asset-code bracket ("[GS]E 07/26/...")
        text = (
            "JT King Cnty Wash 4.00% 12/01/32 [GS]E 07/26/202608/01/2026$15,001 -\n"
            "$50,000\n"
            "F S: New\n"
            "S O: Stocks, Bonds, & Mutual Funds\n"
            "D: Called Security, $35,000\n"
            "JT Tri-Creek 5.00% 7/15/33 [GS] P 07/27/202608/01/2026$50,001 -\n"
            "$100,000\n"
        )
        rows = cg.extract_ptr_rows(text)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["type"], "E")
        self.assertEqual(rows[0]["owner"], "JT")
        self.assertIsNone(rows[0]["ticker"])  # bonds have none; never fake one
        self.assertIn("King Cnty Wash", rows[0]["asset"])
        self.assertNotIn("Tri-Creek", rows[0]["asset"])
        self.assertEqual(rows[0]["amount"], "$15,001 - $50,000")
        self.assertEqual(rows[1]["type"], "P")
        self.assertEqual(rows[1]["amount"], "$50,001 - $100,000")

    def test_two_rows_flattened_onto_one_line(self):
        text = (
            "Foo Inc. (FOO) [ST] P 01/02/2026 01/05/2026 $1,001 - $15,000 "
            "Bar Corp (BAR) [ST] S 01/03/2026 01/05/2026 $1,001 - $15,000\n"
        )
        rows = cg.extract_ptr_rows(text)
        self.assertEqual([r["ticker"] for r in rows], ["FOO", "BAR"])
        self.assertEqual([r["type"] for r in rows], ["P", "S"])

    def test_bracket_fallback_never_invents_tickers(self):
        # live PTR 20035007: "...Fund Class S [OT]" must NOT yield ticker "S"
        # (SentinelOne false alert); generic suffixes must not qualify either
        text = (
            "SP Oaktree Strategic Credit Fund Class S\n"
            "[OT]\n"
            "P 06/30/2026 07/09/2026 $1,001 - $15,000\n"
        )
        rows = cg.extract_ptr_rows(text)
        self.assertIsNone(rows[0]["ticker"])
        text2 = "SPDR Gold Trust ETF [OT]\nP 06/30/2026 07/09/2026 $1,001 - $15,000\n"
        self.assertIsNone(cg.extract_ptr_rows(text2)[0]["ticker"])
        # single-letter tickers still work when the form parenthesizes them
        text3 = "AT&T Inc. (T) [ST]\nS 06/30/2026 07/09/2026 $1,001 - $15,000\n"
        self.assertEqual(cg.extract_ptr_rows(text3)[0]["ticker"], "T")

    def test_exchange_type(self):
        text = "Some Fund (XYZ) [OT]\nE 01/02/2026 01/03/2026 $1,001 - $15,000\n"
        rows = cg.extract_ptr_rows(text)
        self.assertEqual(rows[0]["type"], "E")
        self.assertEqual(rows[0]["ticker"], "XYZ")

    def test_scanned_detection(self):
        self.assertTrue(cg.looks_scanned("\n"))
        self.assertTrue(cg.looks_scanned(""))
        self.assertTrue(cg.looks_scanned("abc"))
        self.assertFalse(cg.looks_scanned(FIXTURE))


class MatchMemberTest(unittest.TestCase):
    def test_seat_and_last_name(self):
        self.assertEqual(
            cg.match_member("Gottheimer", "Josh", "NJ05", MEMBERS), "G000583"
        )

    def test_honorific_and_nickname_noise(self):
        self.assertEqual(
            cg.match_member("Fleischmann", 'Charles J. "Chuck"', "TN03", MEMBERS),
            "F000459",
        )

    def test_mangled_first_name_still_matches_on_seat(self):
        # the 'Scott Scott Franklin' lesson: seat + last name wins
        self.assertEqual(
            cg.match_member("Franklin", "Scott Scott", "FL18", MEMBERS), "F000472"
        )

    def test_seat_holder_name_mismatch_returns_none(self):
        self.assertIsNone(cg.match_member("Smith", "John", "NJ05", MEMBERS))

    def test_ambiguous_returns_none(self):
        dup = MEMBERS + [dict(MEMBERS[0], bioguide="G999999")]
        self.assertIsNone(cg.match_member("Gottheimer", "Josh", "NJ05", dup))

    def test_name_fallback_when_seat_moved(self):
        # redistricting: filer's old district no longer matches, unique
        # last+first+state still resolves
        self.assertEqual(
            cg.match_member("Pelosi", "Nancy", "CA11", MEMBERS), "P000197"
        )

    def test_unknown_returns_none(self):
        self.assertIsNone(cg.match_member("Nobody", "At All", "ZZ99", MEMBERS))


class LegislatorDataTest(unittest.TestCase):
    def test_slim_legislators_keeps_current_reps_only(self):
        raw = [
            {
                "id": {"bioguide": "G000583"},
                "name": {
                    "first": "Josh",
                    "last": "Gottheimer",
                    "official_full": "Josh Gottheimer",
                },
                "terms": [
                    {"type": "rep", "state": "NJ", "district": 5, "party": "Democrat"}
                ],
            },
            {
                "id": {"bioguide": "S000033"},
                "name": {"first": "Bernard", "last": "Sanders"},
                "terms": [{"type": "sen", "state": "VT", "party": "Independent"}],
            },
        ]
        slim = cg.slim_legislators(raw)
        self.assertEqual(len(slim), 1)
        m = slim[0]
        self.assertEqual(m["bioguide"], "G000583")
        self.assertEqual(m["state"], "NJ")
        self.assertEqual(m["district"], 5)
        self.assertEqual(m["party"], "D")
        self.assertEqual(m["official_full"], "Josh Gottheimer")

    def test_committee_rollup(self):
        membership = {
            "HSAS": [{"bioguide": "X1"}],
            "HSAS28": [{"bioguide": "X2"}],
            "HSBA": [{"bioguide": "X1"}],
        }
        committees = [
            {"type": "house", "name": "House Committee on Armed Services",
             "thomas_id": "HSAS"},
            {"type": "house", "name": "House Committee on Financial Services",
             "thomas_id": "HSBA"},
        ]
        cmap = cg.build_committee_map(membership, committees)
        self.assertEqual(cmap["X1"], ["Armed Services", "Financial Services"])
        self.assertEqual(cmap["X2"], ["Armed Services"])  # subcommittee roll-up


class FormattingTest(unittest.TestCase):
    def test_fmt_amount(self):
        self.assertEqual(cg.fmt_amount("$1,001 - $15,000"), "$1k-$15k")
        self.assertEqual(cg.fmt_amount("$15,001 - $50,000"), "$15k-$50k")
        self.assertEqual(cg.fmt_amount("$500,001 - $1,000,000"), "$500k-$1M")
        self.assertEqual(cg.fmt_amount("$1,000,001 - $5,000,000"), "$1M-$5M")
        self.assertEqual(cg.fmt_amount("Over $50,000,000"), "$50M+")
        self.assertEqual(cg.fmt_amount("$15,001 +"), "$15k+")
        # unparseable comes back verbatim, never crashes
        self.assertEqual(cg.fmt_amount("n/a"), "n/a")

    def test_fmt_alert_matches_spec_example(self):
        doc = _doc("20031111")
        row = _row("EBS")
        self.assertEqual(
            cg.fmt_alert(doc, row),
            "🏛 Rep. Josh Gottheimer (D-NJ, Financial Services) filed: "
            "bought EBS $15k-$50k, traded Jun 15, filed Jul 9 (24d lag)",
        )

    def test_fmt_alert_without_committee(self):
        doc = _doc("20031111", committees=[])
        line = cg.fmt_alert(doc, _row("EBS", typ="S"))
        self.assertIn("(D-NJ)", line)
        self.assertIn("sold EBS", line)

    def test_compose_digest(self):
        self.assertIsNone(cg.compose_digest([], 3))
        text = cg.compose_digest(["line1"], 2)
        self.assertIn("line1", text)
        self.assertIn("2 paper filing", text)
        self.assertIsNotNone(cg.compose_digest(["line1"], 0))
        self.assertNotIn("paper", cg.compose_digest(["line1"], 0))


class AlertDedupeTest(unittest.TestCase):
    def test_alerts_fire_once_and_skip_amendments(self):
        docs = {
            "1": _doc("1", rows=[_row("EBS"), _row("XXXX")]),
            "2": _doc("2", filing_type="A", rows=[_row("EBS")]),
            "3": _doc("3", parsed=False, reason="scanned", rows=[]),
        }
        watch = {"EBS"}
        lines, keys = cg.alert_lines(docs, ["1", "2", "3"], watch, set())
        self.assertEqual(len(lines), 1)
        self.assertIn("EBS", lines[0])
        self.assertEqual(keys, ["1:EBS"])
        # second pass with the recorded keys: nothing new
        lines2, keys2 = cg.alert_lines(docs, ["1", "2", "3"], watch, set(keys))
        self.assertEqual(lines2, [])
        self.assertEqual(keys2, [])

    def test_no_watch_hit_no_lines(self):
        docs = {"1": _doc("1", rows=[_row("NVDA")])}
        lines, keys = cg.alert_lines(docs, ["1"], {"EBS"}, set())
        self.assertEqual(lines, [])
        self.assertEqual(keys, [])


class PullQueryTest(unittest.TestCase):
    def _docs(self):
        return {
            "1": _doc(
                "1",
                filing_date="2026-07-09",
                rows=[_row("NVDA", date="2026-06-15"), _row("EBS", date="2026-06-20")],
            ),
            "2": _doc(
                "2",
                display_name="Mark Alford",
                party="R",
                state="MO",
                filing_date="2026-03-31",
                rows=[_row("AMZN", typ="S", date="2026-03-16")],
            ),
            "3": _doc("3", parsed=False, reason="scanned", rows=[]),
        }

    def test_select_rows_newest_first_capped(self):
        docs = {
            str(i): _doc(str(i), filing_date=f"2026-07-{i:02d}", rows=[_row("NVDA")])
            for i in range(1, 15)
        }
        rows = cg.select_rows(docs)
        self.assertEqual(len(rows), 10)
        self.assertEqual(rows[0]["filing_date"], "2026-07-14")

    def test_select_rows_ticker_filter(self):
        rows = cg.select_rows(self._docs(), ticker="nvda")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["ticker"], "NVDA")
        # slash symbology normalizes to dots
        self.assertEqual(cg.normalize_ticker("brk/b"), "BRK.B")
        self.assertEqual(cg.normalize_ticker("$amd"), "AMD")

    def test_parse_query(self):
        self.assertEqual(cg.parse_query("congress trades NVDA", {}), "NVDA")
        self.assertIsNone(cg.parse_query("recent congress trades", {}))
        self.assertEqual(cg.parse_query("show congress trades for $amd", {}), "AMD")
        self.assertEqual(cg.parse_query("anything", {"ticker": "nvda"}), "NVDA")

    def test_watch_set(self):
        extras = {"congress": {"tickers": ["nvda", "$LMT"]}}
        items = [
            {"kind": "ticker", "query": "amd"},
            {"kind": "movie", "query": "Heat"},
            {"ticker": "ebs"},
        ]
        self.assertEqual(
            cg.watch_set(extras, items), {"NVDA", "LMT", "AMD", "EBS"}
        )

    def test_watch_set_accepts_real_watchlist_schema(self):
        # watchlist._do_add persists {"type": "ticker", "query": ...} — the
        # actual schema of DATA/watchlist.json. The congress watch set must
        # accept it, or watchlist tickers never join the nightly alerts.
        items = [
            {"type": "ticker", "query": "nvda", "added": 1.0},
            {"type": "movie", "query": "Heat", "added": 1.0},
            {"type": "artist", "query": "fakemink", "added": 1.0},
        ]
        self.assertEqual(cg.watch_set({}, items), {"NVDA"})


class FetchErrorRetryTest(unittest.TestCase):
    """A doc recorded with reason='fetch-error' must be re-planned on later
    nights (a one-night Clerk outage is not permanent data loss), and rest
    as a permanent skip once the retry cap is reached."""

    def _docs_with(self, **fetch_err_kw):
        d = {"filing_type": "P", "reason": "fetch-error", "parsed": False}
        d.update(fetch_err_kw)
        return {
            "20031111": d,
            "9115704": {"filing_type": "P", "parsed": True, "reason": None},
            "20032222": {"filing_type": "A", "reason": "amendment"},
        }

    def test_fetch_error_doc_is_replanned(self):
        entries = cg.parse_index_xml(_INDEX_XML)
        new_p, new_a = cg.plan_updates(entries, self._docs_with(attempts=1))
        self.assertEqual([e["doc_id"] for e in new_p], ["20031111"])
        self.assertEqual(new_a, [])

    def test_legacy_fetch_error_doc_without_attempts_is_replanned(self):
        entries = cg.parse_index_xml(_INDEX_XML)
        new_p, _ = cg.plan_updates(entries, self._docs_with())
        self.assertEqual([e["doc_id"] for e in new_p], ["20031111"])

    def test_fetch_error_rests_after_cap(self):
        entries = cg.parse_index_xml(_INDEX_XML)
        new_p, _ = cg.plan_updates(
            entries, self._docs_with(attempts=cg.FETCH_RETRY_MAX)
        )
        self.assertEqual(new_p, [])

    def test_other_recorded_reasons_never_replan(self):
        entries = cg.parse_index_xml(_INDEX_XML)
        for reason in ("scanned", "no_rows", "baseline-skip", None):
            docs = self._docs_with(reason=reason)
            new_p, _ = cg.plan_updates(entries, docs)
            self.assertEqual(new_p, [], f"reason={reason!r} must not re-plan")


_TICK_INDEX_XML = """<?xml version="1.0" encoding="utf-8"?>
<FinancialDisclosure>
  <Member>
    <Prefix>Hon.</Prefix>
    <Last>Gottheimer</Last>
    <First>Josh</First>
    <Suffix />
    <FilingType>P</FilingType>
    <StateDst>NJ05</StateDst>
    <Year>2026</Year>
    <FilingDate>7/9/2026</FilingDate>
    <DocID>20039999</DocID>
  </Member>
</FinancialDisclosure>
"""


def _index_zip(xml_text: str = _TICK_INDEX_XML) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("2026FD.xml", xml_text)
    return buf.getvalue()


_TICK_NOW = datetime(2026, 8, 4, 21, 0, tzinfo=timezone.utc).timestamp()


class TickFetchErrorRetryTest(unittest.TestCase):
    """_tick end-to-end (network mocked): each failed night increments the
    doc's attempts counter; after FETCH_RETRY_MAX the PDF is never fetched
    again."""

    def test_attempts_increment_then_permanent_skip(self):
        with tempfile.TemporaryDirectory() as td:
            state_path = Path(td) / "congress_state.json"
            state_path.write_text(json.dumps({
                "docs": {"1": {"doc_id": "1", "filing_type": "P",
                               "filing_date": "2026-07-01", "parsed": True,
                               "reason": None, "rows": []}},
                "alerted": [], "baselined_at": 1.0,
            }))
            pdf_calls = {"n": 0}

            def fake_fetch(url, ua=cg.USER_AGENT):
                if "ptr-pdfs" in url:
                    pdf_calls["n"] += 1
                    raise OSError("clerk timeout")
                return _index_zip()

            with mock.patch.object(cg, "_fetch", fake_fetch), \
                 mock.patch.object(cg, "STATE_PATH", state_path), \
                 mock.patch.object(cg, "WATCHLIST_PATH", Path(td) / "wl.json"), \
                 mock.patch.object(cg, "_legislator_cache",
                                   lambda ua, ts: {"members": [], "committees": {}}), \
                 mock.patch.object(cg, "FETCH_PAUSE_S", 0):
                for expect_attempts in (1, 2, 3):
                    cg.CongressPlugin._tick({}, now_ts=_TICK_NOW)
                    doc = json.loads(state_path.read_text())["docs"]["20039999"]
                    self.assertEqual(doc["reason"], "fetch-error")
                    self.assertEqual(doc.get("attempts"), expect_attempts)
                self.assertEqual(pdf_calls["n"], 3)
                # night 4: rests as a permanent skip — no further fetch
                cg.CongressPlugin._tick({}, now_ts=_TICK_NOW)
                self.assertEqual(pdf_calls["n"], 3)


class XxeGuardPaddingTest(unittest.TestCase):
    def test_rejects_doctype_pushed_past_4k_by_prolog_comment(self):
        # XML permits an arbitrarily long comment before the DOCTYPE; padding
        # the prolog must not smuggle DTD constructs past the guard.
        evil = (
            '<?xml version="1.0"?><!--' + "x" * 5000 + "-->"
            '<!DOCTYPE x [<!ENTITY a "b">]><x>&a;</x>'
        )
        with self.assertRaises(ValueError):
            cg.parse_index_xml(evil)


class YearRolloverTest(unittest.TestCase):
    """The Clerk appends January-processed paper filings to the OLD year's
    index; January ticks must fetch both years or those docs are lost."""

    def test_january_fetches_both_years(self):
        self.assertEqual(cg.years_to_fetch(date(2027, 1, 15)), [2027, 2026])
        self.assertEqual(cg.years_to_fetch(date(2027, 1, 1)), [2027, 2026])
        self.assertEqual(cg.years_to_fetch(date(2027, 1, 31)), [2027, 2026])

    def test_rest_of_year_fetches_current_only(self):
        self.assertEqual(cg.years_to_fetch(date(2026, 8, 4)), [2026])
        self.assertEqual(cg.years_to_fetch(date(2026, 2, 1)), [2026])
        self.assertEqual(cg.years_to_fetch(date(2026, 12, 31)), [2026])


class PruneStateTest(unittest.TestCase):
    def test_prunes_old_docs_and_their_alert_keys(self):
        today = date(2027, 9, 1)
        docs = {
            "old": _doc("old", filing_date="2026-07-01", rows=[_row("NVDA")]),
            "new": _doc("new", filing_date="2027-08-20", rows=[_row("EBS")]),
            "undated": _doc("undated", filing_date=""),  # bad data: keep
        }
        alerted = {"old:NVDA", "new:EBS"}
        kept, kept_alerted = cg.prune_state(docs, alerted, today)
        self.assertEqual(set(kept), {"new", "undated"})
        self.assertEqual(kept_alerted, {"new:EBS"})

    def test_exactly_400_days_old_is_kept(self):
        today = date(2027, 9, 1)
        edge = date.fromordinal(today.toordinal() - cg.PRUNE_AGE_DAYS)
        docs = {"edge": _doc("edge", filing_date=edge.isoformat())}
        kept, kept_alerted = cg.prune_state(docs, {"edge:NVDA"}, today)
        self.assertIn("edge", kept)
        self.assertEqual(kept_alerted, {"edge:NVDA"})

    def test_tick_prunes_ancient_docs(self):
        # end-to-end: a doc >400 days old disappears from persisted state
        with tempfile.TemporaryDirectory() as td:
            state_path = Path(td) / "congress_state.json"
            state_path.write_text(json.dumps({
                "docs": {
                    "ancient": {"doc_id": "ancient", "filing_type": "P",
                                "filing_date": "2024-01-05", "parsed": True,
                                "reason": None, "rows": []},
                    "fresh": {"doc_id": "fresh", "filing_type": "P",
                              "filing_date": "2026-07-01", "parsed": True,
                              "reason": None, "rows": []},
                },
                "alerted": ["ancient:NVDA", "fresh:EBS"], "baselined_at": 1.0,
            }))
            empty = _index_zip(
                '<?xml version="1.0"?><FinancialDisclosure></FinancialDisclosure>'
            )
            with mock.patch.object(cg, "_fetch", lambda url, ua=None: empty), \
                 mock.patch.object(cg, "STATE_PATH", state_path), \
                 mock.patch.object(cg, "WATCHLIST_PATH", Path(td) / "wl.json"), \
                 mock.patch.object(cg, "_legislator_cache",
                                   lambda ua, ts: {"members": [], "committees": {}}):
                cg.CongressPlugin._tick({}, now_ts=_TICK_NOW)
            state = json.loads(state_path.read_text())
            self.assertEqual(set(state["docs"]), {"fresh"})
            self.assertEqual(state["alerted"], ["fresh:EBS"])


class AmendmentCaveatTest(unittest.TestCase):
    """Serving rows for a member with an amendment on file must carry a
    caveat — superseded rows must not read as current fact."""

    def _docs(self):
        return {
            "1": _doc("1", bioguide="G000583", rows=[_row("NVDA")]),
            "2": _doc("2", filing_type="A", parsed=False, reason="amendment",
                      bioguide="G000583", filing_date="2026-07-20", rows=[]),
        }

    def test_note_when_served_member_has_amendment(self):
        docs = self._docs()
        rows = cg.select_rows(docs)
        note = cg.amendment_note(docs, rows)
        self.assertIsNotNone(note)
        self.assertIn("amendment", note)
        self.assertIn("superseded", note)

    def test_no_note_without_amendments(self):
        docs = {"1": _doc("1", bioguide="G000583", rows=[_row("NVDA")])}
        self.assertIsNone(cg.amendment_note(docs, cg.select_rows(docs)))

    def test_no_note_when_amendment_is_another_member(self):
        docs = {
            "1": _doc("1", bioguide="G000583", rows=[_row("NVDA")]),
            "2": _doc("2", filing_type="A", parsed=False, reason="amendment",
                      bioguide="F000459", display_name="Chuck Fleischmann",
                      rows=[]),
        }
        self.assertIsNone(cg.amendment_note(docs, cg.select_rows(docs)))

    def test_unmatched_member_falls_back_to_display_name(self):
        docs = {
            "1": _doc("1", bioguide=None, display_name="Jane Doe",
                      rows=[_row("NVDA")]),
            "2": _doc("2", filing_type="A", parsed=False, reason="amendment",
                      bioguide=None, display_name="Jane Doe", rows=[]),
        }
        self.assertIsNotNone(cg.amendment_note(docs, cg.select_rows(docs)))

    def test_pull_reply_carries_the_caveat(self):
        class FakeTasks:
            async def run_sync(self, fn, *a, **kw):
                return fn(*a, **kw)

        class FakeCtx:
            tasks = FakeTasks()

        with tempfile.TemporaryDirectory() as td:
            state_path = Path(td) / "congress_state.json"
            state_path.write_text(json.dumps({"docs": self._docs()}))
            msg = Message(chat_id="c", text="congress trades NVDA",
                          source="imessage")
            with mock.patch.object(cg, "STATE_PATH", state_path):
                reply = asyncio.run(
                    cg.CongressPlugin().handle(msg, {}, FakeCtx())
                )
        self.assertIn("NVDA", reply.text)
        self.assertIn("amendment(s) on file", reply.text)
        self.assertIn("superseded", reply.text)


if __name__ == "__main__":
    unittest.main()
