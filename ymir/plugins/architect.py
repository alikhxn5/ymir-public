"""architect — on-demand design briefs from Ymir's heaviest reasoning pass.

`architect: <goal>` hands the goal to `kernel.architect`, which makes ONE
tool-free `claude -p` call on the architect model with a much larger
extended-thinking budget, and returns a blueprint: architecture, components
and boundaries, data flow, failure modes, an ordered build sequence, and what
it would deliberately not build.

This is the ONE path that adds an LLM call rather than replacing one — the
owner explicitly asked for design work, so paying ~60-90s of Max quota for it
is the point. The automatic (kernel) path never works this way: there the
architect REPLACES the orchestrator's synthesis call and the call count is
unchanged. Ordinary chat never reaches this plugin.

The call is tool-free (same lock as `judge()`), so the brief is text and
nothing else — never authority to act. Anything consequential it suggests
still goes through `kernel.planner` + `Approvals.ask` like any other action.
"""

from __future__ import annotations

import re

from .. import log
from ..events import Message, Reply
from ..kernel.architect import Architect
from .base import Context, Plugin

_log = log.get("plugins.architect")

# "architect: X" / "architect X" / "design X" phrasings the router sends here.
_STRIP = re.compile(
    r"^\s*(architect|design|blueprint|plan out|how should i build)\b"
    r"\s*(a|an|the|out|for|me)?\s*[:\-—]?\s*",
    re.I,
)


class ArchitectPlugin(Plugin):
    name = "architect"
    intents = ("architect",)
    description = (
        "Deep software-architecture and design briefs. Give it a goal, get a"
        " blueprint: components, data flow, failure modes, build order,"
        " trade-offs, what NOT to build. Runs Ymir's heaviest reasoning pass."
        " Use for 'architect X', 'design X', 'how should I build Z'. Not for"
        " writing code and not for research questions."
    )
    # One deliberate() call with a 31999-token thinking budget is slow on
    # purpose; the dispatcher cap has to clear the kernel's own 300s timeout.
    timeout = 360.0

    async def handle(self, msg: Message, params: dict, ctx: Context) -> Reply:
        goal = (params or {}).get("goal") or _STRIP.sub("", msg.text or "", count=1)
        goal = goal.strip()
        if not goal:
            # No goal → no call. A brain call costs the owner's quota; asking
            # is free.
            return Reply(text=(
                "What should I design? Give me a goal, like "
                "'architect: a rate limiter for the web API'. I'll come back"
                " with components, data flow, failure modes and a build order."
            ))
        brief = await Architect(ctx.brain).review(
            goal,
            # The owner's own request is trusted input, not fetched content.
            [{"source": "the owner's request", "text": goal, "trusted": True}],
            owner=msg.chat_id,
            kind="software",
        )
        if not brief:
            _log.info("architect produced no brief for %r", goal[:60])
            return Reply(text=(
                "No brief this time. The reasoning pass came back empty."
                " Try again, or narrow the goal."
            ))
        return Reply(text=brief)
