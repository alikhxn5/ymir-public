"""insiders — SEC EDGAR Form 4 cluster-buy watcher.

WHY: insider open-market buys (Form 4, transactionCode P) are one of the few
free disclosure signals with a hard legal timestamp. A single buy is noise;
a NET-BUY day above a dollar threshold or >=2 distinct insiders buying the
same name within 7 days (a "cluster") is at least worth a text. This plugin
reimplements the LosingLoonies LSTM repo's insiderbuying.py flow in stdlib
(urllib + xml.etree) against the official endpoints — no API key.

Data source (all keyless, User-Agent required by SEC fair-access policy):
  - ticker -> CIK:  https://www.sec.gov/files/company_tickers.json
    (cached at DATA/edgar_ciks.json, refreshed weekly by mtime)
  - filings list:   https://data.sec.gov/submissions/CIK{10-digit}.json
  - Form 4 XML:     https://www.sec.gov/Archives/edgar/data/{cik}/{acc}/...
Fair access: UA from config (insiders.user_agent — the contact email stays
out of this public repo's source), 1s sleep between filing fetches (well
under the 10 req/s cap), and a per-run cap on filings per ticker so a first
backfill never turns into a sustained crawl.

Watched universe: extras block "insiders".tickers merged with any
type=="ticker" items in DATA/watchlist.json (loose coupling — the file is
read directly and its absence is fine).

State: DATA/insiders_state.json (write_json_atomic), per ticker: processed
accession numbers (dedupe), a rolling 90-day row window (answers pull
queries offline), and a baselined flag. First sighting of a ticker records
everything SILENTLY — no alert flood on install. Alerts only fire when a
run adds a NEW buy row, so a cluster texts once, not nightly. State is
written before notify: a failed send drops rather than repeats.

Failure modes: every network call is wrapped; an unreachable endpoint or a
malformed filing skips that ticker/filing this round without touching its
state. The job never raises and never calls the LLM (zero Max quota).
"""

from __future__ import annotations

import json
import re
import time
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta

from .. import log
from ..config import DATA
from ..events import Message, Reply
from ..util import write_json_atomic
from .base import Context, Plugin

_log = log.get("insiders")

STATE = DATA / "insiders_state.json"
CIK_CACHE = DATA / "edgar_ciks.json"
WATCHLIST_PATH = DATA / "watchlist.json"

# SEC fair-access policy asks for a contact in the UA, but this repo is
# public — the contact email lives in config (insiders.user_agent), applied
# once at startup. Same scrub lesson as the guest-security pass.
_UA_DEFAULT = "ymir-insiders/1.0 (personal research; contact set via insiders.user_agent)"
_UA = _UA_DEFAULT


def set_user_agent(extras: dict) -> None:
    """Apply the configured User-Agent. Module-global on purpose: the fetch
    helpers are plain functions and config is read once at boot."""
    global _UA
    ua = str(((extras or {}).get("insiders") or {}).get("user_agent") or "").strip()
    if ua:
        _UA = ua
_TIMEOUT = 20
_SLEEP_S = 1.0  # between filing fetches; SEC asks <=10 req/s, we do ~1
CIK_REFRESH_S = 7 * 86400
DEFAULT_THRESHOLD = 250_000.0
DEFAULT_EVERY_HOURS = 24.0
CLUSTER_WINDOW_D = 7
CLUSTER_MIN_BUYERS = 2
RETAIN_DAYS = 90  # rows kept per ticker for pull queries
MAX_FILINGS_PER_RUN = 8  # per ticker per tick; backfill catches up nightly
SEEN_CAP = 300


# --------------------------------------------------------------------------- #
# pure parsing / detection (unit-tested, no network)
# --------------------------------------------------------------------------- #

def _strip_ns(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _find_text(el: ET.Element, *path: str) -> str | None:
    """Namespace-agnostic descent: each step matches on local tag name."""
    node: ET.Element | None = el
    for name in path:
        if node is None:
            return None
        node = next((c for c in node if _strip_ns(c.tag) == name), None)
    return node.text.strip() if node is not None and node.text else None


def parse_form4(xml_str: str) -> list[dict]:
    """ownershipDocument XML -> rows for transactionCode P (buy) / S (sale).

    Row: {date, name, title, code, shares, price, value}; value is
    shares * pricePerShare (0.0 when the price element is absent, matching
    the source repo). Malformed XML returns [] — a bad filing is skipped,
    never fatal.

    Security: the XML is filer-authored, not SEC-authored. Real Form 4
    documents never declare a DTD, so any DOCTYPE/ENTITY marker is rejected
    before parsing — that closes XXE and billion-laughs without a
    defusedxml dependency (stdlib ElementTree also never resolves external
    entities, this is belt and suspenders).
    """
    head = xml_str[:4096].upper() if xml_str else ""
    if "<!DOCTYPE" in head or "<!ENTITY" in head:
        return []
    try:
        root = ET.fromstring(xml_str)
    except ET.ParseError:
        return []

    owner = ""
    title = ""
    for el in root.iter():
        tag = _strip_ns(el.tag)
        if tag == "rptOwnerName" and not owner:
            owner = (el.text or "").strip()
        elif tag == "officerTitle" and not title:
            title = (el.text or "").strip()

    rows: list[dict] = []
    for txn in root.iter():
        if _strip_ns(txn.tag) != "nonDerivativeTransaction":
            continue
        code = (_find_text(txn, "transactionCoding", "transactionCode") or "").upper()
        if code not in ("P", "S"):
            continue
        try:
            when = _find_text(txn, "transactionDate", "value") or ""
            shares = float(
                _find_text(txn, "transactionAmounts", "transactionShares", "value") or 0.0
            )
            price_txt = _find_text(
                txn, "transactionAmounts", "transactionPricePerShare", "value"
            )
            price = float(price_txt) if price_txt else 0.0
        except (TypeError, ValueError):
            continue  # one garbled transaction must not sink the filing
        rows.append(
            {
                "date": when,
                "name": owner,
                "title": title,
                "code": code,
                "shares": shares,
                "price": price,
                "value": shares * price,
            }
        )
    return rows


def _row_date(row: dict) -> date | None:
    try:
        return datetime.strptime(str(row.get("date", ""))[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def detect_events(rows: list[dict], threshold: float, today: date) -> dict:
    """Trailing-window event detection over (date, name, code, value) rows.

    Returns {cluster, buyer_totals, net, big_days}: cluster = >=2 distinct
    buyer names in the last CLUSTER_WINDOW_D days; big_days = dates whose
    single-day net (buys - sales) clears `threshold`.
    """
    cutoff = today - timedelta(days=CLUSTER_WINDOW_D)
    buyer_totals: dict[str, float] = {}
    day_net: dict[str, float] = {}
    net = 0.0
    for r in rows:
        d = _row_date(r)
        if d is None or d < cutoff or d > today:
            continue
        value = float(r.get("value") or 0.0)
        signed = value if r.get("code") == "P" else -value
        net += signed
        day_net[str(r["date"])[:10]] = day_net.get(str(r["date"])[:10], 0.0) + signed
        if r.get("code") == "P" and r.get("name"):
            buyer_totals[str(r["name"])] = buyer_totals.get(str(r["name"]), 0.0) + value
    big_days = sorted(
        (d, v) for d, v in day_net.items() if v >= threshold
    )
    return {
        "cluster": len(buyer_totals) >= CLUSTER_MIN_BUYERS,
        "buyer_totals": buyer_totals,
        "net": net,
        "big_days": big_days,
    }


def _fmt_money(v: float) -> str:
    v = float(v)
    sign = "-" if v < 0 else ""
    a = abs(v)
    if a >= 1_000_000:
        return f"{sign}${a / 1_000_000:.1f}M".replace(".0M", "M")
    if a >= 1_000:
        return f"{sign}${a / 1_000:.0f}k"
    return f"{sign}${a:.0f}"


def _fmt_buyer(name: str, title: str | None, value: float) -> str:
    label = f"{title} {name}" if title else name
    return f"{label} {_fmt_money(value)}"


def format_alert(ticker: str, ev: dict) -> str | None:
    """Flat-fact alert line, or None when neither rule fired. No advice."""
    buyers = ev.get("buyer_totals") or {}
    if ev.get("cluster"):
        ranked = sorted(buyers.items(), key=lambda kv: -kv[1])
        who = ", ".join(_fmt_buyer(n, None, v) for n, v in ranked[:3])
        return (
            f"{ticker} insider cluster: {len(buyers)} buyers, "
            f"{_fmt_money(ev.get('net', 0.0))} net this week ({who})"
        )
    big = ev.get("big_days") or []
    if big:
        d, v = big[-1]
        who = ""
        if buyers:
            top = max(buyers.items(), key=lambda kv: kv[1])
            who = f" ({_fmt_buyer(top[0], None, top[1])})"
        return f"{ticker} insider net buy: {_fmt_money(v)} on {d}{who}"
    return None


def merge_tickers(extras_tickers: list | None, watchlist_items: list | None) -> list[str]:
    """extras "insiders".tickers merged with watchlist type=="ticker" items.

    Loose coupling by design: the watchlist shape is inspected defensively,
    so a missing file, a reshape, or non-ticker items cost nothing.
    """
    out: set[str] = set()
    for t in extras_tickers or []:
        if isinstance(t, str) and t.strip():
            out.add(t.strip().upper())
    for it in watchlist_items or []:
        if not isinstance(it, dict) or it.get("type") != "ticker":
            continue
        q = str(it.get("query") or "").strip()
        if q:
            out.add(q.upper())
    return sorted(out)


def new_accessions(recent: list[str], seen: list[str]) -> list[str]:
    """Accessions in `recent` (newest first) not yet processed, order kept."""
    seen_set = set(seen)
    return [a for a in recent if a not in seen_set]


def apply_new_rows(
    ticker: str,
    entry: dict | None,
    new_rows: list[dict],
    new_accs: list[str],
    threshold: float,
    today: date,
    recent_accs: list[str] | None = None,
) -> tuple[dict, str | None]:
    """Fold one run's new filings into a ticker's state entry.

    Baseline-then-gain: a ticker seen for the first time records everything
    and stays silent. After that, an alert is only evaluated when this run
    added at least one new BUY row — which also debounces: a cluster texts
    on the filing that completed it, then never again until another buy.
    Returns (new_entry, alert_text_or_None); the caller persists the entry
    BEFORE notifying.

    Dedupe safety: `recent_accs` is EDGAR's live submissions `recent` list.
    Only accessions still in it can ever be re-offered by new_accessions,
    so `seen` is pruned to that intersection (plus this run's additions) —
    dead accessions cost nothing to drop, and live ones must NEVER be
    evicted or the nightly backfill refetches them forever (the old
    newest-first FIFO eviction livelocked tickers with more Form 4s in the
    window than SEEN_CAP, e.g. NVDA's ~566). SEEN_CAP stays as a backstop
    for the no-recent-list path and pathological payloads.
    """
    first = not (isinstance(entry, dict) and entry.get("baselined"))
    prev = entry if isinstance(entry, dict) else {}
    rows = [r for r in list(prev.get("rows") or []) + list(new_rows) if isinstance(r, dict)]
    floor = today - timedelta(days=RETAIN_DAYS)
    rows = [r for r in rows if (d := _row_date(r)) is not None and d >= floor]
    seen = [a for a in (prev.get("seen") or []) if isinstance(a, str)]
    cap = SEEN_CAP
    if recent_accs is not None:
        live = set(recent_accs)
        seen = [a for a in seen if a in live]
        # never undercut what's live, or eviction reintroduces the livelock
        cap = max(cap, len(recent_accs) + len(new_accs))
    seen.extend(a for a in new_accs if a not in seen)
    out = {
        "baselined": True,
        "rows": rows,
        "seen": seen[-cap:],
        "updated": today.isoformat(),
    }
    if first or not any(r.get("code") == "P" for r in new_rows):
        return out, None
    return out, format_alert(ticker, detect_events(rows, threshold, today))


_TICKER_RE = re.compile(r"\b([A-Z]{1,5}(?:\.[A-Z])?)\b")
_TICKER_STOPWORDS = {
    "A", "AN", "ANY", "ARE", "BUYS", "CEO", "CFO", "DID", "FOR", "FORM",
    "HAS", "IN", "INSIDER", "INSIDERS", "IS", "LAST", "ME", "NEW", "NOW",
    "OF", "ON", "SEC", "SELLS", "SHOW", "THE", "THIS", "TO", "WEEK", "WHAT",
    "WHO",
}


def extract_ticker(text: str) -> str | None:
    """First ALL-CAPS token that isn't query furniture. Case-sensitive on
    purpose: 'insider buys in amd?' must not misread lowercase words."""
    for m in _TICKER_RE.finditer(text or ""):
        tok = m.group(1)
        if tok not in _TICKER_STOPWORDS:
            return tok
    return None


def summarize(ticker: str, entry: dict | None, today: date) -> str:
    """Pull-side answer built purely from the state file (no network)."""
    if not isinstance(entry, dict) or not entry.get("rows"):
        return (
            f"No Form 4 activity cached for {ticker} yet — the nightly EDGAR "
            "job baselines it on its next pass."
        )
    floor = today - timedelta(days=RETAIN_DAYS)
    rows = [
        r for r in entry["rows"]
        if isinstance(r, dict) and (d := _row_date(r)) is not None and d >= floor
    ]
    if not rows:
        return f"No Form 4 buys or sales for {ticker} in the last {RETAIN_DAYS} days."
    rows.sort(key=lambda r: str(r.get("date")), reverse=True)
    buys = sum(float(r.get("value") or 0.0) for r in rows if r.get("code") == "P")
    sells = sum(float(r.get("value") or 0.0) for r in rows if r.get("code") == "S")
    lines = [
        f"{ticker} insiders, last {RETAIN_DAYS}d: "
        f"{_fmt_money(buys)} bought, {_fmt_money(sells)} sold "
        f"(net {_fmt_money(buys - sells)})"
    ]
    for r in rows[:6]:
        verb = "bought" if r.get("code") == "P" else "sold"
        label = str(r.get("name") or "?")
        if r.get("title"):
            label = f"{r['title']} {label}"
        value = _fmt_money(float(r.get("value") or 0.0))
        lines.append(f"  {r.get('date')}: {label} {verb} {value}")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# EDGAR transport (thin, blocking — call via ctx.tasks.run_sync; not unit-tested)
# --------------------------------------------------------------------------- #

def _get(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": _UA})
    with urllib.request.urlopen(req, timeout=_TIMEOUT) as r:
        return r.read()


def _get_json(url: str) -> dict:
    return json.loads(_get(url).decode("utf-8"))


def _load_cik_map() -> dict[str, str]:
    """ticker -> zero-padded 10-digit CIK, cached weekly at DATA/edgar_ciks.json."""
    try:
        if CIK_CACHE.exists() and time.time() - CIK_CACHE.stat().st_mtime < CIK_REFRESH_S:
            cached = json.loads(CIK_CACHE.read_text())
            if isinstance(cached, dict) and cached:
                return cached
    except (OSError, ValueError):
        pass
    raw = _get_json("https://www.sec.gov/files/company_tickers.json")
    mapping = {
        str(v["ticker"]).upper(): f"{int(v['cik_str']):010d}"
        for v in raw.values()
        if isinstance(v, dict) and v.get("ticker") and v.get("cik_str") is not None
    }
    write_json_atomic(CIK_CACHE, mapping)
    return mapping


def _recent_form4s(cik10: str) -> list[dict]:
    """[{acc, doc, filed}] for form type '4' in the submissions JSON, newest first."""
    sub = _get_json(f"https://data.sec.gov/submissions/CIK{cik10}.json")
    recent = (sub.get("filings") or {}).get("recent") or {}
    forms = recent.get("form") or []
    accs = recent.get("accessionNumber") or []
    docs = recent.get("primaryDocument") or []
    dates = recent.get("filingDate") or []
    out = []
    for form, acc, doc, filed in zip(forms, accs, docs, dates):
        if str(form).strip() == "4":
            out.append({"acc": acc, "doc": doc, "filed": filed})
    return out


def _fetch_form4_xml(cik10: str, acc: str, primary_doc: str) -> str | None:
    """The raw ownershipDocument XML for one accession, or None.

    primaryDocument is often 'xslF345X05/foo.xml' (the styled render); the
    raw XML lives at the bare filename. Falls back to the filing's index.json
    when the primary document isn't an XML at all.
    """
    base = (
        "https://www.sec.gov/Archives/edgar/data/"
        f"{int(cik10)}/{acc.replace('-', '')}"
    )
    doc = (primary_doc or "").split("/")[-1]
    if doc.lower().endswith(".xml"):
        return _get(f"{base}/{doc}").decode("utf-8", "replace")
    idx = _get_json(f"{base}/index.json")
    for item in (idx.get("directory") or {}).get("item") or []:
        name = str(item.get("name") or "")
        if name.lower().endswith(".xml") and not name.lower().startswith("xsl"):
            return _get(f"{base}/{name}").decode("utf-8", "replace")
    return None


def _read_state() -> dict:
    try:
        raw = json.loads(STATE.read_text())
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def _read_watchlist() -> list | None:
    try:
        raw = json.loads(WATCHLIST_PATH.read_text())
        return raw if isinstance(raw, list) else None
    except (OSError, ValueError):
        return None


# --------------------------------------------------------------------------- #
# plugin
# --------------------------------------------------------------------------- #

class InsidersPlugin(Plugin):
    name = "insiders"
    intents = ("insiders",)
    description = (
        "SEC Form 4 insider trades: 'insider activity for NVDA' answers from "
        "the local EDGAR cache; a nightly job alerts on cluster buys."
    )
    timeout = 60.0

    async def handle(self, msg: Message, params: dict, ctx: Context) -> Reply:
        params = params or {}
        ticker = str(params.get("ticker") or "").strip().upper() or extract_ticker(
            msg.text or ""
        )
        if not ticker:
            return Reply(
                text=(
                    "Which ticker? e.g. 'insider activity for NVDA'. I answer "
                    "from the nightly EDGAR Form 4 cache."
                )
            )
        state = await ctx.tasks.run_sync(_read_state)
        return Reply(text=summarize(ticker, state.get(ticker), date.today()))

    @staticmethod
    def _tick(extras: dict, today: date | None = None) -> list[str]:
        """One nightly pass. Blocking (urllib + file IO): run via run_sync.

        Best-effort throughout: an unreachable endpoint or unparsable filing
        skips that unit of work without touching its state, so a transient
        SEC outage can never fire a false alert or lose the dedupe cursor.
        """
        today = today or date.today()
        icfg = extras.get("insiders", {}) or {}
        try:
            threshold = float(icfg.get("net_buy_threshold_usd") or DEFAULT_THRESHOLD)
        except (TypeError, ValueError):
            threshold = DEFAULT_THRESHOLD
        tickers = merge_tickers(icfg.get("tickers"), _read_watchlist())
        if not tickers:
            return []

        try:
            ciks = _load_cik_map()
        except Exception as e:  # noqa: BLE001 — no map, no pass; try next night
            _log.warning("insiders: CIK map unavailable: %s", e)
            return []

        state = _read_state()
        alerts: list[str] = []
        dirty = False
        for ticker in tickers:
            cik = ciks.get(ticker)
            if not cik:
                _log.info("insiders: no CIK for %s, skipping", ticker)
                continue
            try:
                filings = _recent_form4s(cik)
            except Exception as e:  # noqa: BLE001
                _log.warning("insiders: submissions fetch failed for %s: %s", ticker, e)
                continue
            entry = state.get(ticker)
            seen = list((entry or {}).get("seen") or []) if isinstance(entry, dict) else []
            recent_accs = [f["acc"] for f in filings]
            fresh = new_accessions(recent_accs, seen)
            by_acc = {f["acc"]: f for f in filings}
            new_rows: list[dict] = []
            done_accs: list[str] = []
            for acc in fresh[:MAX_FILINGS_PER_RUN]:
                time.sleep(_SLEEP_S)  # SEC fair access
                try:
                    xml_str = _fetch_form4_xml(cik, acc, by_acc[acc]["doc"])
                except Exception as e:  # noqa: BLE001
                    _log.warning("insiders: filing %s fetch failed: %s", acc, e)
                    continue  # not marked seen — retried next night
                if xml_str is None:
                    done_accs.append(acc)  # no XML in the filing; don't retry
                    continue
                new_rows.extend(parse_form4(xml_str))
                done_accs.append(acc)
            if not done_accs and isinstance(entry, dict):
                continue  # nothing new and already baselined — state untouched
            entry, alert = apply_new_rows(
                ticker, entry, new_rows, done_accs, threshold, today,
                recent_accs=recent_accs,
            )
            state[ticker] = entry
            dirty = True
            if alert:
                alerts.append(alert)

        if dirty:
            # written BEFORE notify: a failed send drops rather than repeats
            write_json_atomic(STATE, state)
        return alerts

    async def startup(self, ctx: Context) -> None:
        set_user_agent(ctx.extras)
        icfg = ctx.extras.get("insiders", {}) or {}
        if icfg.get("enabled") is False:
            _log.info("insiders disabled in config, job not registered")
            return
        chat_id = ctx.config.imessage.chat_identifier
        if not chat_id or ctx.scheduler is None:
            return
        try:
            hours = float(icfg.get("every_hours") or DEFAULT_EVERY_HOURS)
        except (TypeError, ValueError):
            hours = DEFAULT_EVERY_HOURS

        async def _watch() -> None:
            try:
                alerts = await ctx.tasks.run_sync(self._tick, ctx.extras)
            except Exception:  # noqa: BLE001 — never crash the loop
                _log.exception("insiders tick failed")
                return
            for text in alerts:
                await ctx.notify(chat_id, Reply(text=text))

        ctx.scheduler.register("insiders_watch", _watch, every_hours=hours)
