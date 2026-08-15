"""marketing — Ymir as a deep SEO / online-marketing / platform-algorithm expert.

Covers, live-researched (algorithms change constantly, so it checks what's
CURRENT rather than answering from memory):
  • SEO — technical + on-page + content SEO, keyword/intent research, SERP
    features, link building, local SEO.
  • Online marketing — funnels, paid ads (Meta/Google), email, content strategy,
    conversion, analytics.
  • Platform ALGORITHMS — how ranking/recommendation actually works on Instagram
    (Reels/Feed/Explore), YouTube (Browse/Suggested/Search/Shorts), and TikTok
    (For You Page): the real signals (watch time, retention, CTR, saves, shares,
    completion, rewatch) and how to optimize for each.
  • YouTube EDITING — retention editing, hooks/pattern-interrupts, pacing,
    packaging (titles/thumbnails), and what keeps viewers watching.

Focus is auto-detected from the message: seo / youtube / tiktok / instagram /
editing / ads / general. Grounds advice in authoritative / practitioner sources
over random blogs, and gives concrete, do-this-now tactics.
"""

from __future__ import annotations

import json
import shutil
import subprocess

from .. import log
from ..events import Message, Reply
from .base import Context, Plugin

_log = log.get("marketing")


def _yt_signals(query: str, n: int = 15) -> str:
    """Pull REAL current YouTube results for a topic via yt-dlp (no API key /
    quota) so YouTube advice reverse-engineers packaging that actually works,
    not generic CTR theory. Blocking — call via ctx.tasks.run_sync. Best-effort:
    returns '' if yt-dlp is unavailable or the search fails."""
    exe = shutil.which("yt-dlp")
    if not exe or not query.strip():
        return ""
    try:
        r = subprocess.run(
            [exe, "--dump-json", "--flat-playlist", "--no-warnings",
             f"ytsearch{n}:{query.strip()[:120]}"],
            capture_output=True, text=True, timeout=45,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    rows = []
    for line in r.stdout.splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue
        title = d.get("title")
        if title:
            rows.append((title, d.get("view_count") or 0, d.get("channel") or d.get("uploader") or ""))
    if not rows:
        return ""
    rows.sort(key=lambda x: x[1], reverse=True)
    lines = [f"- {t[:80]} — {v:,} views ({c})" for t, v, c in rows[:10]]
    return ("REAL current top YouTube results for this topic (titles + view"
            " counts — study the packaging/titles that actually win):\n"
            + "\n".join(lines))

_TOOLS = ["WebSearch", "WebFetch"]

_EXPERT = (
    "You are Ymir acting as a world-class growth-marketing expert — equal parts"
    " SEO technician, paid-media strategist, and short-form platform-algorithm"
    " specialist. You give CONCRETE, current, tactical advice (specific steps,"
    " numbers, examples), never generic filler. Use your web tools to verify"
    " what's CURRENT (platform algorithm changes move fast) rather than relying"
    " on memory, and prefer authoritative/practitioner sources (official"
    " creator/newsroom docs, respected SEO/marketing authorities, experienced"
    " creators) over random blogs; flag anything uncertain. Plain text for"
    " iMessage — NO markdown tables, no asterisks, tight lines."
)

# focus -> (keywords, task prompt)
_FOCUS = {
    "seo": (
        ("seo", "search engine", "rank on google", "keyword", "serp", "backlink", "google search"),
        "Give a concrete SEO action plan. Cover: (1) keyword + search-intent"
        " research (how to find and prioritize), (2) on-page + technical SEO"
        " essentials, (3) content structure that ranks, (4) authority/links, (5)"
        " the current ranking signals that matter most and common mistakes. Give"
        " a prioritized do-this-first list.",
    ),
    "youtube": (
        ("youtube", "yt ", " yt", "youtube shorts", "subscribers", "watch time"),
        "Explain how to grow on YouTube right now. Cover the ALGORITHM (Browse,"
        " Suggested, Search, Shorts feed) and the real signals (CTR, average view"
        " duration/retention, watch time, session time, satisfaction), then"
        " concrete tactics for packaging (titles + thumbnails), the first 30"
        " seconds, retention editing, and long-form vs Shorts strategy.",
    ),
    "tiktok": (
        ("tiktok", "fyp", "for you page", "tik tok"),
        "Explain how the TikTok For You Page actually ranks content right now and"
        " how to optimize for it: completion rate, rewatches, shares, saves,"
        " comments, and the first-second hook. Give concrete tactics for hooks,"
        " pacing, trending sounds, posting cadence, and what suppresses reach.",
    ),
    "instagram": (
        ("instagram algorithm", "reels algorithm", "explore page", "ig reach", "instagram reach", "shadowban"),
        "Explain how Instagram ranking works right now across Reels, Feed, and"
        " Explore — the real signals (watch time, sends/shares, saves, likes,"
        " replies) — and concrete tactics to maximize reach: hooks, retention,"
        " shareability, posting cadence, trending audio, hashtags/keywords, and"
        " what actually hurts reach (myths vs reality).",
    ),
    "editing": (
        ("editing", "edit", "retention", "hook", "pacing", "thumbnail", "b-roll", "capcut", "premiere"),
        "Teach retention-focused video EDITING for YouTube/short-form. Cover: the"
        " hook (first 3-5s), pattern interrupts + pacing, cutting on the beat,"
        " removing dead air, b-roll/text/zoom techniques, audio, and packaging"
        " (thumbnail + title) as part of editing. Give a concrete editing"
        " checklist. (Note: Ymir can auto-cut clips to a song's beat — see"
        " beatedit.)",
    ),
    "ads": (
        ("ads", "paid", "facebook ads", "meta ads", "google ads", "ppc", "roas", "funnel", "email marketing"),
        "Give a concrete paid-marketing + funnel plan. Cover: which channel for"
        " the goal (Meta vs Google vs short-form), campaign structure, creative"
        " that converts, budget/testing approach, key metrics (CPM, CTR, CPC,"
        " ROAS, CAC), landing-page + email follow-up, and how to read the data.",
    ),
}


def _focus(text: str) -> str:
    low = (text or "").lower()
    # most-specific first
    for name in ("editing", "seo", "youtube", "tiktok", "instagram", "ads"):
        keys, _ = _FOCUS[name]
        if any(k in low for k in keys):
            return name
    return "general"


def _task(focus: str) -> str:
    if focus in _FOCUS:
        return _FOCUS[focus][1]
    return (
        "Give a concrete online-marketing growth plan tailored to what the user"
        " is asking. Weave together SEO, short-form platform algorithms"
        " (Instagram/YouTube/TikTok), content, and paid where relevant. Lead with"
        " the single highest-leverage move, then a prioritized do-this-now list."
    )


class MarketingPlugin(Plugin):
    name = "marketing"
    intents = ("seo", "youtube", "tiktok", "algorithm")
    description = (
        "Expert SEO + online-marketing + platform-algorithm advice: how"
        " Instagram/YouTube/TikTok ranking actually works and how to grow, plus"
        " YouTube retention editing, SEO, and paid ads. Live-researched, current,"
        " and tactical. Ask about SEO, YouTube, TikTok, editing, or ads."
    )
    timeout = 300.0

    def catalog_entries(self) -> list[dict]:
        # Per-platform descriptions so the router can discriminate. The focus
        # really does change the answer: `_task` returns a different brief per
        # platform, and the YouTube lane additionally pulls live yt-dlp signals
        # before it answers. `algorithm` is the catch-all for ranking mechanics
        # that name no single platform, so it says so rather than repeating the
        # other three.
        return [
            {"intent": "seo", "description":
                "SEO advice: how search ranking works now, keyword and on-page "
                "work, and what actually moves organic traffic."},
            {"intent": "youtube", "description":
                "YouTube growth grounded in real signals pulled with yt-dlp: "
                "titles, thumbnails, retention editing, and what the algorithm "
                "rewards."},
            {"intent": "tiktok", "description":
                "TikTok growth: how For You ranking works, hook structure, "
                "posting cadence, and what gets a video pushed."},
            {"intent": "algorithm", "description":
                "Platform-ranking mechanics in general (Instagram reels, "
                "short-form reach, paid ads): why reach rises or falls when the "
                "question names no single platform."},
        ]

    async def handle(self, msg: Message, params: dict, ctx: Context) -> Reply:
        text = msg.text or ""
        # prefer the routed intent when it names a platform
        intent = (params or {}).get("intent") or ""
        focus = intent if intent in ("seo", "youtube", "tiktok") else _focus(text)

        # For YouTube advice, ground it in REAL data (yt-dlp, no API key).
        signals = ""
        if focus == "youtube":
            try:
                signals = await ctx.tasks.run_sync(_yt_signals, text)
            except Exception as e:  # noqa: BLE001
                _log.warning("yt-dlp signals failed: %s", e)

        prompt = (
            "Here's what I need help with: “" + text.strip() + "”.\n\n"
            + (signals + "\n\n" if signals else "") +
            "Research anything current first, then answer. " + _task(focus) +
            "\nBe specific and actionable; cite where a claim comes from when it"
            " matters."
        )

        if ctx.brain.cc:
            try:
                out = await ctx.brain.agent(prompt, system=_EXPERT, tools=_TOOLS, chat_id=msg.chat_id or None)
            except Exception as e:  # noqa: BLE001
                _log.warning("marketing research failed: %s", e)
                out = ""
        else:
            try:
                out = await ctx.brain.chat(prompt, system=_EXPERT, max_tokens=2048)
            except Exception:  # noqa: BLE001
                out = ""

        out = (out or "").strip()
        if not out or out == "(no reply)":
            return Reply(text="Couldn't pull that together right now — try again in a moment.")
        return Reply(text=out)
