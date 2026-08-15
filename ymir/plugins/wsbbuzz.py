"""wsbbuzz — nightly r/wallstreetbets ticker-mention digest.

WHY: retail-crowd attention is a (noisy, contrarian-ish) signal the markets
stack wants alongside insiders/congress/value screens. This plugin counts
which tickers WSB talked about yesterday and texts a top-5 with day-over-day
deltas — attention TREND, not sentiment (that is a possible phase 2).

Data sources, both keyless:
  * Arctic Shift (arctic-shift.photon-reddit.com) for yesterday's posts.
    Verified live: `after`/`before` take ISO timestamps, `limit` caps at 100,
    `sort=asc` enables cursor pagination on created_utc. Pushshift precedent
    says treat it as EPHEMERAL: a transient status (TRANSIENT_STATUSES) is
    retried in-round, and only a persistent failure logs and skips the round
    without touching state; raw pulls are cached per-day under DATA/wsb/ so a re-run
    (or a future backfill) refetches nothing. A day that still overflows the
    MAX_POSTS budget is NOT cached (a truncated pull frozen to disk would
    bias that day's counts forever), and day caches older than 60 days are
    pruned nightly so the directory stays bounded.
  * Nasdaq Trader symbol directories (nasdaqlisted.txt + otherlisted.txt,
    pipe-delimited) as the ticker universe. Cached at DATA/wsb_universe.txt
    — wsb's OWN file, deliberately not shared with watchlist's
    symbol_universe.txt: parse_universe strips the dotted class shares
    (BRK.B) that watchlist's validator needs, so one shared file would
    corrupt whichever plugin read second. Refreshed when older than 7 days;
    a failed refresh falls back to the stale cache rather than skipping
    the night.

Extraction is two-pass over title+selftext: $CASHTAGs first (spans stripped),
then bare 2-5 letter ALL-CAPS words. Both passes validate against the symbol
universe and a WSB-jargon stoplist; the bare-caps pass additionally drops
common English words (CASH, HOLD, MOON...) that collide with real symbols —
a cashtag is an explicit ticker reference, a shouted word is not.

Failure modes: no LLM calls (zero Max quota); the job body catches, logs and
returns; state (DATA/wsbbuzz_state.json) is written BEFORE notify so a failed
send drops rather than repeats; the first run baselines silently; a same-day
re-run (daemon restart) is a no-op.
"""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from .. import log
from ..config import DATA
from ..events import Message, Reply
from ..util import write_json_atomic
from .base import Context, Plugin

_log = log.get("wsbbuzz")

STATE = DATA / "wsbbuzz_state.json"
POSTS_DIR = DATA / "wsb"
CACHE_RETAIN_DAYS = 60  # DATA/wsb/<day>.json pruned past this age
# wsb's OWN universe cache — watchlist keeps dotted class shares in its
# symbol_universe.txt, which parse_universe strips; sharing one path made
# each refresh corrupt the other plugin's contract.
UNIVERSE_PATH = DATA / "wsb_universe.txt"
UNIVERSE_MAX_AGE_S = 7 * 86400
UNIVERSE_URLS = (
    "https://www.nasdaqtrader.com/dynamic/symdir/nasdaqlisted.txt",
    "https://www.nasdaqtrader.com/dynamic/symdir/otherlisted.txt",
)
ARCTIC_URL = "https://arctic-shift.photon-reddit.com/api/posts/search"
UA = "ymir-wsbbuzz/1.0 (personal assistant; single nightly pull)"
TIMEOUT_S = 30
PAGE_LIMIT = 100  # server 400s above this (verified live)
PAGE_SLEEP_S = 0.35
# High enough to cover observed frenzy days (~2,400 posts): the old 1000
# cut such days to their earliest UTC hours — missing the entire US session
# — and cached that truncation permanently.
MAX_POSTS = 4000
SELFTEXT_CAP = 20_000  # WSB novellas exist; the extractor needs no more
TOP_N = 5

# WSB jargon that collides with real symbols (AI, DD, EV, PM...) — usage in
# the sub swamps genuine mentions, so these are dropped in BOTH passes.
JARGON = frozenset(
    """
    DD YOLO CEO CFO CTO COO AI ETF IPO FOMO WSB OTM ITM ATM ATH GDP FED SEC
    FDA EPS PE PT EV IV ROI IRA CPI PPI FOMC YTD EOD AH PM AM LOL LMAO WTF
    IMO IMHO TLDR FYI RIP EDIT USA USD EU UK API CNBC GAAP OP TA HODL FUD
    """.split()
)

# Common English words that are also listed symbols — stopped in the
# bare-caps pass only; a $CASHTAG form still counts.
COMMON_WORDS = frozenset(
    """
    CASH HOLD GAIN LOSS MOON BUY SELL OPEN CLOSE REAL IT ALL ARE BE GO NOW
    ONE OR SO TWO UP ANY CAN FOR NEW OUT SEE TOP WAY YOU AND AT ON BY DO IF
    IN IS MY NO OF TO WE AN AS HE ME
    """.split()
)

_CASHTAG_RE = re.compile(r"\$([A-Za-z]{1,5})\b")
_BARECAPS_RE = re.compile(r"\b[A-Z]{2,5}\b")
_SYMBOL_RE = re.compile(r"[A-Z]{1,5}")


class ArcticError(RuntimeError):
    """Arctic Shift unavailable or unhappy — skip the round, keep state."""


# --------------------------------------------------------------------------- #
# pure logic (unit-tested, no network, no file IO)
# --------------------------------------------------------------------------- #

def parse_universe(text: str) -> set[str]:
    """Pipe-delimited Nasdaq Trader symbol file -> clean 1-5 letter symbols.

    Header-driven: nasdaqlisted.txt and otherlisted.txt put 'Test Issue' in
    different columns, so the column is located by name. Test issues and the
    'File Creation Time' trailer are skipped; symbols with class/preferred
    punctuation (BRK$A, AACT.U) can never match the extractor and are dropped.
    """
    lines = text.splitlines()
    if not lines:
        return set()
    header = [h.strip().lower() for h in lines[0].split("|")]
    try:
        test_col = header.index("test issue")
    except ValueError:
        return set()  # not a symbol directory file
    out: set[str] = set()
    for line in lines[1:]:
        if line.startswith("File Creation Time"):
            continue
        cols = line.split("|")
        if len(cols) <= test_col:
            continue
        if cols[test_col].strip().upper() == "Y":
            continue
        sym = cols[0].strip().upper()
        if _SYMBOL_RE.fullmatch(sym):
            out.add(sym)
    return out


def extract_tickers(text: str, universe: set[str]) -> set[str]:
    """Two-pass ticker extraction from one post's text.

    Pass 1: $CASHTAGs (case-insensitive, 1-5 letters), matched spans stripped
    so pass 2 never re-reads them. Pass 2: bare 2-5 letter ALL-CAPS words.
    Both validate against the universe and the jargon stoplist; bare caps
    additionally pass the common-English stoplist.
    """
    found: set[str] = set()

    def _take(m: re.Match) -> str:
        sym = m.group(1).upper()
        if sym in universe and sym not in JARGON:
            found.add(sym)
        return " "  # strip the span whether or not it validated

    stripped = _CASHTAG_RE.sub(_take, text)
    for m in _BARECAPS_RE.finditer(stripped):
        sym = m.group(0)
        if sym in universe and sym not in JARGON and sym not in COMMON_WORDS:
            found.add(sym)
    return found


def count_mentions(posts: list, universe: set[str]) -> dict[str, int]:
    """Distinct-post mention counts: a ticker spammed 10x in one post is 1."""
    counts: dict[str, int] = {}
    for post in posts:
        if not isinstance(post, dict):
            continue
        text = f"{post.get('title') or ''} {post.get('selftext') or ''}"
        for sym in extract_tickers(text, universe):
            counts[sym] = counts.get(sym, 0) + 1
    return counts


def rank_top(
    counts: dict[str, int], prev: dict[str, int], n: int = TOP_N
) -> list[tuple[str, int, int | None]]:
    """Top-n by count (ties alphabetical) with day-over-day delta.
    Delta is None when the symbol was absent yesterday ('new')."""
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:n]
    return [
        (sym, c, (c - prev[sym]) if sym in prev else None) for sym, c in ranked
    ]


def overlap(counts: dict[str, int], watch: set[str]) -> list[str]:
    """Watch-set symbols mentioned at all yesterday (not just top-5)."""
    return sorted(set(counts) & watch)


def watch_set(wcfg: dict, watchlist_items: list, universe: set[str]) -> set[str]:
    """Loose watch-set discovery: extras wsb.tickers plus any watchlist.json
    item whose query is already a bare ALL-CAPS 1-5 letter listed symbol
    (movie/artist queries like 'Up' stay lowercase-ish and are skipped)."""
    out: set[str] = set()
    raw = wcfg.get("tickers") if isinstance(wcfg, dict) else None
    for t in raw if isinstance(raw, list) else []:
        sym = str(t).strip().upper()
        if sym in universe:
            out.add(sym)
    for item in watchlist_items if isinstance(watchlist_items, list) else []:
        if not isinstance(item, dict):
            continue
        q = str(item.get("query") or "").strip()
        if q == q.upper() and _SYMBOL_RE.fullmatch(q) and q in universe:
            out.add(q)
    return out


def format_digest(
    day_iso: str,
    top: list[tuple[str, int, int | None]],
    watch_hits: list[str],
    vs_day: str | None = None,
) -> str | None:
    """The outbound text; None when there is nothing to say. `vs_day` names
    the comparison day when it is NOT the immediately preceding one (outage
    gap) — a 3-day drift must not read like a one-day spike."""
    if not top:
        return None
    lines = [f"🗣️ WSB buzz — {day_iso}"]
    for i, (sym, count, delta) in enumerate(top, 1):
        if delta is None:
            d = "new"
        elif vs_day:
            d = f"{delta:+d} vs {vs_day}"
        else:
            d = f"{delta:+d}"
        plural = "s" if count != 1 else ""
        lines.append(f"{i}. ${sym} — {count} post{plural} ({d})")
    if watch_hits:
        lines.append("⭐ watchlist: " + ", ".join(f"${s}" for s in watch_hits))
    return "\n".join(lines)


def advance(
    state: dict,
    day_iso: str,
    counts: dict[str, int],
    watch: set[str],
    now: float | None = None,
) -> tuple[dict, str | None]:
    """Pure state transition: (new_state, text_to_send_or_None).

    Same-day re-run (daemon restart) is a no-op — that is the debounce.
    First run ever stores the digest for handle() but sends nothing, so a
    fresh install never floods. An empty day advances state silently.
    """
    if state.get("day") == day_iso:
        return state, None
    prev_counts = state.get("counts")
    first_run = not isinstance(prev_counts, dict)
    top = rank_top(counts, prev_counts if not first_run else {})
    # After a gap (outage skipped days), deltas compare against the last
    # STORED day — label them with it rather than implying day-over-day.
    vs_day: str | None = None
    prev_day = state.get("day")
    if not first_run and isinstance(prev_day, str) and prev_day:
        try:
            gap = date.fromisoformat(prev_day) != (
                date.fromisoformat(day_iso) - timedelta(days=1)
            )
        except ValueError:
            gap = True  # unparseable prior day: label rather than lie
        if gap:
            vs_day = prev_day
    text = format_digest(day_iso, top, overlap(counts, watch), vs_day=vs_day)
    new_state = {
        "day": day_iso,
        "counts": counts,
        "digest": text or "",
        "ts": time.time() if now is None else now,
    }
    return new_state, (None if first_run else text)


# --------------------------------------------------------------------------- #
# network + cache (thin, blocking — always called via ctx.tasks.run_sync)
# --------------------------------------------------------------------------- #

#: Statuses Arctic Shift returns for "not right now" rather than "never".
#: 422 is in here on EVIDENCE, not on principle: 2026-08-04 the nightly round
#: died on a 422 that, replayed minutes later from the same host with the same
#: parameters, returned 222 posts. The archive is volunteer-run and answers
#: under load with whatever is handy, so its 422 means try again, not fix your
#: query. 4xx codes NOT listed here still raise on the first attempt — a
#: genuinely malformed request must fail loudly instead of being retried into
#: a timeout.
TRANSIENT_STATUSES = frozenset({408, 422, 425, 429, 500, 502, 503, 504})

HTTP_ATTEMPTS = 3
HTTP_RETRY_SLEEP_S = 2.0  # multiplied by the attempt number (2s, then 4s)


def _http_get(
    url: str,
    attempts: int = HTTP_ATTEMPTS,
    sleep=None,
) -> bytes:
    """GET with a bounded retry on transient failures.

    WHY this exists: the nightly job runs every 24 hours and abandons the
    whole round on any fetch error, so one momentary blip used to cost a
    full day's digest with no second try until the next night. congress.py
    already re-plans failed fetches across nights (FETCH_RETRY_MAX); this is
    the same intent at a shorter timescale, in-round.

    A non-transient status raises immediately, on the first attempt.
    `sleep` is injected so tests exercise the retry path without waiting.
    It defaults to None rather than to time.sleep directly: a default
    argument would bind the real function at import and silently ignore a
    test's patch of the module attribute.
    """
    if sleep is None:
        sleep = time.sleep
    last: Exception | None = None
    for attempt in range(1, attempts + 1):
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
                if resp.status != 200:
                    raise OSError(f"HTTP {resp.status} for {url}")
                return resp.read()
        except urllib.error.HTTPError as e:
            # HTTPError is a URLError subclass, so it must be caught first.
            if e.code not in TRANSIENT_STATUSES:
                raise
            last = e
        except urllib.error.URLError as e:
            # DNS failure, connection reset, timeout — all worth one more try.
            last = e
        if attempt < attempts:
            _log.info(
                "wsb: %s on attempt %d/%d, retrying", last, attempt, attempts
            )
            sleep(HTTP_RETRY_SLEEP_S * attempt)

    assert last is not None  # only reachable after a failed attempt
    raise last


def load_universe(
    path: Path = UNIVERSE_PATH, max_age_s: float = UNIVERSE_MAX_AGE_S
) -> set[str]:
    """The validated symbol universe, refreshed when the cache file is older
    than 7 days by mtime. A failed refresh degrades to the stale cache;
    empty only when there has never been a successful pull."""
    try:
        fresh = (time.time() - path.stat().st_mtime) < max_age_s
    except OSError:
        fresh = False
    if not fresh:
        syms: set[str] = set()
        try:
            for url in UNIVERSE_URLS:
                syms |= parse_universe(_http_get(url).decode("utf-8", "replace"))
        except OSError as e:
            _log.warning("symbol universe refresh failed: %s", e)
            syms = set()
        if syms:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text("\n".join(sorted(syms)) + "\n")
            tmp.replace(path)
    try:
        return {ln.strip() for ln in path.read_text().splitlines() if ln.strip()}
    except OSError:
        return set()


def fetch_day_posts(day_iso: str, cache_dir: Path = POSTS_DIR) -> list[dict]:
    """All r/wallstreetbets posts created on day_iso (UTC), slimmed to the
    fields the digest needs, cached at DATA/wsb/<day>.json so a re-run does
    zero network. Pages ascending on created_utc; any non-200/URL error
    raises ArcticError (caller skips the round without touching state).

    A day that still hits MAX_POSTS is INCOMPLETE (earliest UTC hours only)
    — it is returned for a best-effort digest but NOT cached, so a later
    retry can still complete instead of freezing the truncation forever."""
    cache = cache_dir / f"{day_iso}.json"
    try:
        cached = json.loads(cache.read_text())
        if isinstance(cached, list):
            return cached
    except (OSError, ValueError):
        pass

    day0 = datetime.fromisoformat(day_iso).replace(tzinfo=timezone.utc)
    after = day0.strftime("%Y-%m-%dT%H:%M:%SZ")
    before = (day0 + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    posts: list[dict] = []
    seen: set[str] = set()
    while len(posts) < MAX_POSTS:
        qs = urllib.parse.urlencode(
            {
                "subreddit": "wallstreetbets",
                "after": after,
                "before": before,
                "limit": PAGE_LIMIT,
                "sort": "asc",
            }
        )
        try:
            payload = json.loads(_http_get(f"{ARCTIC_URL}?{qs}"))
        except (OSError, ValueError) as e:
            raise ArcticError(str(e)) from e
        page = payload.get("data")
        if not isinstance(page, list) or not page:
            break
        fresh = [p for p in page if isinstance(p, dict) and p.get("id") not in seen]
        if not fresh:
            break  # cursor stuck — bail rather than loop
        for p in fresh:
            seen.add(p.get("id"))
            posts.append(
                {
                    "id": p.get("id"),
                    "created_utc": p.get("created_utc"),
                    "title": str(p.get("title") or ""),
                    "selftext": str(p.get("selftext") or "")[:SELFTEXT_CAP],
                    "score": p.get("score"),
                    "num_comments": p.get("num_comments"),
                }
            )
        if len(page) < PAGE_LIMIT:
            break
        last_ts = fresh[-1].get("created_utc")
        if not isinstance(last_ts, (int, float)):
            break
        # inclusive-boundary safe: re-fetching the last second is deduped
        after = datetime.fromtimestamp(int(last_ts), tz=timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        time.sleep(PAGE_SLEEP_S)
    if len(posts) >= MAX_POSTS:
        _log.warning(
            "wsb %s: hit the %d-post budget — truncated pull served but NOT "
            "cached, so a retry can complete", day_iso, MAX_POSTS,
        )
    else:
        write_json_atomic(cache, posts)
    return posts


def prune_day_caches(
    cache_dir: Path = POSTS_DIR,
    today: date | None = None,
    retain_days: int = CACHE_RETAIN_DAYS,
) -> int:
    """Delete DATA/wsb/<day>.json files older than `retain_days`. Nothing
    reads a cache beyond yesterday once its digest is computed, so without
    this the directory grows forever (~70-400MB/year). Only well-formed
    YYYY-MM-DD names are touched; returns the number deleted."""
    today = today or datetime.now(timezone.utc).date()
    cutoff = (today - timedelta(days=retain_days)).isoformat()
    n = 0
    try:
        entries = list(cache_dir.glob("*.json"))
    except OSError:
        return 0
    for p in entries:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", p.stem) or p.stem >= cutoff:
            continue
        try:
            p.unlink()
            n += 1
        except OSError:
            continue
    return n


def _read_state() -> dict:
    try:
        state = json.loads(STATE.read_text())
        return state if isinstance(state, dict) else {}
    except (OSError, ValueError):
        return {}


def _load_watchlist_items() -> list:
    try:
        items = json.loads((DATA / "watchlist.json").read_text())
        return items if isinstance(items, list) else []
    except (OSError, ValueError):
        return []


class WsbBuzzPlugin(Plugin):
    name = "wsbbuzz"
    intents = ("wsb",)
    description = (
        "r/wallstreetbets buzz: which tickers the crowd mentioned most "
        "yesterday, from the nightly digest (\"wsb buzz\")."
    )

    async def handle(self, msg: Message, params: dict, ctx: Context) -> Reply:
        state = await ctx.tasks.run_sync(_read_state)
        digest = str(state.get("digest") or "").strip()
        if digest:
            return Reply(text=digest)
        if state.get("day"):
            return Reply(
                text=f"WSB was quiet on {state['day']} — no ranked tickers."
            )
        return Reply(text="No WSB digest yet — the first nightly pull hasn't run.")

    @staticmethod
    def _tick(extras: dict) -> str | None:
        """One nightly round. Blocking: call via ctx.tasks.run_sync."""
        day_iso = (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()
        state = _read_state()
        if state.get("day") == day_iso:
            return None  # already digested; restart debounce, zero network
        pruned = prune_day_caches()
        if pruned:
            _log.info("wsb: pruned %d day cache(s) past %dd", pruned, CACHE_RETAIN_DAYS)
        universe = load_universe()
        if not universe:
            _log.warning("no symbol universe available, skipping round")
            return None
        try:
            posts = fetch_day_posts(day_iso)
        except ArcticError as e:
            _log.warning("arctic shift unavailable, skipping round: %s", e)
            return None
        counts = count_mentions(posts, universe)
        wcfg = extras.get("wsb", {}) or {}
        watch = watch_set(wcfg, _load_watchlist_items(), universe)
        new_state, text = advance(state, day_iso, counts, watch)
        write_json_atomic(STATE, new_state)  # state before notify: drop > repeat
        return text

    async def startup(self, ctx: Context) -> None:
        wcfg = ctx.extras.get("wsb", {}) or {}
        if not wcfg.get("enabled", True):
            _log.info("wsb buzz disabled in config")
            return
        chat_id = ctx.config.imessage.chat_identifier
        if not chat_id or ctx.scheduler is None:
            return

        async def _nightly() -> None:
            try:
                text = await ctx.tasks.run_sync(self._tick, ctx.extras)
            except Exception:  # noqa: BLE001 — never crash the loop
                _log.exception("wsb buzz tick failed")
                return
            if text:
                await ctx.notify(chat_id, Reply(text=text))

        ctx.scheduler.register("wsbbuzz", _nightly, every_hours=24.0)
