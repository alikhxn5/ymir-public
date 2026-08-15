"""Movie plugin — find where to watch a film.

Intent: "movie". Params: {"title": str, "region": str?}.

Movies go ONLY through the local Free Movie Finder API (`/api/search`), which
is already NSFW-filtered and relevance-fixed. We never scrape elsewhere and
never touch piracy/torrent/ripper sources.

Ported from jarvis/handlers/movie.py. The reply is a compact card:
  🎬 Title (year)
  ▶ Free: <archive.org link>          # public-domain copies first
  📺 Stream: <provider names>          # free / ad-supported / flatrate
  💵 Rent/Buy: <provider names>
  🔎 <justwatch / tmdb link>
"""

from __future__ import annotations

import json
import os
import urllib.parse
import urllib.request

from .. import log
from ..config import DATA
from ..events import Message, Reply
from .base import Context, Plugin

_log = log.get("plugins.movie")

# The local Free Movie Finder API. Overridable via env for tests/relocation,
# but it must stay a local /api/search endpoint — never an external scraper.
DEFAULT_API_URL = "http://127.0.0.1:3000/api/search"

# Hosts a MOVIE_API_URL override may point at. The service is local by
# design; user-typed movie titles are appended to this URL, so an arbitrary
# env-supplied base would ship every query to an attacker-chosen host.
_ALLOWED_API_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def validated_api_url(raw: str | None) -> str:
    """Validate a MOVIE_API_URL override: http(s) scheme + loopback host only.

    Anything else fails closed to the known-safe local default (logged, minus
    any query string). Shared with watchlist.py so both readers of the env
    var enforce the identical policy.
    """
    raw = (raw or "").strip()
    if not raw:
        return DEFAULT_API_URL
    try:
        parts = urllib.parse.urlsplit(raw)
    except ValueError:
        parts = None
    if (
        parts is not None
        and parts.scheme in ("http", "https")
        and parts.hostname in _ALLOWED_API_HOSTS
    ):
        return raw
    _log.warning(
        "MOVIE_API_URL override rejected (scheme/host not local). Using the"
        " default local endpoint. offending base: %r",
        raw.split("?", 1)[0][:120],
    )
    return DEFAULT_API_URL


API_URL = validated_api_url(os.environ.get("MOVIE_API_URL"))
TIMEOUT = 15
MAX_PROVIDERS = 4


def _pref(key: str, default=None):
    """Read one key from the shared prefs store (data/prefs.json); never raises."""
    try:
        raw = json.loads((DATA / "prefs.json").read_text())
        if isinstance(raw, dict) and key in raw:
            return raw[key]
    except (OSError, ValueError):
        pass
    return default


def _default_region(ctx: Context) -> str:
    """Region precedence: MOVIE_REGION env -> user pref -> config.region -> US."""
    env = os.environ.get("MOVIE_REGION")
    if env:
        return env
    pref = _pref("region")
    if pref:
        return str(pref)
    return getattr(ctx.config, "region", "") or "US"


def _search(title: str, region: str) -> dict | None:
    """Blocking GET of the local API. Returns parsed JSON, or None on failure."""
    url = API_URL + "?" + urllib.parse.urlencode({"q": title, "region": region})
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:  # noqa: BLE001
        # Network down, API not running, bad JSON, timeout — all handled the
        # same way: the caller renders a friendly "couldn't reach" message.
        return None


def _dedupe(names: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for n in names:
        if n and n not in seen:
            seen.add(n)
            out.append(n)
    return out


def _provider_names(watch: dict, *keys: str) -> list[str]:
    names: list[str] = []
    for key in keys:
        for p in watch.get(key) or []:
            name = p.get("name") if isinstance(p, dict) else None
            if name:
                names.append(name)
    return _dedupe(names)


def _format_card(query: str, data: dict | None) -> str:
    if data is None:
        return "🎬 Couldn't reach the movie service. Try again shortly."

    pd = data.get("publicDomain") or []
    watch = data.get("watch") or None

    if not pd and not watch:
        return f"🎬 Couldn't find “{query}”. Try the exact title?"

    # Prefer the cleaned TMDB title/year; else the top public-domain hit.
    if watch:
        title = watch.get("title") or query
        year = watch.get("year")
    else:
        top = pd[0]
        title = top.get("title") or query
        year = top.get("year")

    lines = ["🎬 " + str(title) + (f" ({year})" if year else "")]

    # Public-domain (free, legal) copies first.
    if pd:
        top = pd[0]
        link = top.get("streamUrl") or top.get("detailsUrl")
        if link:
            lines.append(f"▶ Free: {link}")

    if watch:
        stream = _provider_names(watch, "free", "ads", "flatrate")
        if stream:
            lines.append("📺 Stream: " + ", ".join(stream[:MAX_PROVIDERS]))
        paid = _provider_names(watch, "rent", "buy")
        if paid:
            lines.append("💵 Rent/Buy: " + ", ".join(paid[:MAX_PROVIDERS]))
        link = watch.get("justwatchLink")
        if link:
            lines.append(f"🔎 {link}")
    elif not pd:
        lines.append("No streaming/rent options. Check the exact title.")

    return "\n".join(lines)


class MoviePlugin(Plugin):
    name = "movie"
    intents = ("movie",)
    description = (
        "Find where to watch a movie: free/public-domain copies, streaming, "
        "rent/buy providers (local Free Movie Finder service)."
    )
    timeout = 60.0

    async def handle(self, msg: Message, params: dict, ctx: Context) -> Reply:
        params = params or {}
        title = (params.get("title") or msg.text or "").strip()
        region = (params.get("region") or _default_region(ctx) or "US").strip() or "US"

        if not title:
            return Reply(text="🎬 What movie should I look up?")

        _log.info("movie %s", log.kv(title=title[:60], region=region))
        data = await ctx.tasks.run_sync(_search, title, region)
        return Reply(text=_format_card(title, data))
