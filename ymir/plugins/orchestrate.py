"""orchestrate — plan first, then deep multi-agent research on a broad question.

Ymir plans before it executes: one planner call decides whether the goal is
clear enough to act on, what the sequence is, and whether it splits into
independent angles worth fanning out to parallel agents. Narrow, well-specified
questions skip planning entirely and go straight to one agent — multi-agent
costs ~15× the tokens and every `claude -p` call is ~60-90s of the owner's Max
quota, so the plan layer is built to ADD ZERO calls to the common case.

Two owner-facing behaviors live here rather than in the kernel, because they
are transport concerns:

  * **The clarifying question.** When a goal is genuinely underspecified Ymir
    asks ONE targeted question over iMessage, states the assumption it will
    otherwise use, and waits a bounded window. He answers by phone and may not
    look at it for hours, so silence is designed to be SAFE, not blocking:
    after the window the run proceeds on the stated assumption and the final
    answer says exactly what was assumed. The wait watches the conversation
    log (every inbound message is written there by the dispatcher before
    routing), so no router hook is needed; his reply is also routed normally,
    which is why the question asks for a short answer.

  * **Plan visibility.** "show the plan" prints the plan Ymir actually formed
    for the last run, including any step it refused to take on its own.

The whole swarm inherits the read/research-only tool lock — it can only report
back to you, never contact anyone else — and a plan is never authority to act:
kernel.planner strips consequential steps out of anything an agent sees.
"""

from __future__ import annotations

import asyncio
import re
import time

from .. import log
from ..events import Message, Reply
from ..kernel import planner
from ..kernel.grounding import qualification
from ..kernel.orchestrator import Orchestrator
from .base import Context, Plugin

_log = log.get("plugins.orchestrate")

_STRIP = re.compile(
    r"^\s*(orchestrate|deep[\s-]?dive|swarm|research|investigate|do a deep dive"
    r"(?:\s+on)?)\s*(on|into|about|:)?\s*",
    re.I,
)

# "show the plan" / "what was your plan". Anchored at the END so a research
# goal that merely contains the word ("explain the best 401k plan for me")
# can't be mistaken for a request to print the last plan.
_SHOWPLAN = re.compile(
    r"^\s*(show|see|print|display|what(?:'?s| is| was| were)?)\b[^?]{0,24}"
    r"\bplans?\b[\s.?!]*$|^\s*plans?[\s.?!]*$",
    re.I,
)

# How often the clarify wait re-checks the conversation log for an answer.
_POLL_S = 2.0


class OrchestratePlugin(Plugin):
    name = "orchestrate"
    intents = ("orchestrate", "deepdive", "swarm", "showplan")
    description = (
        "Deep multi-agent research on a BROAD question — Ymir plans first, then"
        " splits it across several agents that research in parallel, share"
        " findings, and synthesize one sourced answer. Say 'deep dive on"
        " <topic>' or 'orchestrate <question>'. Narrow questions run as a"
        " single agent."
    )
    timeout = 900.0

    def catalog_entries(self) -> list[dict]:
        # Per-intent descriptions so the router can discriminate (showplan is
        # a cheap local lookup, not a research run — it must never be routed
        # to as a way of starting one).
        #
        # `deepdive` and `swarm` used to be advertised with the SAME line as
        # `orchestrate`, which gave the model three spellings of one answer and
        # nothing to tell them apart. Only `orchestrate` is offered now; both
        # stay in `intents` and stay dispatchable.
        return [
            {"intent": "orchestrate", "description": self.description},
            {"intent": "showplan", "description":
                "Show the plan Ymir formed for the last research run. Its"
                " steps, anything it held back for your approval, any"
                " assumption it made. Instant, no research."},
        ]

    # ------------------------------------------------------------------ route

    @staticmethod
    def _wants_plan(msg: Message, params: dict) -> bool:
        """The dispatcher doesn't pass the routed intent, so infer it."""
        hint = str((params or {}).get("intent") or (params or {}).get("action") or "")
        if hint == "showplan":
            return True
        if hint in ("orchestrate", "deepdive", "swarm"):
            return False
        text = (msg.text or "").strip()
        return bool(_SHOWPLAN.search(text)) and len(text.split()) <= 10

    async def handle(self, msg: Message, params: dict, ctx: Context) -> Reply:
        if self._wants_plan(msg, params):
            return self._show_plan(msg)

        goal = (params.get("goal") or "").strip() if params else ""
        if not goal:
            goal = _STRIP.sub("", msg.text or "").strip()
        if not goal or len(goal) < 6:
            return Reply(text=(
                "Give me a broad question. Like “deep dive on the best budget"
                " EV in 2026” or “orchestrate: how should I price my reselling"
                " inventory.”"
            ))

        if not ctx.brain.cc:
            # No tool-loop backend → a single plain answer is the best we can do.
            try:
                out = await ctx.brain.chat(goal, max_tokens=1500)
            except Exception:  # noqa: BLE001
                out = ""
            return Reply(text=out or "Couldn't research that right now.")

        orch = Orchestrator(ctx.brain)
        notes = {"n": 0}

        async def progress(note: str) -> None:
            # At most two heads-ups so a multi-minute run isn't silent: the
            # plan itself, and one status line. Never more — this is iMessage.
            if notes["n"] >= 2 or not msg.chat_id:
                return
            notes["n"] += 1
            text = note[len("PLAN\n"):] if note.startswith("PLAN\n") else note
            head = "🧭 Plan — I'll:\n" if note.startswith("PLAN\n") else "🧭 "
            tail = "" if note.startswith("PLAN\n") or "\n" in note else "…"
            try:
                await ctx.notify(msg.chat_id, Reply(text=f"{head}{text}{tail}"))
            except Exception:  # noqa: BLE001
                pass

        try:
            result = await orch.run(goal, owner=msg.chat_id, on_progress=progress,
                                    ask_owner=self._asker(msg, ctx))
        except Exception as e:  # noqa: BLE001
            _log.warning("orchestrate failed: %s", e)
            return Reply(text="That research run failed. Try again in a minute.")

        answer = (result.get("answer") or "").strip()
        if not answer:
            return Reply(text="Couldn't pull that research together. Try a narrower question.")

        mode = result.get("mode")
        if mode in ("orchestrated", "single-fallback"):
            n = len(result.get("subtasks") or [])
            footer = f"\n\nsynthesized from {n} research agents"
            if result.get("rounds", 1) > 1:
                footer += " (+ a gap-fill pass)"
            answer += footer
        elif mode in ("planned", "planned-partial"):
            n = len(result.get("plan") or [])
            answer += f"\n\nworked a {n}-step plan (say “show the plan” to see it)"
        # Last line, and only when there is something to say. A research answer
        # that nobody checked reads exactly like one that passed its check, so
        # the difference has to be stated rather than implied. Silent on a
        # clean pass, an accepted rewrite, or a check that is switched off.
        caveat = qualification(result.get("verification") or "")
        if caveat:
            answer += f"\n\n{caveat}"
        return Reply(text=answer)

    # ------------------------------------------------------------- plan view

    @staticmethod
    def _show_plan(msg: Message) -> Reply:
        rows = planner.recent(msg.chat_id or "", limit=1) or planner.recent(limit=1)
        if not rows:
            return Reply(text="No plan on record yet. I haven't run a"
                              " multi-step or research job this session.")
        return Reply(text=planner.render(rows[0]))

    # --------------------------------------------------------------- clarify

    def _asker(self, msg: Message, ctx: Context):
        """Build the bounded ask-the-owner hook for this chat.

        Returns None when there is no chat to ask in (a scheduled/headless
        run), in which case the orchestrator proceeds on its stated assumption
        immediately — a background job must never sit waiting on a human.
        """
        if not msg.chat_id or not ctx.memory:
            return None

        async def ask_owner(question: str, assumption: str, timeout: float) -> str:
            try:
                seen = self._snapshot(ctx, msg.chat_id)
                await ctx.notify(msg.chat_id, Reply(text=(
                    f"❓ Quick check before I start: {question}\n\n"
                    f"Reply with just the answer in the next {int(timeout)}s."
                    f" If you're busy I'll go with: {assumption}. The result"
                    " will say what I assumed, so you can correct me after."
                )))
            except Exception as e:  # noqa: BLE001 — asking must never fail a run
                _log.warning("clarify question not delivered (%s)", e)
                return ""
            deadline = time.monotonic() + max(0.0, timeout)
            while time.monotonic() < deadline:
                await asyncio.sleep(min(_POLL_S, max(0.1, deadline - time.monotonic())))
                reply = self._new_user_text(ctx, msg.chat_id, seen)
                if reply:
                    _log.info("clarify answered in-window")
                    return reply
            _log.info("clarify unanswered — proceeding on the stated assumption")
            return ""

        return ask_owner

    # The dispatcher writes every inbound message to memory BEFORE routing it,
    # so the conversation log is a reliable read-only view of "did he reply?"
    # without touching the router. Best-effort: any DB hiccup just means the
    # assumption path is taken, which is the safe outcome anyway.

    @staticmethod
    def _snapshot(ctx: Context, chat_id: str) -> set:
        try:
            return {(m.get("role"), str(m.get("content"))[:400])
                    for m in ctx.memory.history(chat_id, limit=12)}
        except Exception:  # noqa: BLE001
            return set()

    @staticmethod
    def _new_user_text(ctx: Context, chat_id: str, seen: set) -> str:
        try:
            rows = ctx.memory.history(chat_id, limit=12)
        except Exception:  # noqa: BLE001
            return ""
        for m in reversed(rows):
            key = (m.get("role"), str(m.get("content"))[:400])
            if m.get("role") == "user" and key not in seen:
                return str(m.get("content") or "").strip()[:400]
        return ""
