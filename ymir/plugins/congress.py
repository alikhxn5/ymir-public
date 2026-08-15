"""congress — House financial-disclosure (PTR) watcher on official sources.

WHY: congressional stock disclosures are public record with a mean ~48-day
filing lag. The backtested copy-trade edge is illusory (the LosingLoonies
controls killed it), so every message here is framed as DISCLOSURE NEWS,
never a trading signal. The habit worth copying from that repo: verify
against the primary House Clerk document, not a vendor's re-typing.

Data flow (all keyless, stdlib urllib, custom User-Agent):
  1. Nightly zip: disclosures-clerk.house.gov .../financial-pdfs/{year}FD.zip
     — an INDEX only (Name, FilingType, StateDst, FilingDate, DocID), no
     tickers. FilingType P = PTR. During January the PREVIOUS year's index
     is fetched too: the Clerk keeps appending January-processed paper
     filings to the old year's file, and fetching only the new year would
     silently drop them.
  2. New P DocIDs vs DATA/congress_state.json are fetched as PDFs from
     .../ptr-pdfs/{year}/{DocID}.pdf and parsed with pypdf. E-filed PTRs
     (8-digit DocIDs starting "2") carry a text layer; paper filings are
     scanned images with NO text layer — those are counted and recorded
     with parsed=false, never OCR'd. Amendments (FilingType A) are recorded
     so they never look new, and never alert; the Clerk index gives no link
     to the DocID an amendment corrects, so pull replies instead carry a
     per-member caveat whenever an amendment is on file.
  3. Identity: index names are matched to BioGuideIDs via the public-domain
     unitedstates/congress-legislators JSONs (slimmed cache in
     DATA/congress_legislators.json, weekly refresh) by last name + seat —
     never keyed on raw name strings (the 'Scott Scott Franklin' lesson).
     Ambiguous matches store bioguide=null rather than guessing. Committee
     membership rides along so alerts can say "sits on Armed Services".

Alerts: first run BASELINES SILENTLY (records every current filing, alerts
nothing). Afterwards, a new parsed filing alerts only when it names a ticker
in the owner's watch set (DATA/watchlist.json type="ticker" items plus
extras congress.tickers), debounced per (DocID, ticker) in the state file.
State is written before notify, so a failed send drops rather than repeats.

Failure modes: PDF table layouts are heterogeneous — this is an 80% parser.
Rows it cannot read leave the filing recorded with parsed=false (reason
"scanned" / "no_rows" / "fetch-error") instead of wrong data. fetch-error
docs are re-planned on later nights until FETCH_RETRY_MAX attempts — a
one-night Clerk outage must not become permanent data loss — then rest as
permanent skips. Docs filed more than PRUNE_AGE_DAYS ago are pruned each
tick so state never grows without bound. No LLM calls anywhere in the job:
pure python, no Max quota spent.
"""

from __future__ import annotations

import io
import json
import re
import time
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from datetime import date, datetime, timedelta, timezone

from .. import log
from ..config import DATA
from ..events import Message, Reply
from ..util import write_json_atomic
from .base import Context, Plugin

_log = log.get("congress")

STATE_PATH = DATA / "congress_state.json"
LEGIS_CACHE = DATA / "congress_legislators.json"
WATCHLIST_PATH = DATA / "watchlist.json"

_CLERK = "https://disclosures-clerk.house.gov/public_disc"
INDEX_URL = _CLERK + "/financial-pdfs/{year}FD.zip"
PDF_URL = _CLERK + "/ptr-pdfs/{year}/{doc_id}.pdf"
_US_GH = "https://unitedstates.github.io/congress-legislators"
LEGIS_URL = _US_GH + "/legislators-current.json"
MEMBERSHIP_URL = _US_GH + "/committee-membership-current.json"
COMMITTEES_URL = _US_GH + "/committees-current.json"

# No contact email baked in (public repo): override via extras congress.user_agent.
USER_AGENT = "ymir/1.0 (personal financial-disclosure watcher)"
TIMEOUT = 30
FETCH_PAUSE_S = 0.5  # courtesy pause between PDF fetches
MAX_FETCH_PER_TICK = 40  # backlog drains across nights instead of hammering
DEFAULT_BASELINE_PARSE = 25  # newest PTRs parsed on first run, for pull queries
LEGIS_REFRESH_S = 7 * 86400
SCANNED_MIN_CHARS = 50  # extracted text shorter than this = no text layer
FETCH_RETRY_MAX = 3  # fetch-error docs re-plan nightly until this many attempts
# Prune docs filed longer ago than this. 400 days exceeds the longest window
# a doc can still appear in a fetched index (January re-fetches the previous
# year), so nothing pruned can ever look new — and re-alert — again.
PRUNE_AGE_DAYS = 400


# --------------------------------------------------------------------------- #
# index XML
# --------------------------------------------------------------------------- #

def _iso_date(mdy: str) -> str:
    """'3/31/2026' -> '2026-03-31'; unparseable input comes back verbatim."""
    try:
        m, d, y = (int(x) for x in mdy.strip().split("/"))
        return date(y, m, d).isoformat()
    except (ValueError, AttributeError):
        return mdy.strip()


def parse_index_xml(xml_text: str) -> list[dict]:
    """Parse the {year}FD.xml filing index into flat entry dicts.

    stdlib ElementTree (no defusedxml in the venv): the Clerk index carries
    no DTD, so a DOCTYPE/ENTITY construct ANYWHERE in the document is refused
    outright rather than parsed — fail closed against XXE/billion-laughs. The
    whole text is scanned (the index is ~tens of KB, the scan costs nothing);
    a prefix-only window is bypassable by padding the prolog with a comment.
    """
    up = xml_text.upper()
    if "<!DOCTYPE" in up or "<!ENTITY" in up:
        raise ValueError("congress index: DTD constructs refused (XXE guard)")
    root = ET.fromstring(xml_text.lstrip("﻿"))
    entries: list[dict] = []
    for m in root.iter("Member"):
        get = lambda tag: (m.findtext(tag) or "").strip()  # noqa: E731
        entries.append(
            {
                "prefix": get("Prefix"),
                "last": get("Last"),
                "first": get("First"),
                "suffix": get("Suffix"),
                "filing_type": get("FilingType"),
                "state_dst": get("StateDst"),
                "year": get("Year"),
                "filing_date": _iso_date(get("FilingDate")),
                "doc_id": get("DocID"),
            }
        )
    return entries


def years_to_fetch(today: date) -> list[int]:
    """Index years to pull tonight, current year first.

    WHY: the Clerk keeps appending to the OLD year's index after Jan 1 —
    paper PTRs received in late December are scanned and indexed throughout
    January. Fetching only {year}FD.zip from Jan 1 would silently drop them,
    so January ticks pull both years.
    """
    return [today.year, today.year - 1] if today.month == 1 else [today.year]


def ptr_entries(entries: list[dict]) -> list[dict]:
    """FilingType P only, unique by DocID (the index repeats rows)."""
    seen: set[str] = set()
    out: list[dict] = []
    for e in entries:
        if e["filing_type"] == "P" and e["doc_id"] and e["doc_id"] not in seen:
            seen.add(e["doc_id"])
            out.append(e)
    return out


def _retryable(doc: dict) -> bool:
    """fetch-error docs re-plan until FETCH_RETRY_MAX attempts, then rest.
    Docs recorded before the counter existed count as one attempt."""
    return (
        doc.get("reason") == "fetch-error"
        and int(doc.get("attempts") or 1) < FETCH_RETRY_MAX
    )


def plan_updates(
    entries: list[dict], docs: dict
) -> tuple[list[dict], list[dict]]:
    """(new PTRs to fetch, new amendments to record-but-never-alert).

    A doc already recorded with reason='fetch-error' is re-planned while its
    attempts stay under FETCH_RETRY_MAX — a one-night Clerk outage must not
    become permanent silent data loss.
    """
    new_p = [
        e
        for e in ptr_entries(entries)
        if e["doc_id"] not in docs or _retryable(docs[e["doc_id"]] or {})
    ]
    seen: set[str] = set()
    new_a: list[dict] = []
    for e in entries:
        did = e["doc_id"]
        if e["filing_type"] == "A" and did and did not in docs and did not in seen:
            seen.add(did)
            new_a.append(e)
    return new_p, new_a


# --------------------------------------------------------------------------- #
# PTR PDF text -> transaction rows
# --------------------------------------------------------------------------- #

# "S (partial) 03/16/202603/16/2026$1,001 - $15,000" — the two dates and the
# amount often run together with no spaces, and the type letter can fuse to
# the asset-code bracket ("[GS]E 07/26/..."), hence the zero-width prefix.
_TXN_RE = re.compile(
    r"(?:^|(?<=[\s\]]))(?P<type>[PSE])\s*(?P<partial>\((?:partial|part)\))?\s+"
    r"(?P<d1>\d{1,2}/\d{1,2}/\d{4})\s*"
    r"(?P<d2>\d{1,2}/\d{1,2}/\d{4})\s*"
    r"(?P<amt>(?:Over\s+)?\$[\d,]+(?:\s*-\s*\$[\d,]+)?(?:\s*\+)?)"
)
# pypdf renders the form's small-caps labels as 1-2 letter tokens padded with
# NULs: "Filing Status:" -> "F S:", "Description:" -> "D:". Post-NUL-strip
# these are the metadata section markers.
_LABEL_RE = re.compile(r"^[A-Z][a-z]?(?:\s+[A-Z][a-z]?)*\s*:")
_CAPS_HEADER_RE = re.compile(r"^[A-Z](?:\s+[A-Z])*$")  # mangled "P T R" headers
_NOISE_RE = re.compile(
    r"^(?:ID Owner Asset Transaction|Type|Date Notification|Date|Amount Cap\.?|"
    r"Gains >|\$200\?|Filing ID #|Clerk of the House|"
    r"(?:Name|Status|State/District)\s*:|\* For the complete list)"
)
_DESC_CONT_RE = re.compile(r"@ \$|/share|\bshares\b")
_PAREN_TICKER_RE = re.compile(r"\(([A-Z][A-Z0-9./-]{0,9})\)")
# no-parens fallback ("NYSEARCA: DIA [OT]"): 2+ chars only — share-class
# letters ("Fund Class S") and corporate suffixes must never become tickers
_BRACKET_TICKER_RE = re.compile(r"([A-Z][A-Z0-9./]{1,6})\s*\[[A-Z]{2}\]\s*$")
_FALLBACK_STOP = {
    "AG", "CO", "CORP", "ETF", "ETN", "FUND", "INC", "IRA", "LLC", "LP",
    "NV", "PLC", "REIT", "SA", "SE", "TRUST", "US", "USA", "USD",
}
_BRACKET_CODE_RE = re.compile(r"\s*\[[A-Z]{2}\]")
_OWNER_RE = re.compile(r"^(SP|JT|DC)\s+")
_AMOUNT_CONT_RE = re.compile(r"-?\s*\$[\d,]+\s*")


def _is_noise(line: str) -> bool:
    return bool(
        _NOISE_RE.match(line)
        or _LABEL_RE.match(line)
        or _CAPS_HEADER_RE.match(line)
        or _DESC_CONT_RE.search(line)
    )


def normalize_ticker(s: str | None) -> str | None:
    """Upper-case, strip $, '/' class shares -> '.' (BRK/B == BRK.B)."""
    if not s:
        return None
    t = s.strip().lstrip("$").upper().replace("/", ".").rstrip(".")
    return t if re.fullmatch(r"[A-Z][A-Z0-9.]{0,6}", t) else None


def _ticker_from_asset(asset: str) -> str | None:
    parens = _PAREN_TICKER_RE.findall(asset)
    if parens:
        return normalize_ticker(parens[-1])
    m = _BRACKET_TICKER_RE.search(asset)
    if m and m.group(1) not in _FALLBACK_STOP:
        return normalize_ticker(m.group(1))
    return None


def _clean_asset(asset: str) -> str:
    """Display name: drop the [XX] code and the ticker parens, cap length."""
    s = _BRACKET_CODE_RE.sub("", asset)
    s = _PAREN_TICKER_RE.sub("", s)
    s = re.sub(r"\s+", " ", s).strip(" -–")
    if len(s) > 80:
        s = "…" + s[-79:]
    return s


def extract_ptr_rows(text: str) -> list[dict]:
    """Transaction rows from an e-filed PTR's extracted text.

    Line-oriented state machine: metadata/header/description lines are
    dropped, everything else accumulates as the pending asset name until a
    transaction pattern (type + two dates + amount range) closes a row. An
    amount split across a line break is stitched from the following line.
    """
    rows: list[dict] = []
    lines = [ln.strip() for ln in text.replace("\x00", "").splitlines()]
    buf: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        # a line may close one row and start the next ("...$15,000 Bar Corp
        # (BAR) [ST] S ..."), so the post-match remainder is reprocessed
        while True:
            line = line.strip()
            if not line or _is_noise(line):
                break
            m = _TXN_RE.search(line)
            if not m:
                buf.append(line)
                break
            pre = line[: m.start()].strip()
            if pre:
                buf.append(pre)
            amount = re.sub(r"\s+", " ", m.group("amt")).strip()
            tail = line[m.end():].strip()
            # wrapped range: "$15,001 -" ends this line, "$50,000" opens the next
            if "-" not in amount and not amount.endswith("+"):
                if tail in ("", "-") and i < len(lines) and _AMOUNT_CONT_RE.fullmatch(
                    lines[i]
                ):
                    amount = f"{amount} - {lines[i].lstrip('- ').strip()}"
                    i += 1
                    tail = ""
                else:
                    cm = re.match(r"^-\s*(\$[\d,]+)", tail)
                    if cm:
                        amount = f"{amount} - {cm.group(1)}"
                        tail = tail[cm.end():]
            asset = re.sub(r"\s+", " ", " ".join(buf)).strip()
            buf = []
            owner = None
            om = _OWNER_RE.match(asset)
            if om:
                owner, asset = om.group(1), asset[om.end():]
            rows.append(
                {
                    "asset": _clean_asset(asset),
                    "ticker": _ticker_from_asset(asset),
                    "owner": owner,
                    "type": m.group("type"),
                    "partial": bool(m.group("partial")),
                    "date": _iso_date(m.group("d1")),
                    "notif_date": _iso_date(m.group("d2")),
                    "amount": amount,
                }
            )
            line = tail
    return rows


def looks_scanned(text: str) -> bool:
    """No usable text layer -> paper filing scanned to images. Never OCR."""
    return len(re.sub(r"\s", "", text.replace("\x00", ""))) < SCANNED_MIN_CHARS


# --------------------------------------------------------------------------- #
# member identity (BioGuideID, never name strings)
# --------------------------------------------------------------------------- #

_HONORIFIC_RE = re.compile(
    r"\b(?:hon|mr|mrs|ms|dr|rep|representative)\b\.?", re.IGNORECASE
)
_SUFFIX_RE = re.compile(r"\b(?:jr|sr|ii|iii|iv|v|md)\b\.?$", re.IGNORECASE)
_NICK_RE = re.compile(r"[\"“”'‘’]+[^\"“”'‘’]*[\"“”'‘’]+")


def normalize_name(s: str) -> str:
    s = _NICK_RE.sub(" ", s or "")
    s = _HONORIFIC_RE.sub(" ", s)
    s = s.replace(".", " ").replace(",", " ")
    s = re.sub(r"\s+", " ", s).strip().lower()
    while True:
        stripped = _SUFFIX_RE.sub("", s).strip()
        if stripped == s:
            return s
        s = stripped


def _last_match(a: str, b: str) -> bool:
    """Normalized last names agree (equality or hyphen/married containment)."""
    if not a or not b:
        return False
    return a == b or a in b or b in a


def match_member(
    last: str, first: str, state_dst: str, members: list[dict]
) -> str | None:
    """Index name + seat -> BioGuideID, or None when ambiguous. Never guess."""
    st = (state_dst or "")[:2].upper()
    try:
        dnum: int | None = int((state_dst or "")[2:])
    except ValueError:
        dnum = None
    nlast = normalize_name(last)
    nfirst = normalize_name(first).split(" ")[0] if first else ""

    seat = [m for m in members if m.get("state") == st and m.get("district") == dnum]
    cands = [m for m in seat if _last_match(nlast, normalize_name(m.get("last", "")))]
    if len(cands) == 1:
        return cands[0]["bioguide"]
    if cands:
        return None  # two same-name claims on one seat: bad data, don't guess
    if seat:
        return None  # seat holder's name disagrees (late filing after turnover?)

    # seat moved (redistricting) — a unique state+last+first match still counts
    byname = [
        m
        for m in members
        if m.get("state") == st
        and _last_match(nlast, normalize_name(m.get("last", "")))
        and (not nfirst or normalize_name(m.get("first", "")).startswith(nfirst))
    ]
    if len(byname) == 1:
        return byname[0]["bioguide"]
    return None


_PARTY_LETTER = {"democrat": "D", "republican": "R", "independent": "I"}


def slim_legislators(raw: list[dict]) -> list[dict]:
    """legislators-current.json -> compact current-House cache entries."""
    out: list[dict] = []
    for leg in raw:
        try:
            term = (leg.get("terms") or [])[-1]
            if term.get("type") != "rep":
                continue
            name = leg.get("name") or {}
            party = str(term.get("party") or "").lower()
            out.append(
                {
                    "bioguide": (leg.get("id") or {}).get("bioguide", ""),
                    "last": name.get("last", ""),
                    "first": name.get("first", ""),
                    "official_full": name.get("official_full")
                    or f"{name.get('first', '')} {name.get('last', '')}".strip(),
                    "state": term.get("state", ""),
                    "district": term.get("district"),
                    "party": _PARTY_LETTER.get(party, party[:1].upper()),
                }
            )
        except (TypeError, IndexError, AttributeError):
            continue  # one malformed entry must not sink the cache
    return out


_COMMITTEE_PREFIX_RE = re.compile(
    r"^(?:House |Senate |Joint )?(?:Permanent )?(?:Select )?Committee on (?:the )?"
)


def build_committee_map(
    membership: dict, committees: list[dict]
) -> dict[str, list[str]]:
    """bioguide -> ordered committee display names, subcommittees rolled up
    to their parent (thomas_id[:4])."""
    names = {
        c.get("thomas_id", ""): _COMMITTEE_PREFIX_RE.sub("", c.get("name", ""))
        for c in committees
        if isinstance(c, dict)
    }
    out: dict[str, list[str]] = {}
    for tid in sorted(membership):
        cname = names.get(tid[:4])
        if not cname:
            continue
        for m in membership[tid] or []:
            bid = (m or {}).get("bioguide")
            if not bid:
                continue
            have = out.setdefault(bid, [])
            if cname not in have:
                have.append(cname)
    return out


# --------------------------------------------------------------------------- #
# formatting (fact, not signal)
# --------------------------------------------------------------------------- #

_VERB = {"P": "bought", "S": "sold", "E": "exchanged"}
_MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()


def _fmt_day(iso: str) -> str:
    try:
        d = date.fromisoformat(iso)
        return f"{_MONTHS[d.month - 1]} {d.day}"
    except (ValueError, TypeError):
        return iso or "?"


def _abbr_dollars(n: int) -> str:
    if n >= 1_000_000:
        v = n / 1_000_000
        return f"${v:.1f}M".replace(".0M", "M")
    v = n / 1_000
    return f"${v:.1f}k".replace(".0k", "k") if v < 1 else f"${round(v)}k"


def fmt_amount(s: str) -> str:
    """'$15,001 - $50,000' -> '$15k-$50k'; unparseable comes back verbatim."""
    nums = [int(x.replace(",", "")) for x in re.findall(r"\$([\d,]+)", s or "")]
    if not nums:
        return s
    if len(nums) >= 2:
        return f"{_abbr_dollars(nums[0])}-{_abbr_dollars(nums[1])}"
    one = _abbr_dollars(nums[0])
    if "over" in s.lower() or s.strip().endswith("+"):
        return one + "+"
    return one


def _lag_days(traded_iso: str, filed_iso: str) -> int | None:
    try:
        return (date.fromisoformat(filed_iso) - date.fromisoformat(traded_iso)).days
    except (ValueError, TypeError):
        return None


def fmt_alert(doc: dict, row: dict) -> str:
    """'🏛 Rep. Josh Gottheimer (D-NJ, Financial Services) filed: bought EBS
    $15k-$50k, traded Jun 15, filed Jul 9 (24d lag)'"""
    who = doc.get("display_name") or "Unknown member"
    paren = "-".join(x for x in (doc.get("party"), doc.get("state")) if x)
    committees = doc.get("committees") or []
    if committees:
        paren = f"{paren}, {committees[0]}" if paren else committees[0]
    verb = _VERB.get(row.get("type", ""), "traded")
    tick = row.get("ticker") or row.get("asset") or "?"
    lag = _lag_days(row.get("date", ""), doc.get("filing_date", ""))
    lag_s = f" ({lag}d lag)" if lag is not None and lag >= 0 else ""
    return (
        f"🏛 Rep. {who} ({paren}) filed: {verb} {tick} "
        f"{fmt_amount(row.get('amount', ''))}, traded {_fmt_day(row.get('date', ''))}, "
        f"filed {_fmt_day(doc.get('filing_date', ''))}{lag_s}"
    )


def compose_digest(lines: list[str], scanned_new: int) -> str | None:
    """Nightly alert text; None when there is nothing to say. The scanned
    count rides along only when an alert fires — no alert-flood, no spam."""
    if not lines:
        return None
    text = "🏛 Congress PTR watch:\n" + "\n".join(lines)
    if scanned_new:
        text += (
            f"\n(+{scanned_new} paper filing"
            f"{'s' if scanned_new != 1 else ''} not parsed — scanned images)"
        )
    return text


# --------------------------------------------------------------------------- #
# alert planning / pull queries (pure, on the state's docs map)
# --------------------------------------------------------------------------- #

def alert_lines(
    docs: dict, new_ids: list[str], watch: set[str], alerted: set[str]
) -> tuple[list[str], list[str]]:
    """Alert lines + debounce keys for new docs naming watched tickers.
    Amendments and unparsed docs never alert; one alert per (doc, ticker)."""
    lines: list[str] = []
    keys: list[str] = []
    for did in new_ids:
        doc = docs.get(did) or {}
        if doc.get("filing_type") != "P" or not doc.get("parsed"):
            continue
        seen_here: set[str] = set()
        for row in doc.get("rows") or []:
            tick = row.get("ticker")
            key = f"{did}:{tick}"
            if (
                not tick
                or tick not in watch
                or key in alerted
                or key in seen_here
            ):
                continue
            seen_here.add(key)
            keys.append(key)
            lines.append(fmt_alert(doc, row))
    return lines, keys


def watch_set(extras: dict, watchlist_items: list[dict]) -> set[str]:
    """Owner's ticker watch set: extras congress.tickers plus any
    type='ticker' items in DATA/watchlist.json (the schema watchlist._do_add
    writes; legacy kind='ticker' and bare ticker-field shapes stay accepted
    for forward-compat)."""
    out: set[str] = set()
    for t in (extras.get("congress", {}) or {}).get("tickers", []) or []:
        n = normalize_ticker(str(t))
        if n:
            out.add(n)
    for it in watchlist_items or []:
        if not isinstance(it, dict):
            continue
        cand = it.get("ticker") or (
            it.get("query")
            if it.get("type") == "ticker" or it.get("kind") == "ticker"
            else None
        )
        n = normalize_ticker(str(cand)) if cand else None
        if n:
            out.add(n)
    return out


def select_rows(
    docs: dict, ticker: str | None = None, limit: int = 10
) -> list[dict]:
    """Flatten parsed rows for pull queries, newest filing first, capped."""
    want = normalize_ticker(ticker) if ticker else None
    merged: list[dict] = []
    for doc in docs.values():
        if doc.get("filing_type") != "P":
            continue
        for row in doc.get("rows") or []:
            if want and row.get("ticker") != want:
                continue
            merged.append(
                {
                    **row,
                    "doc_id": doc.get("doc_id"),
                    "display_name": doc.get("display_name"),
                    "bioguide": doc.get("bioguide"),
                    "party": doc.get("party"),
                    "state": doc.get("state"),
                    "committees": doc.get("committees") or [],
                    "filing_date": doc.get("filing_date", ""),
                }
            )
    merged.sort(key=lambda r: (r["filing_date"], r.get("date") or ""), reverse=True)
    return merged[:limit]


def amendment_note(docs: dict, rows: list[dict]) -> str | None:
    """Caveat line when a served row's member has an amendment on file.

    WHY: the Clerk index gives no link from a FilingType A doc to the DocID
    it corrects, so a superseded original can't be flagged row-by-row. The
    honest cheap alternative: warn per member — never serve possibly-amended
    rows as unqualified current fact. Members are keyed on bioguide when
    matched, display_name otherwise (both sides are recorded the same way).
    """
    amended = {
        doc.get("bioguide") or doc.get("display_name")
        for doc in docs.values()
        if doc.get("filing_type") == "A"
    }
    amended.discard(None)
    if not amended:
        return None
    for r in rows:
        if (r.get("bioguide") or r.get("display_name")) in amended:
            return (
                "note: amendment(s) on file for this member — "
                "rows may be superseded"
            )
    return None


_ISO_DAY_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


def prune_state(
    docs: dict, alerted: set[str], today: date
) -> tuple[dict, set[str]]:
    """Drop docs filed more than PRUNE_AGE_DAYS ago, plus their alert keys.

    WHY: state is fully loaded on every pull query and rewritten every tick;
    without shedding, each Congress's filings ride along forever. Docs with
    unparseable filing dates are kept — never discard on bad data.
    """
    cutoff = (today - timedelta(days=PRUNE_AGE_DAYS)).isoformat()
    kept = {
        did: doc
        for did, doc in docs.items()
        if not _ISO_DAY_RE.fullmatch(str(doc.get("filing_date") or ""))
        or str(doc.get("filing_date")) >= cutoff
    }
    if len(kept) == len(docs):
        return docs, alerted
    return kept, {k for k in alerted if k.split(":", 1)[0] in kept}


_QUERY_STOP = {
    "A", "ALL", "ANY", "CONGRESS", "FOR", "HOUSE", "I", "IN", "LAST", "LIST",
    "ME", "NEW", "OF", "ON", "PTR", "PTRS", "RECENT", "REP", "REPS", "SHOW",
    "THE", "TRADE", "TRADES", "WHAT", "WHO",
}


def parse_query(text: str, params: dict) -> str | None:
    """Pull a ticker out of 'congress trades NVDA' / '$amd' / router params."""
    p = normalize_ticker(str(params.get("ticker") or "")) if params else None
    if p:
        return p
    m = re.search(r"\$([A-Za-z][A-Za-z0-9./]{0,6})", text or "")
    if m:
        return normalize_ticker(m.group(1))
    for tok in re.findall(r"\b[A-Z][A-Z0-9.]{0,5}\b", text or ""):
        if tok not in _QUERY_STOP:
            return normalize_ticker(tok)
    return None


def fmt_row_line(r: dict) -> str:
    who = r.get("display_name") or "Unknown"
    paren = "-".join(x for x in (r.get("party"), r.get("state")) if x)
    verb = _VERB.get(r.get("type", ""), "traded")
    tick = r.get("ticker") or r.get("asset") or "?"
    return (
        f"• filed {_fmt_day(r.get('filing_date', ''))}: Rep. {who}"
        f"{f' ({paren})' if paren else ''} {verb} {tick} "
        f"{fmt_amount(r.get('amount', ''))} (traded {_fmt_day(r.get('date', ''))})"
    )


# --------------------------------------------------------------------------- #
# blocking IO helpers (always called via ctx.tasks.run_sync)
# --------------------------------------------------------------------------- #

def _fetch(url: str, ua: str = USER_AGENT) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": ua})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return resp.read()


def _load_json(path, default):
    try:
        raw = json.loads(path.read_text())
        return raw if isinstance(raw, type(default)) else default
    except (OSError, ValueError):
        return default


def _pdf_text(pdf_bytes: bytes) -> str:
    from pypdf import PdfReader  # deferred: not needed for pull queries

    reader = PdfReader(io.BytesIO(pdf_bytes))
    return "\n".join((page.extract_text() or "") for page in reader.pages)


def _legislator_cache(ua: str, now_ts: float) -> dict:
    """Slimmed members + committee map, refreshed weekly, stale-on-failure."""
    cache = _load_json(LEGIS_CACHE, {})
    if cache.get("members") and now_ts - float(cache.get("fetched_at") or 0) < (
        LEGIS_REFRESH_S
    ):
        return cache
    try:
        members = slim_legislators(json.loads(_fetch(LEGIS_URL, ua)))
        cmap = build_committee_map(
            json.loads(_fetch(MEMBERSHIP_URL, ua)),
            json.loads(_fetch(COMMITTEES_URL, ua)),
        )
        cache = {"fetched_at": now_ts, "members": members, "committees": cmap}
        write_json_atomic(LEGIS_CACHE, cache)
    except Exception as e:  # noqa: BLE001 — stale cache beats a dead tick
        _log.warning("legislator refresh failed (%s), using cached", e)
    return cache


# --------------------------------------------------------------------------- #
# plugin
# --------------------------------------------------------------------------- #

class CongressPlugin(Plugin):
    name = "congress"
    intents = ("congress",)
    description = (
        "US House stock-trade disclosures (PTR filings): look up recent "
        "congressional trades or trades in a ticker; nightly watcher alerts "
        "on watchlist tickers. Facts from official filings, not signals."
    )

    async def handle(self, msg: Message, params: dict, ctx: Context) -> Reply:
        state = await ctx.tasks.run_sync(_load_json, STATE_PATH, {})
        docs = state.get("docs") or {}
        ticker = parse_query(msg.text or "", params or {})
        rows = select_rows(docs, ticker=ticker)
        unparsed = sum(
            1
            for d in docs.values()
            if d.get("filing_type") == "P" and d.get("reason") == "scanned"
        )
        if not docs:
            return Reply(
                text="🏛 No congress filings recorded yet — the nightly "
                "watcher hasn't completed its first pull."
            )
        if not rows:
            what = f" naming {ticker}" if ticker else ""
            return Reply(
                text=f"🏛 No parsed House PTR trades{what} in local state "
                f"({len(docs)} filings tracked, {unparsed} scanned/unparsed)."
            )
        head = f"🏛 House PTR trades{f' — {ticker}' if ticker else ''}, newest first:"
        tail = (
            f"\n({unparsed} scanned paper filing"
            f"{'s' if unparsed != 1 else ''} not parsed)"
            if unparsed
            else ""
        )
        note = amendment_note(docs, rows)
        return Reply(
            text=head + "\n" + "\n".join(fmt_row_line(r) for r in rows) + tail
            + (f"\n{note}" if note else "")
        )

    # ---- nightly job ------------------------------------------------------ #

    @staticmethod
    def _tick(extras: dict, now_ts: float | None = None) -> str | None:
        """One nightly pull. Blocking (urllib + pypdf + file IO): call via
        ctx.tasks.run_sync. Returns alert text or None. State is written
        before the caller can notify, so a failed send drops."""
        cfg = extras.get("congress", {}) or {}
        ua = str(cfg.get("user_agent") or USER_AGENT)
        now_ts = now_ts if now_ts is not None else time.time()
        today = datetime.fromtimestamp(now_ts, timezone.utc).date()
        year = today.year

        entries: list[dict] = []
        for yr in years_to_fetch(today):
            raw_zip = _fetch(INDEX_URL.format(year=yr), ua)
            with zipfile.ZipFile(io.BytesIO(raw_zip)) as zf:
                xml_name = next(n for n in zf.namelist() if n.endswith(".xml"))
                entries.extend(
                    parse_index_xml(zf.read(xml_name).decode("utf-8", "replace"))
                )

        state = _load_json(STATE_PATH, {})
        docs: dict = state.get("docs") or {}
        baseline = not docs
        new_ptrs, new_amds = plan_updates(entries, docs)

        legis = _legislator_cache(ua, now_ts)
        members = legis.get("members") or []
        cmap = legis.get("committees") or {}

        def _record(entry: dict, **kw) -> dict:
            bid = match_member(
                entry["last"], entry["first"], entry["state_dst"], members
            )
            hit = next((m for m in members if m["bioguide"] == bid), None) if bid else None
            doc = {
                "doc_id": entry["doc_id"],
                "filing_type": entry["filing_type"],
                "name": f"{entry['first']} {entry['last']}".strip(),
                "state_dst": entry["state_dst"],
                "filing_date": entry["filing_date"],
                "bioguide": bid,
                "display_name": (hit or {}).get("official_full")
                or f"{entry['first']} {entry['last']}".strip(),
                "party": (hit or {}).get("party"),
                "state": entry["state_dst"][:2],
                "committees": cmap.get(bid, []) if bid else [],
                "parsed": False,
                "reason": None,
                "rows": [],
                "seen": now_ts,
            }
            doc.update(kw)
            docs[entry["doc_id"]] = doc
            return doc

        for e in new_amds:  # recorded so they never look new; never alerted
            _record(e, reason="amendment")

        # Baseline parses only the newest few (pull-query seed data) and
        # records the rest untouched — no 300-PDF hammering on install.
        if baseline:
            budget = int(cfg.get("baseline_parse", DEFAULT_BASELINE_PARSE))
            new_ptrs.sort(key=lambda e: e["filing_date"], reverse=True)
            for e in new_ptrs[budget:]:
                _record(e, reason="baseline-skip")
            new_ptrs = new_ptrs[:budget]
        else:
            new_ptrs = new_ptrs[:MAX_FETCH_PER_TICK]

        scanned_new = 0
        fetched_ids: list[str] = []
        for e in new_ptrs:
            try:
                text = _pdf_text(
                    _fetch(PDF_URL.format(year=e["year"] or year, doc_id=e["doc_id"]), ua)
                )
            except Exception as ex:  # noqa: BLE001 — re-planned nightly to cap
                prev = docs.get(e["doc_id"]) or {}
                attempts = int(prev.get("attempts") or 0) + 1
                _log.warning(
                    "PTR %s fetch/parse failed (attempt %d/%d): %s",
                    e["doc_id"], attempts, FETCH_RETRY_MAX, ex,
                )
                _record(e, reason="fetch-error", attempts=attempts)
                continue
            if looks_scanned(text):
                scanned_new += 1
                _record(e, reason="scanned")
            else:
                rows = extract_ptr_rows(text)
                _record(e, parsed=bool(rows), rows=rows,
                        reason=None if rows else "no_rows")
            fetched_ids.append(e["doc_id"])
            time.sleep(FETCH_PAUSE_S)

        alerted: set[str] = set(state.get("alerted") or [])
        lines: list[str] = []
        if not baseline:
            watch = watch_set(extras, _load_json(WATCHLIST_PATH, []))
            lines, keys = alert_lines(docs, fetched_ids, watch, alerted)
            alerted.update(keys)

        docs, alerted = prune_state(docs, alerted, today)
        state.update(
            {
                "docs": docs,
                "alerted": sorted(alerted),
                "last_run": now_ts,
                "baselined_at": state.get("baselined_at") or now_ts,
            }
        )
        write_json_atomic(STATE_PATH, state)
        if baseline:
            _log.info(
                "congress baseline: %d filings recorded silently", len(docs)
            )
            return None
        return compose_digest(lines, scanned_new)

    async def startup(self, ctx: Context) -> None:
        cfg = ctx.extras.get("congress", {}) or {}
        if not cfg.get("enabled", True):
            _log.info("congress watcher disabled by config")
            return
        chat_id = ctx.config.imessage.chat_identifier
        if not chat_id or ctx.scheduler is None:
            return

        async def _watch() -> None:
            try:
                text = await ctx.tasks.run_sync(self._tick, ctx.extras)
            except Exception:  # noqa: BLE001 — never crash the loop
                _log.exception("congress tick failed")
                return
            if text:
                await ctx.notify(chat_id, Reply(text=text))

        ctx.scheduler.register(
            "congress_watch", _watch, at_hour=int(cfg.get("hour", 21))
        )
