"""learn — teach Ymir a durable lesson (roadmap Pillar 3: learning loops).

The research is blunt: agents improve from EXTERNAL signals (your corrections,
real outcomes), not from judging their own reasoning. So this captures lessons
YOU give — "learn: when I ask for a beat, default to 140 BPM", "next time, keep
market briefs to 5 lines" — and stores each as its own incremental row (no
wholesale rewrite, which the research shows erodes memory).

Lessons are structured (keyword tags + optional linked plugin) and Ymir pulls
the RELEVANT ones into its system prompt per message; the rest stay as a
one-line index. So teaching it more never quietly evicts what you taught it
before (see ymir/memory.py — relevance-gated recall).

  • "learn: <lesson>" / "next time <...>" / "remember to <...>"  → save a lesson
  • "learn [markets]: <lesson>"                                  → link to a plugin
  • "pin <phrase>" / "unpin <phrase>"                            → always apply it
  • "what have you learned"                                      → list them
  • "forget <phrase>" / "forget all corrections"                 → remove matches

Lessons marked [auto] were captured from an explicit correction you made right
after a reply ("no, use metric instead") — never from Ymir judging itself.
"""

from __future__ import annotations

import re

from .. import log
from ..events import Message, Reply
from ..memory import is_corrections_phrase as _is_corrections_phrase
from .base import Context, Plugin

_log = log.get("plugins.learn")

_TEACH = re.compile(
    r"^\s*(please\s+)?(learn|remember|note|keep in mind|take note|for future"
    r"(?:\s+reference)?|going forward|from now on|next time)\b[:,]?\s*"
    r"(that\s+|to\s+)?",
    re.I,
)
_LIST = re.compile(r"\b(what have you learned|what did you learn|show|list)\b.*\blearn", re.I)
_FORGET = re.compile(r"^\s*(forget|unlearn|drop)\b[:,]?\s*(that\s+|the\s+)?", re.I)
_PIN = re.compile(r"^\s*(un)?pin\b[:,]?\s*(that\s+|the\s+)?", re.I)
# "learn [markets]: keep briefs to 5 lines" → link the lesson to that plugin
_TARGET = re.compile(r"^\s*[\[(]\s*([a-z0-9_]{2,24})\s*[\])]\s*[:,]?\s*", re.I)


class LearnPlugin(Plugin):
    name = "learn"
    intents = ("learn", "teach", "learnings")
    description = (
        "Teach Ymir a durable lesson it will apply going forward (e.g. 'learn:"
        " keep briefs to 5 lines', 'next time default beats to 140 BPM'). Also"
        " 'what have you learned' to list, 'pin <phrase>' to always apply one,"
        " or 'forget <phrase>' / 'forget all corrections' to remove."
    )
    timeout = 15.0

    def catalog_entries(self) -> list[dict]:
        # Two lines, not three. Writing a lesson and reading the lessons back
        # are different asks, and handle() has a separate branch for the list,
        # so `learnings` earns its own line. `teach` said nothing `learn` does
        # not, and its wording collided with the skill library ("teach
        # yourself: ..."), so it is no longer advertised; it stays in `intents`
        # and stays dispatchable.
        return [
            {"intent": "learn", "description":
                "Teach Ymir a durable one-line rule it applies from now on "
                "('learn: keep briefs to five lines'), or pin / forget one."},
            {"intent": "learnings", "description":
                "List the lessons Ymir has already learned, including the ones "
                "it captured automatically from your corrections."},
        ]

    async def handle(self, msg: Message, params: dict, ctx: Context) -> Reply:
        if ctx.memory is None:
            return Reply(text="Memory isn't available right now.")
        text = (msg.text or "").strip()
        low = text.lower()

        # list
        if _LIST.search(low) or (params or {}).get("intent") == "learnings" \
                or low in ("what have you learned", "learnings"):
            rows = ctx.memory.learnings(limit=30)
            if not rows:
                return Reply(text="I haven't learned any lessons yet. Teach me: “learn: <something>”.")
            lines = ["📘 What I've learned:"]
            auto = 0
            for r in rows[:20]:
                marks = []
                if r.get("pinned"):
                    marks.append("📌")
                if r.get("source") == "correction":
                    marks.append("[auto]")
                    auto += 1
                if r.get("plugin"):
                    marks.append(f"({r['plugin']})")
                tail = (" " + " ".join(marks)) if marks else ""
                lines.append(f"  • {r['lesson']}{tail}")
            if auto:
                lines.append(
                    "\n[auto] = captured from a correction you made. Say “forget"
                    " <phrase>” or “forget all corrections” to drop them."
                )
            return Reply(text="\n".join(lines))

        # pin / unpin
        if _PIN.match(low):
            unpin = low.lstrip().startswith("unpin")
            needle = _PIN.sub("", text).strip()
            if not needle:
                return Reply(text="Pin what? e.g. “pin keep briefs to 5 lines”.")
            n = ctx.memory.pin_learning(needle, pinned=not unpin)
            verb = "Unpinned" if unpin else "Pinned"
            return Reply(text=(f"{verb} {n} lesson{'s' if n != 1 else ''} matching “{needle}”."
                               if n else f"I didn't have a lesson matching “{needle}”."))

        # forget
        if _FORGET.match(low):
            needle = _FORGET.sub("", text).strip()
            if not needle:
                return Reply(text="Forget what? e.g. “forget 140 BPM”.")
            if _is_corrections_phrase(needle):
                n = ctx.memory.forget_learning(source="correction")
                return Reply(text=f"Dropped {n} auto-captured correction"
                                  f"{'s' if n != 1 else ''}.")
            n = ctx.memory.forget_learning(needle)
            return Reply(text=(f"Forgot {n} lesson{'s' if n != 1 else ''} matching “{needle}”."
                               if n else f"I didn't have a lesson matching “{needle}”."))

        # capture
        lesson = _TEACH.sub("", text).strip()
        # if the framing didn't match, still store the whole thing (router sent it here)
        if lesson == text and (params or {}).get("lesson"):
            lesson = str(params["lesson"]).strip()
        # optional "[plugin]" target, either from the text or from routed params
        plugin = str((params or {}).get("plugin") or "").strip().lower()
        m = _TARGET.match(lesson)
        if m:
            plugin = m.group(1).lower()
            lesson = lesson[m.end():].strip()
        if not lesson or len(lesson) < 4:
            return Reply(text="What should I learn? e.g. “learn: keep market briefs to 5 lines.”")
        # Call directly on the loop thread — Memory's connection is single-thread
        # (check_same_thread) by design; running this quick INSERT via the thread
        # pool raised "SQLite objects ... can only be used in that same thread"
        # and silently broke `learn:`. Local WAL commit is sub-millisecond.
        ok = ctx.memory.add_learning(lesson, "general", "user", plugin=plugin)
        if not ok:
            return Reply(text="Couldn't save that — try rephrasing.")
        tail = f" (for {plugin})" if plugin else ""
        return Reply(text=f"📘 Got it — I'll remember: “{lesson}”{tail}."
                          " I'll pull it up when it's relevant.")
