"""worldbrief — live, web-grounded world & economy briefing, plus a proactive
breaking-news watch.

Three surfaces, all sharing one live-grounding path:

  1. ON-DEMAND ("world news", "world brief", "what's going on in the world",
     "catch me up") — intent "worldbrief". On the Max-plan (claude-code)
     backend this runs a real `claude -p` tool loop with WebSearch/WebFetch:
     it searches for the most important CURRENT world news right now AND
     fetches the user's watch sites (default https://worldmonitor.com), then
     synthesises a tight, dated, sourced plain-text briefing. If the cc
     backend isn't available it falls back to the old model-knowledge brief,
     clearly marked "(not live)".

  2. DAILY BRIEF — a scheduled job (at ctx.extras["worldbrief"]["hour"],
     default 8) that pushes the same web-grounded brief to the self-chat.
     Gated on extras["worldbrief"]["enabled"].

  3. PROACTIVE BREAKING-NEWS WATCH — a second scheduled job "news_watch"
     (every extras["worldbrief"]["watch_every_hours"], default 4; gated on
     extras["worldbrief"]["watch"], default true). Each run the agent checks
     for MAJOR breaking developments and, only when something genuinely
     significant AND new surfaces (deduped against recently-reported topics
     in DATA/worldbrief_state.json), texts a "🌍 Developing: …" alert. A
     quiet day sends nothing.

Config lives in config.json extras under "worldbrief":

    "worldbrief": {
        "enabled": true,            // daily brief job on/off
        "hour": 8,                  // local hour 0-23 for the daily brief
        "watch": true,              // proactive breaking-news watch on/off
        "watch_every_hours": 4,     // how often to check for breaking news
        "sites": ["https://worldmonitor.com"],  // extra URLs to fetch each run
        "topics": []                // optional interest topics to prioritise
    }

Everything is best-effort. A failed search/fetch logs and the job skips — it
never crashes the scheduler loop. State writes are atomic (temp+replace),
mirroring proactive.py.

Recency: this brief has always asked for per-item attribution and dating in
prose, which is why it never produced the finished-event-as-live failure that
the city-section briefs did. It now asks for the date in a FIXED shape
(`_recency.date_rule`) so that `_recency.strip_stale` can check it, in LENIENT
mode: an item whose stated date is outside the window goes, an undated one
stays. Strict mode would be wrong here — this is the owner's only world-news
surface and a market trend is not a dated story, so it must degrade rather
than vanish.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
from datetime import datetime
from typing import Any, Dict, List

from .. import log, persona, quarantine
from ..config import DATA
from ..events import Message, Reply
from . import _digest_lib as _digest
from . import _recency
from .base import Context, Plugin

_log = log.get("worldbrief")

STATE_PATH = DATA / "worldbrief_state.json"

# Default watch site — folded in even if config omits "sites".
DEFAULT_SITE = "https://worldmonitor.com"

# How many recently-reported breaking topics to remember for dedupe, and how
# long (hours) a topic stays "recent" so we don't re-alert on the same story.
WATCH_MEMORY = 40
WATCH_TOPIC_TTL_H = 72.0

# Tools the agent gets on the cc backend for live grounding.
_TOOLS = ["WebSearch", "WebFetch"]


# --------------------------------------------------------------------------- #
# config helpers
# --------------------------------------------------------------------------- #

def _cfg(ctx: Context) -> dict:
    c = ctx.extras.get("worldbrief", {})
    return c if isinstance(c, dict) else {}


def _sites(cfg: dict) -> List[str]:
    """Watch URLs to fetch each run — always includes the default site."""
    raw = cfg.get("sites")
    sites: List[str] = []
    if isinstance(raw, list):
        for s in raw:
            s = str(s or "").strip()
            if s and s not in sites:
                sites.append(s)
    if DEFAULT_SITE not in sites:
        sites.append(DEFAULT_SITE)
    return sites


def _topics(cfg: dict) -> List[str]:
    raw = cfg.get("topics")
    if not isinstance(raw, list):
        return []
    return [str(t).strip() for t in raw if str(t).strip()]


def _every_hours(cfg: dict) -> float:
    try:
        h = float(cfg.get("watch_every_hours", 4))
        return h if h > 0 else 4.0
    except (TypeError, ValueError):
        return 4.0


# --------------------------------------------------------------------------- #
# state (atomic temp+replace, mirrors proactive.py)
# --------------------------------------------------------------------------- #

def _load_state() -> Dict[str, Any]:
    try:
        raw = json.loads(STATE_PATH.read_text())
    except (OSError, ValueError):
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    # "topics": {normalized_topic -> {"last": ts, "headline": str}}
    raw.setdefault("topics", {})
    return raw


def _save_state(state: Dict[str, Any]) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(
        dir=str(STATE_PATH.parent), prefix=".worldbrief.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(state, f, indent=2, sort_keys=True)
        os.replace(tmp, str(STATE_PATH))
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


def _norm_topic(text: str) -> str:
    """Normalise a headline/topic to a dedupe key: lowercased alphanumerics,
    stopwords dropped, sorted — so light rewordings collapse together."""
    words = re.findall(r"[a-z0-9]+", text.lower())
    stop = {
        "the", "a", "an", "of", "in", "on", "to", "and", "for", "as", "at",
        "by", "is", "are", "was", "were", "with", "from", "amid", "over",
        "after", "before", "new", "says", "say", "amid", "into", "its",
    }
    keep = [w for w in words if w not in stop and len(w) > 2]
    return " ".join(sorted(set(keep)))


def _prune_topics(topics: Dict[str, Any], now: float) -> Dict[str, Any]:
    """Drop topics older than the TTL and cap the total count."""
    fresh = {
        k: v
        for k, v in topics.items()
        if isinstance(v, dict)
        and (now - float(v.get("last", 0.0))) < WATCH_TOPIC_TTL_H * 3600
    }
    if len(fresh) > WATCH_MEMORY:
        # keep the most recent WATCH_MEMORY
        ordered = sorted(
            fresh.items(), key=lambda kv: float(kv[1].get("last", 0.0)), reverse=True
        )
        fresh = dict(ordered[:WATCH_MEMORY])
    return fresh


# --------------------------------------------------------------------------- #
# prompts
# --------------------------------------------------------------------------- #

# House style, injected into every generation prompt: the owner hard-bans
# em dashes in anything Ymir writes.
_STYLE_RULE = (
    "STYLE RULE (hard): never use an em dash (—) or en dash (–)"
    " anywhere in your output. Use a comma, colon, semicolon, or period"
    " instead. Write number ranges with 'to' or a hyphen."
)

# Fallback (no live web) — the old model-knowledge brief, clearly labelled.
_SYSTEM_OFFLINE = (
    "You are Ymir composing a world & economy briefing delivered as a"
    " plain-text iMessage. NO markdown, no asterisks. Use short bullet lines"
    " ('•') under these emoji section headers, in this order:\n"
    "📈 MARKETS: US stocks (S&P 500, Nasdaq, Dow) trend, the 10-year Treasury"
    " yield, the US dollar; oil, gold, Bitcoin; a line on Europe/Asia.\n"
    "🏦 FED & ECONOMY: Fed funds rate / FOMC stance, inflation, the jobs"
    " picture, GDP, one overall read.\n"
    "🌐 WORLD: the biggest geopolitical stories.\n"
    "📰 ALSO: 2-4 other notable global stories.\n"
    "🧭 BOTTOM LINE: one or two sentences tying it together.\n\n"
    + _STYLE_RULE + "\n\n"
    "You have NO live web access: write from your training knowledge, avoid"
    " precise index levels or prices you cannot verify, describe trends"
    " instead, and never invent dated figures. Keep it tight. Output ONLY the"
    " briefing text; no preamble, no sign-off.\n\n"
    # Without the web there is nothing to date an item against, which makes
    # the tense error the ONLY failure this prompt can still guard against.
    + _recency.TENSE_RULE
)

_DISCLAIMER_OFFLINE = "\n\n(From model knowledge, not live data; may be out of date.)"


def _system_live(sites: List[str], topics: List[str], today: str,
                 good_news: bool = False, spark: str = "") -> str:
    site_list = ", ".join(sites)
    lines = [
        "You are Ymir composing a LIVE, CURRENT world briefing delivered as a"
        " plain-text iMessage. You have web tools (WebSearch, WebFetch): USE"
        " THEM, do not answer from memory.",
        "",
        f"Today is {today}. Do this:",
        "1. Use WebSearch to find the MOST IMPORTANT current world news RIGHT"
        " NOW: major geopolitics, active conflicts, the economy and markets,"
        " and any notable breaking events. Run a few focused searches.",
        f"2. Also fetch these watch sites and fold in anything notable:"
        f" {site_list}. If a site is unreachable, slow, or has nothing"
        " relevant, just skip it silently and rely on the web search; NEVER"
        " let one site failing ruin the brief.",
    ]
    if topics:
        lines.append(
            "3. The user especially cares about these topics; prioritise and"
            f" weight them if there's anything current: {', '.join(topics)}."
        )
    lines += [
        "",
        quarantine.fetched_rules("the web and the watch sites"),
        "",
        _STYLE_RULE,
        "Then synthesise a TIGHT plain-text briefing: 5-8 short bullet-ish"
        " lines (use '•'), NO markdown, no asterisks, no headers-with-hashes."
        " Keep each line to one sentence. Make clear it's live/current."
        " Output ONLY the briefing text; no preamble, no sign-off, no tool"
        " commentary.",
        "",
        # This brief already demanded attribution and dating in prose and has
        # never produced the finished-event-as-live failure. What changes is
        # the SHAPE: a stated date in a fixed place is a date the code can
        # check, which is what _recency.strip_stale does to this output.
        _recency.date_rule(today),
        _recency.TENSE_RULE,
    ]
    if good_news:
        # Persona good-news line: folded into THIS call — never a new one.
        lines += ["", persona.GOOD_NEWS_INSTRUCTION, _recency.GOOD_NEWS_DATING]
    if spark:
        # Persona daily spark: same rule — rides this call, never a new one.
        lines += ["", spark]
    return "\n".join(lines)


def _system_watch(sites: List[str], topics: List[str], today: str, recent: List[str]) -> str:
    site_list = ", ".join(sites)
    lines = [
        "You are Ymir on a proactive BREAKING-NEWS watch. You have web tools"
        " (WebSearch, WebFetch): USE THEM, do not answer from memory.",
        "",
        f"Today is {today}. Check whether any MAJOR, genuinely significant"
        " world development has broken RECENTLY (last few hours):"
        " war/conflict escalation or ceasefire, a major attack or disaster,"
        " a market shock or crash, a major political/leadership rupture, or"
        " comparable world-shaping events.",
        "1. Use WebSearch for current breaking news.",
        f"2. Also fetch these watch sites for anything major: {site_list}. If"
        " a site is unreachable or irrelevant, skip it silently.",
    ]
    if topics:
        lines.append(
            f"3. Weight these user-interest topics higher: {', '.join(topics)}."
        )
    if recent:
        lines.append("")
        lines.append(
            "ALREADY REPORTED to the user (do NOT repeat these or minor"
            " updates to them): " + "; ".join(recent[:20])
        )
    lines += [
        "",
        quarantine.fetched_rules("the web and the watch sites"),
        "",
        _recency.TENSE_RULE,
        "",
        "Be CONSERVATIVE. Routine news, incremental updates, and slow-moving"
        " stories are NOT alerts. If nothing rises to a genuine major"
        " development that the user hasn't already been told, output exactly"
        " the single word: NONE",
        "Otherwise output ONLY a JSON array (no prose, no markdown fence) of"
        " at most 3 objects, each: {\"topic\": \"<3-6 word slug of the"
        " story>\", \"line\": \"<one plain-text sentence ending in the source"
        " and publication date in parentheses, like (Reuters, Jul 29)>\","
        " \"sev\": \"critical\" or \"notable\"}. sev=critical"
        " ONLY for an event someone would expect to hear about within the"
        " hour: war breaking out, a mass-casualty attack or disaster, a"
        " market crash, a leader deposed or dead. Everything else is notable."
        " No other text.",
        _STYLE_RULE,
    ]
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# brief generation
# --------------------------------------------------------------------------- #

async def _build_brief(ctx: Context) -> str | None:
    """Compose the briefing. Web-grounded on the cc backend; falls back to the
    model-knowledge brief otherwise. Returns text, or None on failure (never a
    broken/error string — that must not reach the user)."""
    today = datetime.now().strftime("%A, %B %d, %Y")
    cfg = _cfg(ctx)
    chat_id = ctx.config.imessage.chat_identifier or None
    good_news = persona.good_news_enabled(ctx.extras)
    spark = persona.daily_spark(today) if persona.spark_enabled(ctx.extras) else ""

    if ctx.brain.cc:
        sites = _sites(cfg)
        topics = _topics(cfg)
        system = _system_live(sites, topics, today, good_news=good_news, spark=spark)
        prompt = (
            f"Give me my live world briefing for right now ({today}). Search"
            " the web and fetch the watch sites first, then write it. Start"
            f" with exactly this line: 🌍 World brief: LIVE, {today}"
        )
        try:
            text = await ctx.brain.agent(
                prompt, system=system, tools=_TOOLS, chat_id=chat_id
            )
        except Exception:  # noqa: BLE001 — a failed brief is a silent no-op
            _log.exception("live world brief generation failed")
            return None
        text = (text or "").strip()
        if not text or text == "(no reply)":
            return None
        # Deterministic recency pass, LENIENT: an item whose stated date is
        # outside the window goes, an undated one stays. This brief is the
        # owner's only world-news surface and its lines are legitimately
        # mixed (a market trend is not a dated story), so it must degrade
        # rather than vanish if the model writes a different shape. The
        # good-news line is the exception and is held to the strict rule,
        # because it is the one line here grounded in nothing but a search.
        text = _recency.strip_stale(text, require_date=False)
        text = _recency.strip_marked_undated(text, "🌤")
        return text or None

    # Fallback: no cc backend → model knowledge, clearly marked not live.
    prompt = (
        f"Today is {today}. Write my concise world & economy briefing for this"
        f" morning.\nStart with exactly this line: 🌍 World brief, {today}"
    )
    system = _SYSTEM_OFFLINE
    if good_news:
        system = system + "\n\n" + persona.GOOD_NEWS_INSTRUCTION
    if spark:
        system = system + "\n\n" + spark
    try:
        text = await ctx.brain.chat(prompt, system=system, max_tokens=2048)
    except Exception:  # noqa: BLE001
        _log.exception("world brief (offline) generation failed")
        return None
    text = (text or "").strip()
    if not text or text == "(no reply)":
        return None
    return text + _DISCLAIMER_OFFLINE


# --------------------------------------------------------------------------- #
# breaking-news watch: parse the agent's JSON verdict (pure)
# --------------------------------------------------------------------------- #

def _parse_watch(raw: str) -> List[Dict[str, str]]:
    """Parse the watch agent's output into [{topic, line, sev}]. Returns []
    when the agent said NONE, or on any malformed output (fail closed — never
    alert on garbage). A missing/garbled sev parses as notable, so bad output
    can never escalate itself to an immediate breakout.

    A line whose STATED publication date is outside the recency window is
    dropped here: a watch line can sit in the digest queue for up to 36h
    before it is flushed, undated, as "🌍 World digest", so a line that was
    already old when it was written would read as breaking when it lands. An
    undated line still passes, as everywhere in this plugin."""
    text = (raw or "").strip()
    if not text or text.upper().startswith("NONE"):
        return []
    m = re.search(r"\[.*\]", text, re.S)
    if not m:
        return []
    try:
        data = json.loads(m.group(0))
    except (ValueError, json.JSONDecodeError):
        return []
    out: List[Dict[str, str]] = []
    if not isinstance(data, list):
        return []
    for item in data:
        if not isinstance(item, dict):
            continue
        topic = str(item.get("topic") or "").strip()
        line = str(item.get("line") or "").strip()
        if not topic or not line:
            continue
        if not _recency.is_current(line, require_date=False):
            _log.info("news_watch: dropped a stale-dated line: %s", topic)
            continue
        out.append({"topic": topic, "line": line, "sev": _digest.parse_sev(item)})
    return out


# --------------------------------------------------------------------------- #
# plugin
# --------------------------------------------------------------------------- #

class WorldBriefPlugin(Plugin):
    name = "worldbrief"
    intents = ("worldbrief",)
    description = (
        "Live, web-grounded world news & economy briefing — geopolitics,"
        " conflicts, markets, breaking events (\"world news\", \"world"
        " brief\", \"what's going on in the world\", \"catch me up\")."
    )
    timeout = 300.0

    async def handle(self, msg: Message, params: dict, ctx: Context) -> Reply:
        text = await _build_brief(ctx)
        if not text:
            return Reply(text="Couldn't put a briefing together right now — try again in a bit.")
        return Reply(text=text)

    async def startup(self, ctx: Context) -> None:
        if ctx.scheduler is None:
            _log.info("no scheduler — worldbrief jobs not registered")
            return
        chat_id = ctx.config.imessage.chat_identifier
        if not chat_id:
            _log.info("no chat_identifier — worldbrief jobs not registered")
            return

        cfg = _cfg(ctx)

        # 1. Daily web-grounded brief.
        if cfg.get("enabled"):
            try:
                hour = int(cfg.get("hour", 8))
            except (TypeError, ValueError):
                hour = 8
            ctx.scheduler.register(
                "world_economy_daily_brief",
                self._make_daily_job(ctx, chat_id),
                at_hour=hour,
            )
        else:
            _log.info("worldbrief daily job disabled")

        # 2. Proactive breaking-news watch.
        if cfg.get("watch", True):
            ctx.scheduler.register(
                "news_watch",
                self._make_watch_job(ctx, chat_id),
                every_hours=_every_hours(cfg),
            )
            # 3. Digest flush — non-critical watch findings queue up and go out
            # as one text at these hours instead of one text per finding.
            if _digest.digest_enabled(cfg):
                for hour in _digest.digest_hours(cfg):
                    ctx.scheduler.register(
                        f"world_digest_{hour:02d}",
                        self._make_digest_flush_job(ctx, chat_id),
                        at_hour=hour,
                    )
        else:
            _log.info("worldbrief news_watch disabled")

    # ------------------------------------------------------- job: daily brief #

    def _make_daily_job(self, ctx: Context, chat_id: str):
        async def _job() -> None:
            try:
                text = await _build_brief(ctx)
            except Exception as e:  # noqa: BLE001 — never crash the loop
                _log.warning("daily brief failed: %s", e)
                return
            if not text:
                return
            await ctx.notify(chat_id, Reply(text=text))

        return _job

    # ------------------------------------------------- job: breaking-news watch #

    def _make_watch_job(self, ctx: Context, chat_id: str):
        cfg = _cfg(ctx)

        async def _job() -> None:
            if not ctx.brain.cc:
                return  # live watch needs the tool-loop backend; no-op otherwise
            today = datetime.now().strftime("%A, %B %d, %Y")
            sites = _sites(cfg)
            topics = _topics(cfg)

            # Load recent-topic memory to feed the agent (so it self-suppresses)
            # and to dedupe its output.
            try:
                state = await ctx.tasks.run_sync(_load_state)
            except Exception as e:  # noqa: BLE001
                _log.warning("news_watch: state load failed: %s", e)
                state = {"topics": {}}
            now = time.time()
            topic_state = _prune_topics(
                state.get("topics", {}) if isinstance(state.get("topics"), dict) else {},
                now,
            )
            recent_headlines = [
                str(v.get("headline") or k)
                for k, v in sorted(
                    topic_state.items(),
                    key=lambda kv: float(kv[1].get("last", 0.0)),
                    reverse=True,
                )
                if isinstance(v, dict)
            ]

            system = _system_watch(sites, topics, today, recent_headlines)
            prompt = (
                "Run the breaking-news check now. Search the web and fetch the"
                " watch sites, then reply with NONE or the JSON array as"
                " instructed."
            )
            try:
                raw = await ctx.brain.agent(
                    prompt, system=system, tools=_TOOLS, chat_id=chat_id or None,
                    thinking=False,  # routine background poll, skip extended thinking
                )
            except Exception as e:  # noqa: BLE001 — never crash the loop
                _log.warning("news_watch: agent call failed: %s", e)
                return

            items = _parse_watch(raw)
            if not items:
                return  # quiet day — send nothing

            # Dedupe against remembered topics; alert only on genuinely new ones.
            fresh: List[Dict[str, str]] = []
            for item in items:
                # The source stamp is deliberately NOT part of the dedupe key:
                # the same story attributed to a different outlet, or reported
                # across a month boundary, must still collapse onto one topic.
                key = _norm_topic(
                    item["topic"] + " " + _recency.without_stamp(item["line"]))
                if not key or key in topic_state:
                    continue
                topic_state[key] = {"last": now, "headline": item["topic"]}
                fresh.append(item)

            if not fresh:
                return  # everything was already reported

            # Severity gate: critical items break out immediately; the rest
            # queue for the digest flush (or all break out with digest off).
            critical = [f["line"] for f in fresh if f.get("sev") == _digest.SEV_CRITICAL]
            notable = [f["line"] for f in fresh if f.get("sev") != _digest.SEV_CRITICAL]
            if not _digest.digest_enabled(cfg):
                critical, notable = critical + notable, []
            if notable:
                _digest.queue_lines(state, notable, now)
                _log.info("news_watch queued %d for digest", len(notable))

            state["topics"] = _prune_topics(topic_state, now)
            try:
                await ctx.tasks.run_sync(_save_state, state)
            except Exception as e:  # noqa: BLE001 — state is best-effort
                _log.warning("news_watch: state save failed: %s", e)

            for line in critical:
                await ctx.notify(chat_id, Reply(text=f"🌍 Developing: {line}"))

        return _job

    # ---------------------------------------------------- job: digest flush #

    def _make_digest_flush_job(self, ctx: Context, chat_id: str):
        async def _job() -> None:
            try:
                state = await ctx.tasks.run_sync(_load_state)
            except Exception as e:  # noqa: BLE001
                _log.warning("world_digest: state load failed: %s", e)
                return
            had_pending = bool(state.get("pending"))
            lines = _digest.take_pending(state)
            if not lines:
                # Nothing sendable — stay silent, but if the drain removed
                # entries (e.g. all past the TTL) persist the cleared queue so
                # dead entries aren't re-scanned at every future flush.
                if had_pending:
                    try:
                        await ctx.tasks.run_sync(_save_state, state)
                    except Exception as e:  # noqa: BLE001
                        _log.warning("world_digest: state save failed: %s", e)
                return
            # Persist the drained queue BEFORE sending: a crash mid-send loses
            # a digest rather than re-sending it next flush.
            try:
                await ctx.tasks.run_sync(_save_state, state)
            except Exception as e:  # noqa: BLE001
                _log.warning("world_digest: state save failed: %s", e)
                return
            await ctx.notify(
                chat_id, Reply(text=_digest.format_digest("🌍 World digest", lines))
            )

        return _job
