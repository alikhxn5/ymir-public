"""Watchlist plugin — watch movies/artists and get pinged when something lands.

Intents: "watchlist" (media lane) and "watchticker" (finances lane). Two
router lanes, ONE handler: a stock-watch message reads as `finances` to the
two-step router, so the ticker lane must surface there or the router lands on
markets/value instead — but both intents parse the same command text, so the
split costs no logic. The router usually leaves params empty, and the
natural-language command is parsed out of msg.text:
  - "watch <movie>"                        -> add a movie watch
  - "notify me when <movie> is free"       -> add a movie watch
  - "watch artist <name>"                  -> add an artist watch
  - "watch artist <name> <url>"            -> artist watch with a SC/YT URL
  - "watch ticker NVDA" / "watch stock X"  -> add a stock-ticker watch
  - "show watchlist" / "list watchlist"    -> list current items
  - "remove <x>" / "unwatch <x>"           -> remove a matching item

Items persist to data/watchlist.json. startup() registers the "radar" job
(ported from jarvis/radar.py) which re-checks every item every N hours and
proactively notifies the configured iMessage chat on a *genuine gain*:
  - movie:  a NEW free/ad-supported provider or public-domain copy appears
            (via the local Free Movie Finder API).
  - artist: a new upload at the artist's SoundCloud/YouTube URL
            (via `yt-dlp --flat-playlist`).

Anti-spam rules (critical):
  - First sighting (last_state is None) records a baseline and never notifies.
  - Only notify when the signature changed AND the change is a gain.
  - If the API/yt-dlp is unreachable, skip that item this round (no state
    change, no notify) so a transient outage never fires false alerts.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Optional

from .. import log
from ..config import DATA
from ..events import Message, Reply
from .base import Context, Plugin
from .movie import validated_api_url

_log = log.get("plugins.watchlist")

WATCHLIST_PATH = DATA / "watchlist.json"

# Same validation as movie.py: an env override must be a local http(s)
# endpoint, else fail closed to the default — user movie titles are appended
# to this URL on every radar pass.
MOVIE_API_URL = validated_api_url(os.environ.get("MOVIE_API_URL"))
API_TIMEOUT = 15
YTDLP_TIMEOUT = 45
ARTIST_PEEK = 5  # how many recent uploads to inspect
DEFAULT_RADAR_HOURS = 6.0
DEFAULT_TICKER_MOVE_PCT = 5.0  # ± move that fires the ticker radar

# A loose URL grabber, for pulling an artist's SoundCloud/YouTube link out of
# free-form text.
_URL_RE = re.compile(r"https?://[^\s<>\"')]+", re.IGNORECASE)


# --------------------------------------------------------------------------- #
# storage (shared on-disk format with the radar job)
# --------------------------------------------------------------------------- #

def _load() -> list[dict[str, Any]]:
    """Read the watchlist. Returns [] on any error (missing/corrupt)."""
    try:
        raw = json.loads(WATCHLIST_PATH.read_text())
    except (OSError, ValueError):
        return []
    if not isinstance(raw, list):
        return []
    return [it for it in raw if isinstance(it, dict)]


def _save(items: list[dict[str, Any]]) -> None:
    """Atomically write the watchlist (temp file + os.replace), owner-only
    (0600) at creation time — mkstemp already starts at 0600 and os.replace
    preserves it; the fchmod makes that explicit."""
    WATCHLIST_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(
        dir=str(WATCHLIST_PATH.parent), prefix=".watchlist.", suffix=".tmp"
    )
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(items, f, indent=2, sort_keys=True)
        os.replace(tmp, str(WATCHLIST_PATH))
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


def _find(items: list[dict[str, Any]], query: str) -> Optional[dict[str, Any]]:
    """Find an existing item whose query matches *query* (case-insensitive)."""
    q = query.strip().lower()
    for it in items:
        if str(it.get("query") or "").strip().lower() == q:
            return it
    return None


# --------------------------------------------------------------------------- #
# command parsing
# --------------------------------------------------------------------------- #

_LIST_RE = re.compile(
    r"^\s*(show|list|view|what'?s on)\b.*\bwatch ?list\b", re.IGNORECASE
)
_LIST_BARE_RE = re.compile(r"^\s*watch ?list\s*$", re.IGNORECASE)
_REMOVE_RE = re.compile(
    r"^\s*(?:remove|unwatch|delete|drop|stop watching)\s+(.+)$", re.IGNORECASE
)
_ARTIST_RE = re.compile(r"^\s*watch\s+artist\s+(.+)$", re.IGNORECASE)
_NOTIFY_RE = re.compile(
    r"^\s*notify\s+me\s+when\s+(.+?)(?:\s+(?:is|becomes|goes|gets)\s+"
    r"(?:free|available|streaming|public[\s-]?domain).*)?\s*$",
    re.IGNORECASE,
)
_TICKER_CMD_RE = re.compile(
    r"^\s*watch\s+(?:ticker|stock)\s+\$?([A-Za-z][A-Za-z.\-]{0,6})\s*$", re.IGNORECASE
)
_WATCH_RE = re.compile(r"^\s*watch\s+(.+)$", re.IGNORECASE)


def _strip_watch_tail(text: str) -> str:
    """Trim trailing 'is free / available / streaming' qualifiers off a title."""
    text = re.sub(
        r"\s+(?:is|becomes|goes|gets)\s+"
        r"(?:free|available|streaming|public[\s-]?domain).*$",
        "",
        text,
        flags=re.IGNORECASE,
    )
    return text.strip().strip('"').strip("'").strip()


def parse_command(text: str) -> dict[str, Any]:
    """Classify a watchlist message into an action.

    Returns a dict: {"action": "list"|"remove"|"add"|"unknown", ...}.
      add:    {"action":"add","type":"movie"|"artist","query":str,"url":str|None}
      remove: {"action":"remove","query":str}
      list:   {"action":"list"}
    """
    t = (text or "").strip()
    if not t:
        return {"action": "unknown"}

    if _LIST_RE.search(t) or _LIST_BARE_RE.match(t):
        return {"action": "list"}

    m = _REMOVE_RE.match(t)
    if m:
        return {"action": "remove", "query": m.group(1).strip().strip('"').strip("'")}

    m = _ARTIST_RE.match(t)
    if m:
        rest = m.group(1).strip()
        url = None
        url_m = _URL_RE.search(rest)
        if url_m:
            url = url_m.group(0)
            rest = (rest[: url_m.start()] + rest[url_m.end():]).strip()
        rest = rest.strip().strip('"').strip("'").strip()
        return {"action": "add", "type": "artist", "query": rest, "url": url}

    m = _TICKER_CMD_RE.match(t)
    if m:
        return {"action": "add", "type": "ticker", "query": m.group(1).upper(), "url": None}

    m = _NOTIFY_RE.match(t)
    if m:
        title = _strip_watch_tail(m.group(1))
        return {"action": "add", "type": "movie", "query": title, "url": None}

    m = _WATCH_RE.match(t)
    if m:
        title = _strip_watch_tail(m.group(1))
        return {"action": "add", "type": "movie", "query": title, "url": None}

    return {"action": "unknown"}


def _fmt_item(it: dict[str, Any]) -> str:
    icons = {"artist": "🎵", "ticker": "📈"}
    icon = icons.get(str(it.get("type")), "🎬")
    line = f"{icon} {it.get('query')}"
    if it.get("type") == "artist" and it.get("url"):
        line += f"  ({it['url']})"
    return line


# --------------------------------------------------------------------------- #
# CRUD (blocking; run via ctx.tasks.run_sync)
# --------------------------------------------------------------------------- #

def _do_list() -> Reply:
    items = _load()
    if not items:
        return Reply(text="Your watchlist is empty. Try: watch <movie>.")
    lines = ["📋 Watchlist:"]
    lines.extend("  " + _fmt_item(it) for it in items)
    return Reply(text="\n".join(lines))


def _do_remove(query: str) -> Reply:
    items = _load()
    it = _find(items, query)
    if it is None:
        return Reply(text=f"Nothing matching “{query}” is on your watchlist.")
    items = [x for x in items if x is not it]
    _save(items)
    return Reply(text=f"Removed {_fmt_item(it)} from your watchlist.")


def _do_add(
    type_: str,
    query: str,
    url: Optional[str],
    move_pct: float = DEFAULT_TICKER_MOVE_PCT,
) -> Reply:
    if not query:
        if type_ == "artist":
            return Reply(text="Which artist should I watch? e.g. watch artist Aphex Twin")
        if type_ == "ticker":
            return Reply(text="Which ticker should I watch? e.g. watch ticker NVDA")
        return Reply(text="Which movie should I watch? e.g. watch Dune")

    if type_ == "ticker":
        query = query.upper()
        universe = _ticker_universe()
        if universe is not None and not symbol_in_universe(query, universe):
            return Reply(text=(
                f"“{query}” isn't in the listed-symbol directory (typo? OTC"
                " names aren't covered). Double-check the symbol and try again."
            ))

    items = _load()
    existing = _find(items, query)
    if existing is not None:
        # Already present — update the URL if a new one was provided.
        if type_ == "artist" and url and existing.get("url") != url:
            existing["url"] = url
            _save(items)
            return Reply(text=f"Updated the link for {_fmt_item(existing)}.")
        return Reply(text=f"Already on your watchlist: {_fmt_item(existing)}.")

    item: dict[str, Any] = {
        # Persist the VALIDATED type — the radar and every sibling plugin
        # (congress/insiders/valuewatch/morningbrief) dispatch on it, so
        # collapsing "ticker" to "movie" here would kill the whole lane.
        "type": type_ if type_ in ("artist", "ticker") else "movie",
        "query": query,
        "added": time.time(),
        "last_state": None,
    }
    if type_ == "artist":
        item["url"] = url
    items.append(item)
    _save(items)

    if item["type"] == "artist":
        extra = "" if url else (
            "\n(No URL given — send `watch artist <name> <soundcloud/youtube url>` "
            "so I can check for new uploads.)"
        )
        return Reply(text=f"👀 Watching artist {query}.{extra}")
    if item["type"] == "ticker":
        return Reply(text=(
            f"👀 Watching ticker {query} — I'll ping you on a"
            f" ±{move_pct:.0f}% move or a new congress/insider"
            " filing. Not advice."
        ))
    return Reply(text=(
        f"👀 Watching {query}. I'll ping you when it's free, ad-supported, "
        "or a public-domain copy shows up."
    ))


# --------------------------------------------------------------------------- #
# radar — movie probing (ported from jarvis/radar.py)
# --------------------------------------------------------------------------- #

def _pref(key: str, default=None):
    """Read one key from the shared prefs store (data/prefs.json); never raises."""
    try:
        raw = json.loads((DATA / "prefs.json").read_text())
        if isinstance(raw, dict) and key in raw:
            return raw[key]
    except (OSError, ValueError):
        pass
    return default


def _movie_search(title: str, region: str) -> Optional[dict[str, Any]]:
    """GET the local movie API. Returns parsed JSON, or None on any failure."""
    url = MOVIE_API_URL + "?" + urllib.parse.urlencode({"q": title, "region": region})
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=API_TIMEOUT) as r:
            data = json.loads(r.read().decode("utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:  # noqa: BLE001
        return None  # network down, API not running, bad JSON — caller skips.


def _movie_signature(data: dict[str, Any]) -> dict[str, Any]:
    """A comparable signature of the free-ish availability for a movie.

    Captures sorted free/ads provider names and whether a public-domain copy
    exists. Rent/buy are intentionally excluded — radar is about *free* access.
    """
    watch = data.get("watch") or {}
    providers: list[str] = []
    for key in ("free", "ads"):
        for p in watch.get(key) or []:
            name = p.get("name") if isinstance(p, dict) else None
            if name:
                providers.append(str(name))
    return {
        "providers": sorted(set(providers)),
        "public_domain": bool(data.get("publicDomain")),
    }


def _movie_gained(old: Optional[dict[str, Any]], new: dict[str, Any]) -> list[str]:
    """Return human descriptions of what NEWLY became available (gains only)."""
    if not isinstance(old, dict):
        return []
    gains: list[str] = []
    old_provs = set(old.get("providers") or [])
    new_provs = set(new.get("providers") or [])
    added = sorted(new_provs - old_provs)
    if added:
        gains.append("free/ad-supported on " + ", ".join(added))
    if new.get("public_domain") and not old.get("public_domain"):
        gains.append("available as a public-domain copy")
    return gains


def _check_movie(item: dict[str, Any], region: str) -> Optional[str]:
    """Re-check a movie item; mutate item['last_state'] when it changes.

    Returns a notify message on a genuine NEW gain, else None. Returns None
    (and leaves state untouched) when the API is unreachable.
    """
    title = str(item.get("query") or "").strip()
    if not title:
        return None
    data = _movie_search(title, region)
    if data is None:
        return None  # API down this round — skip, no false alert.

    new_sig = _movie_signature(data)
    old_sig = item.get("last_state")

    if not isinstance(old_sig, dict):
        item["last_state"] = new_sig  # first sighting: baseline, never alert.
        return None

    if new_sig == old_sig:
        return None  # unchanged — no spam.

    gains = _movie_gained(old_sig, new_sig)
    item["last_state"] = new_sig  # always record the latest signature
    if not gains:
        return None  # changed, but not a gain (e.g. a provider dropped).

    display = (data.get("watch") or {}).get("title") or title
    return f"🎬 {display} is now " + "; ".join(gains) + "."


# --------------------------------------------------------------------------- #
# radar — ticker probing (price via _pricecache, filings via sibling plugins'
# state files, symbols validated against the Nasdaq Trader directory)
# --------------------------------------------------------------------------- #

UNIVERSE_PATH = DATA / "symbol_universe.txt"
UNIVERSE_MAX_AGE_S = 7 * 86400
UNIVERSE_URLS = (
    ("https://www.nasdaqtrader.com/dynamic/symdir/nasdaqlisted.txt", "Symbol"),
    ("https://www.nasdaqtrader.com/dynamic/symdir/otherlisted.txt", "ACT Symbol"),
)


def _configured_move_pct(extras: Any) -> float:
    """The ±move alert threshold from config (top-level `ticker_move_pct`,
    see config.example.json). One reader shared by startup() and handle() so
    the radar and the add-confirmation text can never quote different
    numbers. Falls back to the default on anything unparseable — config must
    never break the radar or an add."""
    try:
        return float((extras or {}).get("ticker_move_pct") or DEFAULT_TICKER_MOVE_PCT)
    except (TypeError, ValueError):
        return DEFAULT_TICKER_MOVE_PCT


def parse_symbol_dir(text: str, symbol_col: str = "Symbol") -> set[str]:
    """Parse one Nasdaq Trader pipe-delimited symbol file. Skips Test Issue
    rows and the 'File Creation Time' trailer. OTC symbols are absent from
    these files by design — an OTC watch fails validation loudly rather than
    silently never alerting."""
    lines = [ln for ln in (text or "").splitlines() if ln.strip()]
    if not lines:
        return set()
    header = [h.strip() for h in lines[0].split("|")]
    try:
        si = header.index(symbol_col)
    except ValueError:
        return set()
    ti = header.index("Test Issue") if "Test Issue" in header else None
    out: set[str] = set()
    for line in lines[1:]:
        if line.startswith("File Creation Time"):
            continue
        cols = line.split("|")
        if len(cols) != len(header):
            continue
        if ti is not None and cols[ti].strip().upper() == "Y":
            continue
        sym = cols[si].strip().upper()
        if sym:
            out.add(sym)
    return out


def symbol_in_universe(sym: str, universe: set[str]) -> bool:
    """Dot/dash tolerant: the Nasdaq files write BRK.B where Yahoo writes
    BRK-B — both spellings of a listed class share must validate."""
    s = sym.strip().upper()
    return bool(s) and any(
        v in universe for v in (s, s.replace("-", "."), s.replace(".", "-"))
    )


def _ticker_universe() -> Optional[set[str]]:
    """The cached listed-symbol universe, refreshed weekly. None when no
    cache exists and the fetch fails (callers fail OPEN — the owner knows
    their tickers; validation is a typo guard, not a gate)."""
    try:
        if (
            UNIVERSE_PATH.exists()
            and time.time() - UNIVERSE_PATH.stat().st_mtime < UNIVERSE_MAX_AGE_S
        ):
            return set(UNIVERSE_PATH.read_text().split())
    except OSError:
        pass
    syms: set[str] = set()
    for url, col in UNIVERSE_URLS:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "ymir/1.0"})
            with urllib.request.urlopen(req, timeout=API_TIMEOUT) as r:
                syms |= parse_symbol_dir(r.read().decode("utf-8", "replace"), col)
        except Exception:  # noqa: BLE001 — partial universe beats none
            _log.warning("symbol universe fetch failed for %s", url)
    if syms:
        try:
            UNIVERSE_PATH.parent.mkdir(parents=True, exist_ok=True)
            UNIVERSE_PATH.write_text("\n".join(sorted(syms)))
        except OSError:
            pass
        return syms
    try:
        return set(UNIVERSE_PATH.read_text().split())  # stale beats nothing
    except OSError:
        return None


def count_in_state(state: Any, sym: str) -> int:
    """Tolerant filing-count reader over a sibling plugin's state file.

    Reads the shapes the producers ACTUALLY write:
      * congress.py: {'docs': {doc_id: {..., 'rows': [{'ticker': ...}]}},
        'alerted': [...]} — count is the parsed rows naming the symbol
        across all docs;
      * insiders.py: {TICKER: {'rows': [...], 'seen': [...]}} — count is the
        rows under the symbol's own key;
    plus two forward shapes so the siblings can evolve independently:
    {'ticker_counts': {SYM: n}} and {'filings': [{'ticker': SYM}]}.
    Any other drift counts 0 — an unreadable state must read as "no
    filings", never as an alert."""
    if not isinstance(state, dict):
        return 0
    s = sym.strip().upper()
    counts = state.get("ticker_counts")
    if isinstance(counts, dict):
        try:
            return int(counts.get(s) or 0)
        except (TypeError, ValueError):
            return 0
    rows = state.get("filings")
    if isinstance(rows, list):
        return sum(
            1 for r in rows
            if isinstance(r, dict) and str(r.get("ticker") or "").upper() == s
        )
    docs = state.get("docs")
    if isinstance(docs, dict):  # congress_state.json
        n = 0
        for doc in docs.values():
            doc_rows = doc.get("rows") if isinstance(doc, dict) else None
            if not isinstance(doc_rows, list):
                continue
            n += sum(
                1 for r in doc_rows
                if isinstance(r, dict) and str(r.get("ticker") or "").upper() == s
            )
        return n
    entry = state.get(s)  # insiders_state.json keys ARE the tickers
    if isinstance(entry, dict) and isinstance(entry.get("rows"), list):
        return sum(1 for r in entry["rows"] if isinstance(r, dict))
    return 0


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def _live_close(sym: str) -> Optional[float]:
    """Latest cached close (refreshing if stale). None = skip this round."""
    try:
        from . import _pricecache

        bars = _pricecache.refresh(sym)
        return float(bars[-1][1]) if bars else None
    except Exception:  # noqa: BLE001 — network trouble must never false-alert
        return None


def _live_counts(sym: str) -> tuple[int, int]:
    return (
        count_in_state(_read_json(DATA / "congress_state.json"), sym),
        count_in_state(_read_json(DATA / "insiders_state.json"), sym),
    )


def _check_ticker(
    item: dict[str, Any],
    price_fn=_live_close,
    counts_fn=_live_counts,
    move_pct: float = DEFAULT_TICKER_MOVE_PCT,
) -> Optional[str]:
    """Re-check a ticker item; mutate item['last_state'] when it changes.

    Same contract as the movie radar: first sighting baselines silently,
    unreachable price skips the round untouched. Alerts on a move beyond
    move_pct from the baseline (which then re-anchors — drift never creeps
    it) or on new congress/insider filings. Counts only ratchet up, so a
    sibling plugin resetting its state file cannot re-alert old filings.
    """
    sym = str(item.get("query") or "").strip().upper()
    if not sym:
        return None
    close = price_fn(sym)
    if close is None:
        return None  # price source down this round — skip, no false alert.
    congress_n, insider_n = counts_fn(sym)

    old = item.get("last_state")
    if not isinstance(old, dict) or "baseline_close" not in old:
        item["last_state"] = {
            "baseline_close": float(close),
            "congress_n": congress_n,
            "insider_n": insider_n,
        }
        return None

    msgs: list[str] = []
    new_state = dict(old)
    base = float(old.get("baseline_close") or 0.0)
    if base > 0:
        move = (float(close) / base - 1.0) * 100.0
        if abs(move) >= move_pct:
            msgs.append(f"moved {move:+.1f}% (now {close:.2f})")
            new_state["baseline_close"] = float(close)

    old_c = int(old.get("congress_n") or 0)
    old_i = int(old.get("insider_n") or 0)
    dc, di = congress_n - old_c, insider_n - old_i
    parts: list[str] = []
    if dc > 0:
        parts.append(f"{dc} new congress filing" + ("s" if dc > 1 else ""))
    if di > 0:
        parts.append(f"{di} new insider filing" + ("s" if di > 1 else ""))
    if parts:
        msgs.append(", ".join(parts))
    new_state["congress_n"] = max(congress_n, old_c)
    new_state["insider_n"] = max(insider_n, old_i)

    if new_state != old:
        item["last_state"] = new_state
    if not msgs:
        return None
    return f"📈 {sym}: " + "; ".join(msgs)


# --------------------------------------------------------------------------- #
# radar — artist probing
# --------------------------------------------------------------------------- #

def _ytdlp_latest_ids(url: str, limit: int = ARTIST_PEEK) -> Optional[list[str]]:
    """Return up to *limit* recent upload ids at *url*, newest first.

    Uses `yt-dlp --flat-playlist`. Returns None on any failure (tool missing,
    network error, non-zero exit) so the caller can skip this round.
    """
    env = dict(os.environ)
    path = env.get("PATH", "")
    for extra in ("/opt/homebrew/bin", str(Path.home() / ".local" / "bin"),
                  "/usr/local/bin"):
        if extra not in path.split(os.pathsep):
            path = extra + os.pathsep + path
    env["PATH"] = path

    cmd = [
        "yt-dlp",
        "--flat-playlist",
        "--playlist-end", str(limit),
        "--no-warnings",
        "--print", "%(id)s",
        url,
    ]
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, env=env, timeout=YTDLP_TIMEOUT
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return None
    if proc.returncode != 0:
        return None
    ids = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
    return ids or None


def _check_artist(item: dict[str, Any]) -> Optional[str]:
    """Re-check an artist item; mutate item['last_state'] when it changes.

    Returns a notify message on a NEW upload, else None. Artists without a URL,
    or when yt-dlp can't reach the source, are skipped (no state change).
    """
    url = item.get("url")
    if not isinstance(url, str) or not url.strip():
        return None  # no source to check — skip gracefully.

    ids = _ytdlp_latest_ids(url.strip())
    if ids is None:
        return None  # unreachable / yt-dlp missing — skip, no false alert.

    new_state = {"latest_ids": ids, "top": ids[0]}
    old_state = item.get("last_state")

    if not isinstance(old_state, dict) or not old_state.get("latest_ids"):
        item["last_state"] = new_state  # baseline, never alert.
        return None

    old_ids = set(old_state.get("latest_ids") or [])
    fresh = [i for i in ids if i not in old_ids]
    item["last_state"] = new_state
    if not fresh:
        return None  # nothing new.

    name = str(item.get("query") or "the artist")
    n = len(fresh)
    plural = "upload" if n == 1 else "uploads"
    return f"🎵 {name} just posted {n} new {plural}."


def _radar_pass(region: str, ticker_move_pct: float = DEFAULT_TICKER_MOVE_PCT) -> list[str]:
    """Blocking: one radar pass over the whole watchlist. Never raises.

    Re-checks each item, persists any last_state updates, and returns the
    notify messages for genuine new hits.
    """
    items = _load()
    if not items:
        return []

    messages: list[str] = []
    dirty = False
    for item in items:
        try:
            before = item.get("last_state")
            if item.get("type") == "artist":
                msg = _check_artist(item)
            elif item.get("type") == "ticker":
                msg = _check_ticker(item, move_pct=ticker_move_pct)
            else:
                msg = _check_movie(item, region)
        except Exception:  # noqa: BLE001 — one bad item must not stop the pass
            _log.exception("radar check failed for %r", item.get("query"))
            continue

        if item.get("last_state") != before:
            dirty = True
        if msg:
            messages.append(msg)

    if dirty:
        try:
            _save(items)
        except OSError:
            _log.exception("radar could not persist watchlist")
    return messages


# --------------------------------------------------------------------------- #
# plugin
# --------------------------------------------------------------------------- #

class WatchlistPlugin(Plugin):
    name = "watchlist"
    intents = ("watchlist", "watchticker")
    description = (
        "Manage watch alerts: 'watch <movie>' / 'watch artist <name> <url>' / "
        "'watch ticker NVDA' / 'show watchlist' / 'remove <x>' — radar pings "
        "when a movie goes free, an artist posts, or a watched stock moves or "
        "gets a new congress/insider filing."
    )
    timeout = 60.0

    def catalog_entries(self) -> list[dict]:
        # Per-lane descriptions: `watchlist` renders under the media family,
        # `watchticker` under finances — a stock-watch message picks the
        # finances family first, and without a leaf there the router lands on
        # markets/value and the watch is never registered.
        return [
            {"intent": "watchlist", "description": (
                "Manage watch alerts: 'watch <movie>' / 'watch artist <name>"
                " <url>' / 'show watchlist' / 'remove <x>' — radar pings when"
                " a movie goes free or an artist posts."
            )},
            {"intent": "watchticker", "description": (
                "Watch a stock ticker: 'watch ticker NVDA' / 'watch stock"
                " BRK.B' / 'add NVDA to my watchlist' — radar pings on a big"
                " move or a new congress/insider filing; 'show watchlist' /"
                " 'remove NVDA' manage it. Not advice."
            )},
        ]

    async def startup(self, ctx: Context) -> None:
        """Register the periodic radar recheck job."""
        try:
            hours = float(ctx.extras.get("radar_every_hours") or DEFAULT_RADAR_HOURS)
        except (TypeError, ValueError):
            hours = DEFAULT_RADAR_HOURS
        if hours <= 0:
            hours = DEFAULT_RADAR_HOURS

        move_pct = _configured_move_pct(ctx.extras)

        async def run() -> None:
            region = str(_pref("region") or ctx.config.region or "US")
            msgs = await ctx.tasks.run_sync(_radar_pass, region, move_pct)
            if not msgs:
                return
            chat_id = ctx.config.imessage.chat_identifier
            if not chat_id:
                _log.warning("radar has hits but no imessage.chat_identifier to notify")
                return
            for m in msgs:
                await ctx.notify(chat_id, Reply(text=m))

        ctx.scheduler.register(name="radar", run=run, every_hours=hours)

    async def handle(self, msg: Message, params: dict, ctx: Context) -> Reply:
        params = params or {}
        cmd = parse_command(msg.text or "")
        # If the router extracted structured params, let them win over parsing.
        action = params.get("action") or cmd.get("action")
        query = params.get("query") or params.get("title") or cmd.get("query") or ""
        type_ = params.get("type") or cmd.get("type") or "movie"
        url = params.get("url") or cmd.get("url")

        if action == "list":
            return await ctx.tasks.run_sync(_do_list)
        if action == "remove" and query:
            return await ctx.tasks.run_sync(_do_remove, query)
        if action == "add":
            return await ctx.tasks.run_sync(
                _do_add, type_, query, url, _configured_move_pct(ctx.extras)
            )

        return Reply(text=(
            "Tell me what to watch, e.g.:\n"
            "  • watch Night of the Living Dead\n"
            "  • notify me when Dune is free\n"
            "  • watch artist Aphex Twin https://soundcloud.com/...\n"
            "  • show watchlist  /  remove Dune"
        ))
