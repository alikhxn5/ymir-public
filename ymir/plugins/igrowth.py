"""igrowth — car-reel growth strategist for a configured creator account.

Turns "what should I post?" into a concrete shoot plan: car-reel concepts tied
to real locations around the creator's configured home base, paired with a song
energy/BPM and an on-beat edit style (hand the song + clips to the `beatedit`
plugin and Ymir cuts them to the beat for you).

WHOSE account and WHICH region are configuration, never source. With neither
configured the plugin makes no outbound call at all and answers with a short
setup note, so a checkout of this repo advertises nobody.

Runs LIVE research (WebSearch/WebFetch) so trending sounds and spot ideas are
current, and grounds advice in subject-matter/creator sources over random blogs.
Read `instagram` first for data on what's already working for you.

config.json extras block ("igrowth") — every key optional, every default empty:
    "igrowth": {
        "handle": "",     # e.g. "@yourhandle"
        "home_base": "",  # e.g. "the greater Metro City area"
        "notes": []       # standing local caveats fed to the location scout,
                          # e.g. a bridge closed for construction
    }

Focus by keyword: "locations"/"spots" → shoot-location scouting; "songs"/
"music" → sound/BPM pairing; otherwise → a full reel plan.
"""

from __future__ import annotations

from .. import log, quarantine
from ..events import Message, Reply
from .base import Context, Plugin

_log = log.get("igrowth")

_TOOLS = ["WebSearch", "WebFetch"]

_SETUP = (
    "No creator account is configured for reel planning yet. Add an"
    " \"igrowth\" block to config.json with \"handle\" (your Instagram handle)"
    " and \"home_base\" (the area you shoot in), then say \"reel ideas\" again."
)


def _cfg(ctx: Context) -> dict:
    c = ctx.extras.get("igrowth", {})
    return c if isinstance(c, dict) else {}


def _s(cfg: dict, key: str) -> str:
    v = cfg.get(key)
    return v.strip() if isinstance(v, str) and v.strip() else ""


def _notes(cfg: dict) -> str:
    raw = cfg.get("notes")
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return ""
    items = [str(n).strip() for n in raw if str(n).strip()]
    return (" Standing local notes to respect: " + " ".join(items)) if items else ""


def _configured(cfg: dict) -> bool:
    """A handle or a home base — one of the two is the minimum this plugin
    needs before it is worth spending a research call on."""
    return bool(_s(cfg, "handle") or _s(cfg, "home_base"))


def _advice_frame(cfg: dict) -> str:
    handle = _s(cfg, "handle")
    base = _s(cfg, "home_base")
    who = f" for the creator {handle}" if handle else ""
    where = f", based in {base}" if base else ""
    return (
        "You are Ymir, a sharp short-form CAR-content growth strategist"
        f"{who} (Instagram Reels + TikTok){where}."
        " Be concrete, current, and tactical — no generic filler. Prefer"
        " subject-matter and creator-growth sources over random blogs; use your"
        " web tools to check what's CURRENT (trending sounds, real local spots)"
        " rather than answering from memory. Plain text for iMessage — NO"
        " markdown tables, no asterisks.\n"
        "CURRENT PLATFORM FACTS (treat as hard constraints, verify if unsure):\n"
        "- Instagram ranks Reels primarily by SENDS/shares > watch-time/retention >"
        " likes. Optimize for shareable, rewatchable content, not just likes.\n"
        "- Use ~3-5 highly-relevant hashtags, NOT 20-30 (the old advice is stale).\n"
        "- Jump on a TRENDING sound in its first ~24-72h for the reach boost; after"
        " that its edge fades.\n"
        "- Drift phonk / hard trap for car edits sits ~140-150 BPM — good for fast"
        " on-beat cuts.\n"
        + quarantine.fetched_rules("the web")
    )


#: The unconfigured base frame — no handle, no home base. Kept as a module
#: constant because tests/test_quarantine.py asserts the untrusted-content
#: framing survives here.
_ADVICE_FRAME = _advice_frame({})


def _focus(text: str) -> str:
    low = (text or "").lower()
    if any(w in low for w in ("location", "spot", "place", "where", "shoot", "scout")):
        return "locations"
    if any(w in low for w in ("song", "music", "sound", "audio", "track", "bpm")):
        return "songs"
    return "plan"


def _prompt(focus: str, cfg: dict) -> tuple[str, str]:
    base = _s(cfg, "home_base") or "the area the creator shoots in"
    if focus == "locations":
        task = (
            "Scout 6-8 REAL, specific, visually striking spots in " + base +
            " for cinematic car videography. For each: the spot + area, why it"
            " films well (skyline/backdrop/texture/light), best time (golden or"
            " blue hour / night), car access + parking, and any safety/legality"
            " note. Mix downtown skyline vantage points, scenic drives,"
            " rooftop/parking-deck views, and industrial/mural districts. One"
            " tight block per spot." + _notes(cfg)
        )
    elif focus == "songs":
        task = (
            "Recommend how to pick MUSIC for car reels right now: 4-6 example"
            " sound types/genres that fit car content (drift phonk, hard trap,"
            " cinematic, etc.) with rough BPM ranges, how to find TRENDING sounds"
            " early for reach, and the licensing difference between the in-app"
            " sound library and commercial tracks (so audio isn't muted). For"
            " each genre, note the on-beat edit pacing it suits (fast cuts vs"
            " held shots)."
        )
    else:
        task = (
            "Give me 5 concrete, ready-to-shoot CAR REEL concepts. For EACH:\n"
            "- Hook (the first 1-2 seconds that stop the scroll)\n"
            "- A specific real LOCATION in " + base + " + best time of day\n"
            "- Song energy + rough BPM (and whether to use a trending sound)\n"
            "- The ON-BEAT edit style (e.g. cut every bar, fast double-time on the"
            " drop) — I can cut your clips to the beat automatically\n"
            "- Why it should perform (saves/shares/rewatch angle)\n"
            "Make them varied (rolling shots, static reveal, car-meet montage,"
            " location series, transformation). End with the single highest-"
            "leverage habit to grow fastest." + _notes(cfg)
        )
    prompt = (
        "Today, give me my car-content plan. Research the web first for anything"
        " current, then write it. Focus: " + focus + ".\n\n" + task +
        "\n\nEnd with one line: “Send me the song + your clips and say"
        " ‘edit on beat’ and I'll cut it to the rhythm.”"
    )
    return _advice_frame(cfg), prompt


class IGrowthPlugin(Plugin):
    name = "igrowth"
    intents = ("igrowth", "reelideas", "carreels", "shootspots", "reelplan")
    description = (
        "Car-reel growth ideas for your configured creator account: concrete"
        " reel concepts tied to real shoot locations near your home base + song"
        " /BPM pairing + on-beat edit style. Live-researched. Say 'reel ideas',"
        " 'shoot spots', or 'songs'."
    )
    timeout = 300.0

    def catalog_entries(self) -> list[dict]:
        # Advertise ONE line. `reelideas`, `carreels`, `shootspots` and
        # `reelplan` are pure aliases: the lane is chosen by `_focus(text)`,
        # so which of the five the router picked never reached the answer.
        # They stay dispatchable, they are just no longer separate choices.
        return [{"intent": "igrowth", "description": self.description}]

    async def handle(self, msg: Message, params: dict, ctx: Context) -> Reply:
        cfg = _cfg(ctx)
        if not _configured(cfg):
            return Reply(text=_SETUP)
        focus = _focus(msg.text or "")
        system, prompt = _prompt(focus, cfg)
        chat_id = msg.chat_id or None

        if ctx.brain.cc:
            try:
                text = await ctx.brain.agent(prompt, system=system, tools=_TOOLS, chat_id=chat_id)
            except Exception as e:  # noqa: BLE001
                _log.warning("igrowth research failed: %s", e)
                text = ""
        else:
            try:
                text = await ctx.brain.chat(prompt, system=system, max_tokens=2048)
            except Exception:  # noqa: BLE001
                text = ""

        text = (text or "").strip()
        if not text or text == "(no reply)":
            return Reply(text="Couldn't pull the plan together right now — try again in a moment.")
        return Reply(text=text)
