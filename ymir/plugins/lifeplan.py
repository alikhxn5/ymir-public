"""lifeplan — the standing operating plan, parsed from a markdown file.

The owner keeps one source-of-truth plan in iCloud (default
~/reading/plan.md, a symlink into CloudDocs). This plugin reads it, works
out where he stands against it, and surfaces that in two places:

  - `plan_material()` is folded into the morning brief as a short "today"
    line, so the plan is repeated to him every single morning without him
    having to ask (the whole point: the plan he forgets is the plan that
    fails).
  - the "lifeplan" intent answers on demand at any hour ("what's the plan",
    "what should I do today", "what am I supposed to be working on"), and
    tailors the suggestion to the time of day and day of week using the
    standing context in the file.

Parsing is deliberately dumb and forgiving. The file is a human document
first; a heading he renames should degrade one section, never raise. Every
reader returns empty on surprise.

The plan file format (see ~/reading/plan.md):

    ## North star            free text, first non-empty paragraph is used
    ## Rules                 numbered or bulleted lines
    ## Milestones            - [ ] YYYY-MM-DD  description
    ## This week             - [ ] description
    ## Standing context ...  bulleted lines, passed to the model as context

config.json extras block ("lifeplan"):
    "lifeplan": {
        "enabled": true,
        "path": "~/reading/plan.md"
    }
"""

from __future__ import annotations

import re
import time
from datetime import date, datetime
from pathlib import Path
from typing import Optional

from .. import log
from ..events import Message, Reply
from .base import Context, Plugin

_log = log.get("plugins.lifeplan")

DEFAULT_PATH = "~/reading/plan.md"

#: A checklist line: "- [ ] 2026-09-15 Ship Ymir publicly" (date optional).
_ITEM = re.compile(
    r"^\s*[-*]\s*\[(?P<mark>[ xX])\]\s*"
    r"(?:(?P<date>\d{4}-\d{2}-\d{2})\s+)?"
    r"(?P<text>.+?)\s*$"
)

#: A plain bullet or numbered line, for Rules / Standing context.
_BULLET = re.compile(r"^\s*(?:[-*]|\d+[.)])\s+(?P<text>.+?)\s*$")

#: How many sections we are willing to hand the model. Keeps the prompt small.
MAX_RULES = 8
MAX_CONTEXT = 10
MAX_WEEK = 8


# --------------------------------------------------------------------------- #
# reading the file
# --------------------------------------------------------------------------- #

def plan_path(extras: dict) -> Path:
    """The configured plan file, expanded. Never raises."""
    cfg = extras.get("lifeplan") if isinstance(extras, dict) else None
    raw = (cfg or {}).get("path") if isinstance(cfg, dict) else None
    return Path(str(raw or DEFAULT_PATH)).expanduser()


def enabled(extras: dict) -> bool:
    cfg = extras.get("lifeplan") if isinstance(extras, dict) else None
    return bool(isinstance(cfg, dict) and cfg.get("enabled"))


def read_plan(path: Path) -> str:
    """The raw plan text; '' if the file is missing or unreadable.

    iCloud is the storage, so a not-yet-materialized placeholder is an
    ordinary outcome here, not an error worth alarming about.
    """
    try:
        return path.read_text(encoding="utf-8")
    except OSError as e:
        _log.info("lifeplan: cannot read %s: %s", path, e)
        return ""


def _sections(text: str) -> dict[str, list[str]]:
    """Split markdown into {lowercased heading: [lines]} for '##' headings.

    Heading matching downstream is by prefix, so "## Standing context for
    the daily brief" is found by looking for "standing context".
    """
    out: dict[str, list[str]] = {}
    current: Optional[str] = None
    for line in text.splitlines():
        if line.startswith("## "):
            current = line[3:].strip().lower()
            out[current] = []
        elif current is not None:
            out[current].append(line)
    return out


def _section(sections: dict[str, list[str]], prefix: str) -> list[str]:
    """Lines of the first section whose heading starts with `prefix`."""
    for head, lines in sections.items():
        if head.startswith(prefix):
            return lines
    return []


# --------------------------------------------------------------------------- #
# parsing the pieces
# --------------------------------------------------------------------------- #

def parse_items(lines: list[str]) -> list[dict]:
    """Checklist lines -> [{done, date, text}]. Non-matching lines ignored."""
    items: list[dict] = []
    for line in lines:
        m = _ITEM.match(line)
        if not m:
            continue
        items.append(
            {
                "done": m.group("mark").lower() == "x",
                "date": m.group("date"),
                "text": m.group("text").strip(),
            }
        )
    return items


def parse_bullets(lines: list[str], limit: int) -> list[str]:
    out: list[str] = []
    for line in lines:
        m = _BULLET.match(line)
        if m:
            out.append(m.group("text").strip())
        if len(out) >= limit:
            break
    return out


def first_paragraph(lines: list[str]) -> str:
    """The first non-empty run of lines in a section, joined with spaces."""
    buf: list[str] = []
    for line in lines:
        if line.strip():
            buf.append(line.strip())
        elif buf:
            break
    return " ".join(buf)


def next_milestone(items: list[dict]) -> Optional[dict]:
    """The first unchecked milestone in file order.

    File order, not date order, and deliberately: the owner writes the
    milestones as a sequence he intends to walk. A later milestone that
    happens to carry an earlier date should not jump the queue.
    """
    for it in items:
        if not it["done"]:
            return it
    return None


def days_until(iso: Optional[str], today: Optional[date] = None) -> Optional[int]:
    """Whole days from today to an ISO date; None if unparseable/absent.

    Negative means the date has passed, which the brief reports as overdue
    rather than hiding — a slipped milestone is exactly the thing he needs
    said out loud.
    """
    if not iso:
        return None
    try:
        target = datetime.strptime(iso, "%Y-%m-%d").date()
    except ValueError:
        return None
    return (target - (today or date.today())).days


def fmt_due(days: Optional[int]) -> str:
    """'in 11 days' / 'today' / '3 days overdue' / '' when undated."""
    if days is None:
        return ""
    if days == 0:
        return "today"
    if days > 0:
        return f"in {days} day{'s' if days != 1 else ''}"
    n = -days
    return f"{n} day{'s' if n != 1 else ''} overdue"


# --------------------------------------------------------------------------- #
# the shape handed to callers
# --------------------------------------------------------------------------- #

def parse(text: str, today: Optional[date] = None) -> dict:
    """Whole-file parse -> the dict every consumer here works from.

    Empty/garbage input yields the same shape with empty members, so callers
    never branch on parse failure.
    """
    sections = _sections(text)
    milestones = parse_items(_section(sections, "milestone"))
    week = [i for i in parse_items(_section(sections, "this week")) if not i["done"]]
    nxt = next_milestone(milestones)
    return {
        "north_star": first_paragraph(_section(sections, "north star")),
        "rules": parse_bullets(_section(sections, "rule"), MAX_RULES),
        "context": parse_bullets(_section(sections, "standing context"), MAX_CONTEXT),
        "milestones": milestones,
        "next": nxt,
        "next_due": fmt_due(days_until(nxt["date"], today)) if nxt else "",
        "week": week[:MAX_WEEK],
        "done_count": sum(1 for i in milestones if i["done"]),
    }


def plan_material(text: str, today: Optional[date] = None) -> str:
    """A compact block for the morning brief's notes. '' when there's nothing.

    Kept to a handful of lines on purpose: the brief already has weather,
    calendar, Canvas and markets competing for ~180 words, and the plan
    earns its place by being short and repeated, not long and skimmed.
    """
    p = parse(text, today)
    if not p["next"] and not p["week"]:
        return ""

    out: list[str] = []
    if p["north_star"]:
        out.append(f"North star: {p['north_star']}")
    if p["next"]:
        due = f" ({p['next_due']})" if p["next_due"] else ""
        out.append(f"Current milestone: {p['next']['text']}{due}")
        done, total = p["done_count"], len(p["milestones"])
        out.append(f"Milestones checked off: {done} of {total}")
    for it in p["week"]:
        out.append(f"Open this week: {it['text']}")
    return "\n".join(out)


# --------------------------------------------------------------------------- #
# the on-demand answer
# --------------------------------------------------------------------------- #

def day_shape(now: Optional[time.struct_time] = None) -> str:
    """A sentence about what today's window looks like, from the clock.

    Encodes the standing facts the owner gave: work roughly
    7am-2pm every day but Sunday, senior year at Belmont, best build window
    after work, Sunday the one fully open day.
    """
    t = now or time.localtime()
    hour, wday = t.tm_hour, t.tm_wday  # Monday=0 .. Sunday=6

    if wday == 6:
        if hour < 12:
            return "Sunday morning, the one fully open day this week. This is the real workday."
        if hour < 18:
            return "Sunday afternoon, still the most open block you get all week."
        return "Sunday evening. Last open hours before the week starts again."

    if hour < 7:
        return "Early, before work. Small window, best used for one thing you can finish."
    if hour < 14:
        return "You're likely at work until early afternoon. Anything suggested now should fit in a break."
    if hour < 18:
        return "Post-work afternoon. This is the best build block on a weekday."
    if hour < 23:
        return "Evening. Good for deep work, but protect the end of it — the plan has a sustainable floor for a reason."
    return "Late. The right move now is probably one small thing, then sleep."


_SYSTEM = (
    "You are Ymir, giving your user his marching orders for right now. "
    "You are given his standing operating plan and the shape of his day. "
    "Reply in plain text for iMessage — no markdown, no bullet symbols, no "
    "headers. Under 120 words. "
    "Structure: one line naming the current milestone and how long is left, "
    "then two or three specific actions he could actually do in the window "
    "described, then one short closing line. "
    "Make the actions concrete and small enough to finish — 'draft the "
    "README intro paragraph', not 'work on Ymir'. Prefer actions that move "
    "the current milestone. If something is overdue, say so plainly once, "
    "without lecturing. "
    "Be direct and warm. He asked to be told what to do, so tell him. Do not "
    "invent milestones, dates or facts that are not in the plan."
)


async def build_answer(ctx: Context, when: Optional[time.struct_time] = None) -> str:
    """The on-demand 'what do I do today' reply."""
    path = plan_path(ctx.extras)
    text = await ctx.tasks.run_sync(read_plan, path)
    if not text.strip():
        return (
            f"I can't read your plan file at {path}. If it moved, point "
            "lifeplan.path in config.json at the new location."
        )

    p = parse(text)
    shape = day_shape(when)

    notes = [f"[Right now] {time.strftime('%A, %B %d, %I:%M %p', when or time.localtime())}. {shape}"]
    if p["north_star"]:
        notes.append(f"[North star] {p['north_star']}")
    if p["next"]:
        due = f" — due {p['next_due']}" if p["next_due"] else ""
        notes.append(f"[Current milestone] {p['next']['text']}{due}")
    if p["week"]:
        notes.append("[Open this week]\n" + "\n".join(f"- {i['text']}" for i in p["week"]))
    if p["rules"]:
        notes.append("[Rules he set for himself]\n" + "\n".join(f"- {r}" for r in p["rules"]))
    if p["context"]:
        notes.append("[Standing context]\n" + "\n".join(f"- {c}" for c in p["context"]))

    reply = await ctx.brain.chat(
        "\n\n".join(notes), system=_SYSTEM, max_tokens=500
    )
    return (reply or "").strip() or "Plan's in the file, but I couldn't summarize it just now."


# --------------------------------------------------------------------------- #
# plugin
# --------------------------------------------------------------------------- #

class LifePlanPlugin(Plugin):
    name = "lifeplan"
    intents = ("lifeplan",)
    description = (
        "The standing operating plan — what he's working toward, the current"
        " milestone and how long is left, and what to actually do right now"
        " (\"what's the plan\", \"what should I do today\", \"what am I"
        " supposed to be working on\", \"remind me what we decided\")."
    )
    timeout = 180.0

    async def handle(self, msg: Message, params: dict, ctx: Context) -> Reply:
        return Reply(text=await build_answer(ctx))
