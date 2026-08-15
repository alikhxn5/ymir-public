"""career — live-researched job-hunt strategist.

Personalized career help: LinkedIn copy, resume/ATS guidance, and a job-search
plan, all grounded in current web research rather than recalled advice.

WHO it is helping is configuration, never source. The profile (name, school,
graduation date, focus field, target market, home base, standout assets) comes
from the `career` block in config.json and from the owner's own long-term facts
memory. With nothing configured the plugin is still useful: it gives general,
current guidance and asks for the few details it would need to personalize.

config.json extras block ("career") — every key optional, every default empty:
    "career": {
        "name": "",     # who the advice is for
        "school": "",   # e.g. "a State University Computer Science major"
        "grad": "",     # e.g. "spring 2030"
        "focus": "",    # e.g. "AI/ML" — the field being targeted
        "target": "",   # e.g. "the Boston area" — the market being targeted
        "base": "",     # where they are networking FROM
        "assets": ""    # free text: the real work worth featuring
    }

Focus by keyword: "linkedin" → profile optimization; "resume" → resume/ATS;
"apply"/"jobs" → job-search strategy + where to apply; otherwise → overall plan.

Note on LinkedIn: Ymir does NOT log into or automate LinkedIn (ToS/ban risk). It
optimizes your profile by giving you exact copy to paste in yourself.
"""

from __future__ import annotations

from .. import log, quarantine
from ..events import Message, Reply
from .base import Context, Plugin

_log = log.get("career")

_TOOLS = ["WebSearch", "WebFetch"]

#: Generic stand-ins used wherever a prompt needs to name the field or market
#: and config has not supplied one. Phrased so they read correctly inside the
#: sentences below without an article in front of them.
_ANY_FIELD = "the field the user names"
_ANY_MARKET = "the market the user names"

#: Facts memory is a general store, so only a narrow, career-shaped slice of it
#: is pulled in here. This prompt arms WebFetch (an agent-chosen outbound GET),
#: which is exactly why brain.agent() refuses to merge the owner's whole facts
#: block on this path — see ymir/brain.py:agent. A bounded profile lookup is a
#: deliberate, reviewable exception to that; a memory dump would not be.
_FACT_PREDICATES = (
    "stud", "school", "univ", "college", "major", "degree", "graduat",
    "works at", "worked", "research", "built", "project", "target",
    "career", "wants to", "aiming",
)
_FACT_SUBJECTS = ("user", "owner", "me", "i")
_MAX_FACTS = 8
_FACT_CHARS = 160


def _cfg(ctx: Context) -> dict:
    c = ctx.extras.get("career", {})
    return c if isinstance(c, dict) else {}


def _s(cfg: dict, key: str) -> str:
    v = cfg.get(key)
    return v.strip() if isinstance(v, str) and v.strip() else ""


def _facts(ctx: Context, chat_id: str | None) -> list[str]:
    """A short, career-shaped slice of long-term facts. Never raises."""
    memory = getattr(ctx, "memory", None)
    if memory is None or not chat_id:
        return []
    try:
        rows = memory.facts(chat_id)
    except Exception:  # noqa: BLE001 — memory is never allowed to break a reply
        return []
    out = []
    for f in rows or []:
        try:
            subject = str(f.get("subject") or "").strip().lower()
            predicate = str(f.get("predicate") or "").strip().lower()
            value = str(f.get("value") or "").strip()
        except AttributeError:
            continue
        if not value or subject not in _FACT_SUBJECTS:
            continue
        if not any(p in predicate for p in _FACT_PREDICATES):
            continue
        out.append(f"{subject} {predicate} {value}"[:_FACT_CHARS])
        if len(out) >= _MAX_FACTS:
            break
    return out


def _profile(cfg: dict, facts: list[str]) -> str:
    """The "who am I advising" paragraph, or "" when nothing is known."""
    name = _s(cfg, "name")
    school = _s(cfg, "school")
    grad = _s(cfg, "grad")
    focus = _s(cfg, "focus")
    target = _s(cfg, "target")
    assets = _s(cfg, "assets")
    if not any((name, school, grad, focus, target, assets, facts)):
        return ""

    parts = ["The user is ", name or "the owner of this assistant"]
    if school:
        parts.append(f", {school}")
    if grad:
        parts.append(f", graduating {grad}")
    if focus or target:
        oriented = f" oriented toward {focus}" if focus else ""
        where = f" in {target}" if target else ""
        parts.append(f", targeting a role{oriented}{where}")
    line = "".join(parts) + "."
    if assets:
        line += f" Real assets to feature: {assets}"
    if facts:
        line += " Also on file: " + "; ".join(facts) + "."
    return line


def _frame(cfg: dict, facts: list[str]) -> str:
    profile = _profile(cfg, facts)
    focus = _s(cfg, "focus") or _ANY_FIELD
    target = _s(cfg, "target") or _ANY_MARKET
    who = ("for this specific user. " + profile + " "
           if profile else
           "for whoever is asking. You have NOT been told who they are, what"
           " they studied, when they graduate or which market they want, so do"
           " not invent any of it: give guidance that holds generally, and END"
           " by asking for those four details (field, background, graduation"
           " date, target market) so the next answer can be specific. ")
    return (
        "You are Ymir acting as a sharp, current tech-career strategist "
        + who
        + "Be concrete and honest — real, current tactics, not generic advice."
        f" Use your web tools to check what the job market for {focus} and the"
        f" hiring bar look like RIGHT NOW for new-grad roles in {target}."
        " Prefer authoritative/recruiter/practitioner sources. Plain text for"
        " iMessage — NO markdown tables, no asterisks.\n"
        + quarantine.fetched_rules("the web")
    )


#: The unconfigured base frame — no profile, no facts. Kept as a module
#: constant because tests/test_quarantine.py asserts the untrusted-content
#: framing survives here.
_FRAME = _frame({}, [])


def _focus_of(text: str) -> str:
    low = (text or "").lower()
    if "linkedin" in low or "profile" in low:
        return "linkedin"
    if "resume" in low or "cv" in low or "ats" in low:
        return "resume"
    if any(w in low for w in ("apply", "jobs", "job search", "where", "companies", "internship", "offer", "recruiter")):
        return "jobs"
    return "plan"


def _task(focus: str, cfg: dict) -> str:
    field = _s(cfg, "focus") or _ANY_FIELD
    market = _s(cfg, "target") or _ANY_MARKET
    grad = _s(cfg, "grad")
    base = _s(cfg, "base")
    assets = "the user's real work described above" if _s(cfg, "assets") else "the user's real work"
    when = f" for a {grad} grad (when to apply, which internship cycle to aim at)" if grad else ""
    referrals = f" how to get referrals from a {base} base," if base else " how to get referrals without being local,"
    by_when = f" by/after {grad}" if grad else ""

    if focus == "linkedin":
        return (
            f"Optimize the user's LinkedIn for recruiters in {field}. Give"
            " READY-TO-PASTE copy: (1) a headline (with the keywords recruiters"
            " search), (2) an About section (first-person, leads with their"
            " strongest work, quantified), (3) how to list their research and"
            " projects as Featured/Projects with strong bullet points, (4) the"
            " exact Skills to add for search, (5) 3 concrete profile fixes that"
            " most move the needle for a new-grad. Reflect what recruiters"
            " actually filter on now."
        )
    if focus == "resume":
        return (
            f"Give resume guidance for a new-grad in {field} targeting {market}:"
            " structure, what to lead with, and 4-6 STRONG quantified bullet"
            f" points drafted from {assets}. Cover ATS keywords, one-page rule,"
            " and the single biggest mistake new-grads make. Make the bullets"
            " specific and metric-driven."
        )
    if focus == "jobs":
        return (
            "Give a concrete job-search plan: the role types to target, which"
            f" companies and programs in {market} actually hire new-grads in"
            f" {field} right now (established players, startups, new-grad"
            f" programs),{referrals} timing{when}, and how to leverage"
            f" {assets} to stand out. Prioritized, do-this-now."
        )
    return (
        f"Give a full plan to land a role in {field}, in {market}{by_when}: the"
        " biggest levers (portfolio, research, network, applications), a"
        " timeline from now to graduation, how to position their strongest"
        " work, and the single highest-leverage next action. Prioritized."
    )


class CareerPlugin(Plugin):
    name = "career"
    intents = ("career", "jobsearch", "linkedin", "resume")
    description = (
        "Live-researched job-hunt strategist: LinkedIn optimization"
        " (ready-to-paste copy), resume/ATS guidance, and job-search strategy,"
        " personalized from the profile in your config. Say 'linkedin',"
        " 'resume', 'jobs', or 'career plan'."
    )
    timeout = 300.0

    def catalog_entries(self) -> list[dict]:
        # Per-lane descriptions so the router can discriminate. These four map
        # onto the four prompts `_task` builds (plan, jobs, linkedin, resume),
        # so the deliverable really is different in each case; the shared line
        # was just lazy. Ready-to-paste LinkedIn copy and a resume rewrite are
        # not the same answer as "where should I apply".
        return [
            {"intent": "career", "description":
                "Long-range career plan: the biggest levers between now and "
                "graduation, a timeline, and the single highest-leverage next "
                "action."},
            {"intent": "jobsearch", "description":
                "Where to apply and how: target companies, which roles are "
                "worth the time, referrals, and application strategy for the "
                "current market."},
            {"intent": "linkedin", "description":
                "LinkedIn profile optimization with READY-TO-PASTE copy: "
                "headline, About section, Featured/Projects, and the exact "
                "skills recruiters filter on."},
            {"intent": "resume", "description":
                "Resume and ATS guidance: structure, what to lead with, and "
                "quantified bullet points drafted from your real work."},
        ]

    async def handle(self, msg: Message, params: dict, ctx: Context) -> Reply:
        cfg = _cfg(ctx)
        chat_id = msg.chat_id or None
        intent = (params or {}).get("intent") or ""
        focus = ("linkedin" if intent == "linkedin"
                 else "resume" if intent == "resume"
                 else _focus_of(msg.text or ""))
        frame = _frame(cfg, _facts(ctx, chat_id))
        prompt = (
            "My request: “" + (msg.text or "").strip() + "”.\n\n"
            "Research the current market first, then answer. " + _task(focus, cfg)
        )
        if ctx.brain.cc:
            try:
                out = await ctx.brain.agent(prompt, system=frame, tools=_TOOLS, chat_id=chat_id)
            except Exception as e:  # noqa: BLE001
                _log.warning("career research failed: %s", e)
                out = ""
        else:
            try:
                out = await ctx.brain.chat(prompt, system=frame, max_tokens=2048)
            except Exception:  # noqa: BLE001
                out = ""
        out = (out or "").strip()
        if not out or out == "(no reply)":
            return Reply(text="Couldn't pull the career plan together right now — try again in a moment.")
        return Reply(text=out)
