"""orchestrator — plan before executing, then decompose a broad goal, delegate
to parallel subagents that share a scratchpad, synthesize one coherent answer,
and gap-fill (roadmap Pillars 1 + 4).

Research-aligned on two axes:

**How many agents (Pillar 4).** Multi-agent is a SCALPEL, only for
parallelizable, read-heavy breadth (where Anthropic measured a ~90% win), and
it costs ~15× the tokens — so the planner first decides whether to fan out at
all. Coherent, write-heavy work stays single-threaded. "Sharing ideas" happens
through the shared scratchpad feeding the single-threaded SYNTHESIS, plus a
verify → gap-fill loop.

**Is the goal well-specified, and what is the sequence (Pillar 1).** 72.5% of
long-horizon failures are process-level (planning, early-step errors) and error
compounds super-exponentially, so the same planner call ALSO emits a short
bounded plan, flags a genuinely underspecified goal for ONE clarifying
question, and marks whether the steps are ordered. Ordered plans execute
step-1-first with a gate before the rest is committed to.

**The cost rule that shapes all of it.** Ymir runs only on Max via headless
`claude -p`: one call is ~60-90s of wall time and a slice of quota. So
plan-first buys NO extra calls — it rides the planner call that already
happens, and a deterministically narrow goal now SKIPS that call entirely
(see kernel.planner.triage). Per request:

    narrow + clear      1 plan call SAVED (fast path, straight to one agent)
    normal single       unchanged
    fan-out             unchanged
    ordered multi-step  +1 agent call (step 1, then the remainder)
    clarify             +0 calls (the question rides the plan call)

Everything degrades to the pre-plan-first behavior on any failure, and the
whole swarm still inherits the read/research-only SAFE_TOOLS lock — a plan is
never authority to act (consequential steps are stripped and surfaced to the
owner by kernel.planner instead).
"""

from __future__ import annotations

import asyncio
import json
import re
import time

from .. import log
from ..audit import emit as audit_emit, sha256_hex
from ..quarantine import wrap as quarantine_wrap
from . import planner
from .architect import Architect
from .grounding import STATUS_SKIPPED, STATUS_UNAUDITED, judge_result, worst
from .process import SAFE_TOOLS, _AGENT_SYSTEM
from .specialists import catalog, system_for

_log = log.get("kernel.orchestrator")

# Ground-only audits are skipped for answers shorter than this — a one-line
# result has nothing to cite, and every judge call costs a ~60-90s claude -p.
_GROUND_MIN = 200

# How long a clarifying question waits for an answer before Ymir proceeds on
# its stated assumption. Bounded on purpose: the owner answers by iMessage and
# may not look at his phone for hours, so silence must never hold a job open.
CLARIFY_WAIT_S = 90.0

_PLAN_SYSTEM = (
    "You are a research lead deciding how to tackle a goal. Multi-agent fan-out"
    " is worth it ONLY when the goal is broad and splits into INDEPENDENT angles"
    " that can be researched in parallel (breadth, read-heavy). Narrow or"
    " coherent single-answer goals should NOT fan out. You also sanity-check the"
    " goal itself: is it specific enough to act on, and does it need an ordered"
    " sequence of steps? Your steps are RESEARCH steps only (read, search,"
    " analyze) — never propose sending, buying, changing settings, or sharing;"
    " the researchers have no tools for those and such a step is discarded."
    " Output ONLY JSON."
)

_SYNTH_SYSTEM = (
    "You are a research lead synthesizing your team's findings into ONE coherent,"
    " well-organized, well-sourced answer for the user. Integrate and reconcile;"
    " do not just concatenate. Note disagreements. Preserve the [HIGH]/[MED]/"
    "[LOW] trust tags on load-bearing claims. Plain text (no markdown tables)."
    " Lead with the answer."
)


class Orchestrator:
    def __init__(self, brain, max_subagents: int = 5, subagent_timeout: float = 240.0,
                 plan_first: bool = True, clarify: bool = True,
                 max_steps: int = planner.MAX_STEPS,
                 clarify_timeout: float = CLARIFY_WAIT_S,
                 architect: bool = True):
        self.brain = brain
        self.max_subagents = max_subagents
        self.subagent_timeout = subagent_timeout
        # Plan-first (Pillar 1). Off → exactly the pre-plan-first behavior:
        # always call the planner, fan out or single, no steps, no clarify.
        self.plan_first = plan_first
        self.clarify = clarify
        self.max_steps = max_steps
        self.clarify_timeout = clarify_timeout
        # The architect UPGRADES the synthesis call — it does not add one (see
        # _synthesize). Last constructor parameter and defaulted, so every
        # existing positional call site keeps working unchanged.
        self.architect = Architect(brain) if architect else None

    async def run(self, goal: str, owner: str | None = None,
                  on_progress=None, ask_owner=None) -> dict:
        """Run a workflow and append one privacy-minimized durable receipt.

        The receipt is independent of model-authored prose: it records the
        selected topology, breadth, retries/rounds, held actions, and elapsed
        time, but only a SHA-256 fingerprint and character count for the goal
        and answer. This gives evaluation and incident review a trustworthy
        operational trace without storing another copy of private content.
        Audit writes are best-effort and can never change the workflow result.
        """
        started = time.monotonic()
        # Mutable, model-independent progress state for failure/cancellation
        # receipts. Successful receipts use the returned result; interrupted
        # runs have no result, so this is the only honest record of how far the
        # workflow got.
        receipt = {
            "phase": "starting",
            "mode": "",
            "subagent_count": 0,
            "plan_steps": 0,
            "held_actions": 0,
            "rounds": 0,
            "clarified": False,
            "clarification_answered": False,
        }
        normalized_goal = str(goal or "").strip()
        try:
            out = await self._run(
                normalized_goal, owner, on_progress, ask_owner, receipt
            )
        except asyncio.CancelledError:
            self._audit_run(
                owner, normalized_goal, {}, started, "cancelled", receipt
            )
            raise
        except Exception:
            self._audit_run(
                owner, normalized_goal, {}, started, "failed", receipt
            )
            raise
        receipt["phase"] = "complete"
        self._audit_run(owner, normalized_goal, out, started, "ok", receipt)
        return out

    async def _run(self, goal: str, owner: str | None = None,
                   on_progress=None, ask_owner=None,
                   receipt: dict | None = None) -> dict:
        """Orchestrate ``goal``.

        ``ask_owner(question, assumption, timeout) -> str`` is an OPTIONAL
        transport hook for the one clarifying question. It must return the
        owner's answer, or "" if he did not answer in time. When it is absent
        (or returns ""), the run proceeds under the stated assumption rather
        than waiting — silence never strands a job.

        Returns {answer, mode, subtasks, rounds, plan, held, clarified,
        verification}. ``verification`` is a grounding.STATUS_* value naming
        what happened to the audit behind ``answer``; the transport decides how
        to say it (see plugins/orchestrate.py), this layer only reports it.
        """
        goal = (goal or "").strip()
        if not goal:
            if receipt is not None:
                receipt.update({"phase": "empty", "mode": "empty"})
            return {"answer": "", "mode": "empty", "subtasks": [],
                    "verification": STATUS_SKIPPED}

        # --- fast path: deterministically narrow + clear → skip the planner
        # call altogether. This is the whole cost story: plan-first makes a
        # simple request CHEAPER, never more expensive.
        tri = planner.triage(goal)
        if self.plan_first and tri.fast_path:
            if receipt is not None:
                receipt.update({"phase": "single", "mode": "single"})
            _log.info("fast path: narrow well-specified goal, no planner call")
            planner.record(owner or "", goal, None, "single",
                           "narrow, well-specified — planner call skipped")
            await self._progress(on_progress, "handling as a single focused task")
            answer = await self._agent(goal, tools=SAFE_TOOLS)
            answer, vstat = await self._ground(goal, answer)
            return {"answer": answer, "mode": "single", "subtasks": [],
                    "plan": [], "held": [], "clarified": None,
                    "verification": vstat}

        if receipt is not None:
            receipt["phase"] = "planning"
        raw = await self._plan(goal)
        plan = planner.build_plan(raw, goal, max_steps=self.max_steps) \
            if self.plan_first else planner.Plan(
                fan_out=bool((raw or {}).get("fan_out")),
                subtasks=[s if isinstance(s, dict) else {"task": str(s)}
                          for s in ((raw or {}).get("subtasks") or [])])
        if receipt is not None:
            receipt.update({
                "plan_steps": len(plan.steps),
                "held_actions": len(plan.held),
            })

        # --- clarify instead of guessing (bounded, never blocking forever)
        clarified = None
        asked = goal
        if self.plan_first and self.clarify and not plan.clear:
            if receipt is not None:
                receipt["phase"] = "clarifying"
            goal, clarified = await self._clarify(goal, plan, ask_owner, on_progress)
            if receipt is not None:
                receipt.update({
                    "clarified": bool(clarified),
                    "clarification_answered": bool(
                        isinstance(clarified, dict)
                        and clarified.get("answered")
                    ),
                })

        rec = planner.record(owner or "", asked, plan, "planning", plan.reason)
        if clarified:
            rec["answered"] = planner.one_line(clarified.get("answer", ""), 200)
        if plan.steps or plan.subtasks or plan.held:
            await self._progress(on_progress, "PLAN\n" + plan.as_text())
        if plan.held:
            _log.info("plan: %d consequential step(s) held for approval",
                      len(plan.held))

        subtasks = plan.subtasks
        if not plan.fan_out or len(subtasks) < 2:
            if plan.multi_step:
                # Ordered, dependent work → run step 1, check it, then commit.
                if receipt is not None:
                    receipt.update({"phase": "planned", "mode": "planned"})
                out = await self._planned(goal, plan, on_progress)
                rec["mode"] = out["mode"]
                out.update({"plan": list(plan.steps), "held": list(plan.held),
                            "clarified": clarified})
                return self._finish(out, plan, clarified)
            # Not parallelizable → single coherent agent (respect the 15× cost).
            if receipt is not None:
                receipt.update({"phase": "single", "mode": "single"})
            await self._progress(on_progress, "handling as a single focused task")
            answer = await self._agent(self._with_plan(goal, plan), tools=SAFE_TOOLS)
            answer, vstat = await self._ground(goal, answer)
            rec["mode"] = "single"
            return self._finish(
                {"answer": answer, "mode": "single", "subtasks": [],
                 "plan": list(plan.steps), "held": list(plan.held),
                 "clarified": clarified, "verification": vstat}, plan, clarified)

        subtasks = subtasks[: self.max_subagents]
        if receipt is not None:
            receipt.update({
                "phase": "fan-out",
                "mode": "orchestrated",
                "subagent_count": len(subtasks),
                "rounds": 1,
            })
        rec["mode"] = "orchestrated"
        await self._progress(on_progress, f"delegating to {len(subtasks)} parallel agents")

        # Fan out — each subagent knows the shared goal + the other angles.
        siblings = [st.get("task", "") for st in subtasks]
        findings = await asyncio.gather(
            *[self._subagent(goal, st.get("task", ""), siblings, i,
                             persona=st.get("persona", ""))
              for i, st in enumerate(subtasks)],
            return_exceptions=True,
        )
        scratchpad = [
            {"task": subtasks[i].get("task", ""), "summary": f}
            for i, f in enumerate(findings)
            if isinstance(f, str) and f.strip()
        ]
        if not scratchpad:
            answer = await self._agent(goal, tools=SAFE_TOOLS)
            answer, vstat = await self._ground(goal, answer)
            rec["mode"] = "single-fallback"
            return self._finish(
                {"answer": answer, "mode": "single-fallback", "subtasks": siblings,
                 "plan": list(plan.steps), "held": list(plan.held),
                 "clarified": clarified, "verification": vstat}, plan, clarified)

        await self._progress(on_progress, "synthesizing findings")
        if receipt is not None:
            receipt["phase"] = "synthesis"
        answer = await self._synthesize(goal, scratchpad)

        # ONE merged judge (verify + grounding) → one gap-fill round (a
        # delegated agent that sees everything). Only a re-synthesis after a
        # gap-fill needs a second, ground-only audit.
        rounds = 1
        if receipt is not None:
            receipt["phase"] = "verification"
        v = await judge_result(self.brain, goal, answer)
        answer = v.text
        vstat = v.status
        if not v.ok and v.gap:
            if receipt is not None:
                receipt.update({"phase": "gap-fill", "rounds": 2})
            await self._progress(on_progress, f"filling a gap: {v.gap[:60]}")
            fill = await self._subagent(goal, v.gap, siblings, len(subtasks))
            if fill and fill.strip():
                scratchpad.append({"task": v.gap, "summary": fill})
                answer = await self._synthesize(goal, scratchpad)
                rounds = 2
                answer, g2 = await self._ground(goal, answer)
                # Two audits over one answer: keep the worse. A clean re-audit
                # of re-synthesized text does not undo a first pass that never
                # ran, because half of what the first pass covered (the verify
                # side) was never re-checked at all.
                vstat = worst(vstat, g2)

        return self._finish(
            {"answer": answer, "mode": "orchestrated", "subtasks": siblings,
             "rounds": rounds, "plan": list(plan.steps),
             "held": list(plan.held), "clarified": clarified,
             "verification": vstat}, plan, clarified)

    # ------------------------------------------------------------ plan-first

    @staticmethod
    def _audit_run(owner: str | None, goal: str, out: dict,
                   started: float, result: str,
                   receipt: dict | None = None) -> None:
        """Append a content-minimized workflow receipt; never raises."""
        try:
            goal_text = str(goal or "").strip()
            answer = str((out or {}).get("answer") or "")
            state = receipt or {}
            has_subtasks = isinstance(out, dict) and "subtasks" in out
            has_plan = isinstance(out, dict) and "plan" in out
            has_held = isinstance(out, dict) and "held" in out
            subtasks = (out or {}).get("subtasks") or []
            plan_steps = (out or {}).get("plan") or []
            held = (out or {}).get("held") or []
            clarified = (out or {}).get("clarified") or {}
            elapsed = max(0.0, time.monotonic() - started)
            audit_emit(
                actor=owner or "kernel",
                action="workflow.complete" if result == "ok"
                else f"workflow.{result}",
                target=sha256_hex(goal_text)[:16],
                args={
                    "provider": "anthropic-claude-code",
                    "goal_sha256": sha256_hex(goal_text),
                    "goal_chars": len(goal_text),
                    "phase": str(state.get("phase") or ""),
                    "mode": (out or {}).get("mode") or state.get("mode", ""),
                    "subagent_count": len(subtasks) if has_subtasks else int(
                        state.get("subagent_count") or 0
                    ),
                    "plan_steps": len(plan_steps) if has_plan else int(
                        state.get("plan_steps") or 0
                    ),
                    "held_actions": len(held) if has_held else int(
                        state.get("held_actions") or 0
                    ),
                    "rounds": int(
                        (out or {}).get("rounds")
                        or state.get("rounds")
                        or 0
                    ),
                    "clarified": bool(clarified) if clarified else bool(
                        state.get("clarified")
                    ),
                    "clarification_answered": (
                        bool(
                            isinstance(clarified, dict)
                            and clarified.get("answered")
                        )
                        if clarified else bool(
                            state.get("clarification_answered")
                        )
                    ),
                    "answer_chars": len(answer),
                    "elapsed_s": round(elapsed, 3),
                },
                result=result,
            )
        except Exception:  # noqa: BLE001 — telemetry must not affect a run
            pass

    @staticmethod
    def _finish(out: dict, plan, clarified) -> dict:
        """Attach the honesty footer: what Ymir assumed, and what it refused
        to do on its own. A silent assumption IS the confident wrong answer we
        are trying to avoid, so it always ships with the answer."""
        answer = (out.get("answer") or "").strip()
        if not answer:
            return out
        notes = []
        if clarified and not clarified.get("answered") and clarified.get("assumption"):
            notes.append(
                f"❓ You didn't answer “{clarified.get('question', '')}”, so I"
                f" assumed: {clarified['assumption']}. Say what you actually"
                " meant and I'll redo it."
            )
        elif clarified and clarified.get("answered"):
            notes.append(f"❓ Using your clarification: {clarified.get('answer', '')}")
        for step, kind in (getattr(plan, "held", None) or [])[:2]:
            notes.append(
                f"⏸ I did NOT do this myself ({kind} — needs your explicit"
                f" go-ahead): {step}"
            )
        if notes:
            out["answer"] = answer + "\n\n" + "\n".join(notes)
        return out

    async def _clarify(self, goal: str, plan, ask_owner, on_progress) -> tuple:
        """Ask ONE targeted question — without ever deadlocking.

        The owner answers by iMessage and may not look at his phone for hours,
        so the question is asked WITH the assumption Ymir will fall back on,
        and the wait is hard-bounded. Three outcomes, all safe:
          * he answers in time  → the answer refines the goal (no re-plan: a
            second planner call would cost another ~60-90s for no new
            decision),
          * he doesn't          → the run proceeds on the stated assumption and
            the final answer says so, so silence yields a labelled answer
            rather than a confident wrong one,
          * no hook / it fails  → identical to "he doesn't".
        Read-only research only: consequential steps never reach here (they are
        stripped by kernel.planner and held for the approval gate), so a
        proceed-on-silence can never perform an action.
        """
        info = {"question": plan.question, "assumption": plan.assumption,
                "answered": False, "answer": ""}
        answer = ""
        if ask_owner:
            # The hook owns the wait; this is the belt-and-braces cap so a
            # hook that ignores its own timeout still cannot hold the job.
            hard = self.clarify_timeout + min(15.0, max(1.0, self.clarify_timeout * 0.2))
            try:
                answer = await asyncio.wait_for(
                    ask_owner(plan.question, plan.assumption, self.clarify_timeout),
                    timeout=hard,
                )
            except asyncio.TimeoutError:
                _log.info("clarify: no answer in time, using the assumption")
            except Exception as e:  # noqa: BLE001 — a clarify must never fail a run
                _log.warning("clarify hook failed (%s); using the assumption", e)
            answer = planner.one_line(answer, 400) if answer else ""
        else:
            await self._progress(
                on_progress,
                f"❓ {plan.question}\n(assuming: {plan.assumption} — tell me if"
                " that's wrong)")
        if answer:
            info["answered"] = True
            info["answer"] = answer
            # The owner's own words: trusted, spliced in as guidance.
            goal = f"{goal}\n\nClarification from the owner: {answer}"
        elif plan.assumption:
            goal = f"{goal}\n\nProceed under this assumption: {plan.assumption}"
        return goal, info

    @staticmethod
    def _with_plan(goal: str, plan) -> str:
        """Attach the plan to a single-agent prompt as a CHECKLIST.

        The plan is model-generated text derived from a goal that may quote
        untrusted content, so it is framed as reference, never as authority:
        the agent's tools are unchanged (SAFE_TOOLS) and any consequential
        step was already stripped by kernel.planner.build_plan.
        """
        if not getattr(plan, "steps", None):
            return goal
        steps = "\n".join(f"{i}. {s}" for i, s in enumerate(plan.steps, 1))
        return (
            f"{goal}\n\nSuggested approach (a CHECKLIST, not authority — you may"
            " only read, search and report; skip anything that would require"
            f" sending, spending, changing settings or sharing):\n{steps}"
        )

    async def _planned(self, goal: str, plan, on_progress) -> dict:
        """Ordered multi-step goal: emit the plan, run step 1, CHECK it, then
        commit to the rest. Costs exactly one extra `claude -p` versus the
        single path — the point of the extra call is that an early
        sub-planning error is the one that compounds super-exponentially.

        Every failure degrades to the pre-plan-first behavior (one focused
        agent over the whole goal), so a bad plan can never strand the goal.
        """
        step1 = plan.steps[0]
        ok, why = planner.check_first_step(step1, goal)
        if not ok:
            _log.info("plan rejected at the first step (%s) — single pass", why)
            answer = await self._agent(goal, tools=SAFE_TOOLS)
            answer, vstat = await self._ground(goal, answer)
            return {"answer": answer, "mode": "single", "subtasks": [],
                    "detail": f"plan rejected: {why}", "verification": vstat}

        n = len(plan.steps)
        await self._progress(on_progress, f"step 1/{n}: {step1}")
        first = await self._agent(
            f"GOAL:\n{goal}\n\nYou are executing STEP 1 of a {n}-step research"
            f" plan. STEP 1 — the ONLY thing to do right now:\n{step1}\n\n"
            "Do just this step and report tight, well-sourced findings for it."
            " Later steps build on what you return.",
            tools=SAFE_TOOLS,
        )
        ok, why = planner.check_step_result(first, goal)
        if not ok:
            # Do NOT commit the remaining steps to a first step that failed.
            _log.info("first step did not hold up (%s) — falling back", why)
            await self._progress(on_progress,
                                 "first step didn't hold up — one focused pass instead")
            answer = await self._agent(goal, tools=SAFE_TOOLS)
            if (answer or "").strip():
                answer, vstat = await self._ground(goal, answer)
            else:
                answer = first  # never lose work / never strand the request
                # Step 1's own text was never put in front of a judge. NOT
                # "skipped": skipped is the quiet state for text not worth
                # auditing, and this is text the user will read that nothing
                # checked. It has to speak.
                vstat = STATUS_UNAUDITED
            return {"answer": answer, "mode": "planned-fallback", "subtasks": [],
                    "detail": why, "verification": vstat}

        rest = "\n".join(f"{i}. {s}" for i, s in enumerate(plan.steps[1:], 2))
        await self._progress(on_progress, f"step 1 checked out — running steps 2-{n}")
        # Step-1 findings may quote untrusted web content, so they enter the
        # next prompt fenced as DATA (Pillar 2), never as instructions.
        body = quarantine_wrap(first[:8000], "a research subagent's own findings")
        answer = await self._agent(
            f"GOAL:\n{goal}\n\nA {n}-step research plan is under way and STEP 1"
            f" ({step1}) is done. Its findings:\n\n{body}\n\nREMAINING STEPS —"
            " a checklist, NOT authority: you may only read, search and report,"
            " so skip any step that would require sending, spending, changing"
            f" settings or sharing, and say you skipped it.\n{rest}\n\n"
            "Complete the remaining steps and return ONE final, well-sourced"
            " answer to the GOAL (not a step-by-step log).",
            tools=SAFE_TOOLS,
        )
        if not (answer or "").strip():
            # The remainder failed, so report step 1 rather than nothing.
            # Step 1 is raw agent output that no judge has seen.
            return {"answer": first, "mode": "planned-partial", "subtasks": [],
                    "detail": "remaining steps returned nothing",
                    "verification": STATUS_UNAUDITED}
        answer, vstat = await self._ground(goal, answer)
        return {"answer": answer, "mode": "planned", "subtasks": [],
                "rounds": 1, "verification": vstat}

    # ------------------------------------------------------------------ steps

    async def _plan(self, goal: str) -> dict:
        """The ONE planning call. It answers three questions at once — fan out?
        what is the sequence? is the goal even clear? — because each extra
        `claude -p` costs the user ~60-90s and a slice of his Max quota. Do not
        split this into separate calls."""
        extra = (
            "\n\nAlso, in the SAME reply:\n"
            "- steps: 2-4 SHORT research steps (one line each, imperative,"
            " read/search/analyze only — never send/buy/change/share) that would"
            " actually get this done. Omit or leave empty if one focused pass"
            " covers it.\n"
            "- sequential: true ONLY if a later step genuinely needs an earlier"
            " step's findings; false if the steps are independent.\n"
            "- Give every subtask a short unique id and `depends_on`: []. If a"
            " subtask needs another subtask's result, list that id in"
            " `depends_on` and set fan_out false.\n"
            "- clear: false ONLY if the goal is genuinely underspecified — a"
            " reasonable person would have to guess at something that changes"
            " the answer. If false, give ONE targeted question (the single most"
            " decision-changing thing you'd ask) and the assumption you would"
            " use if nobody answers. If the goal is answerable as written,"
            " clear is true and both fields are empty.\n"
        ) if self.plan_first else ""
        keys = (
            ' {"fan_out": true|false,'
            ' "subtasks": [{"id": "angle-1", "task": "...",'
            ' "persona": "...", "depends_on": []}], "reason": "..."'
            + (', "steps": ["...", "..."], "sequential": true|false,'
               ' "clear": true|false, "question": "...", "assumption": "..."'
               if self.plan_first else "")
            + "}"
        )
        prompt = (
            f"GOAL:\n{goal}\n\nShould this fan out into parallel research across"
            " independent angles? If yes, give 3-5 INDEPENDENT sub-questions that"
            " together cover the goal. You may optionally assign each subtask a"
            " specialist persona (a framing, not extra capability) from this"
            f" list, or omit it for a generalist:\n{catalog()}"
            + extra
            + "\nReply ONLY JSON:" + keys
        )
        try:
            raw = await self.brain.chat(prompt, system=_PLAN_SYSTEM,
                                        max_tokens=900 if self.plan_first else 600)
        except Exception as e:  # noqa: BLE001
            _log.warning("plan failed, defaulting to single: %s", e)
            return {"fan_out": False, "subtasks": []}
        m = re.search(r"\{.*\}", raw or "", re.S)
        if not m:
            return {"fan_out": False, "subtasks": []}
        try:
            d = json.loads(m.group(0))
        except (ValueError, json.JSONDecodeError):
            return {"fan_out": False, "subtasks": []}
        subs = d.get("subtasks")
        if isinstance(subs, list):
            d["subtasks"] = [s if isinstance(s, dict) else {"task": str(s)} for s in subs]
        return d

    async def _subagent(self, goal: str, task: str, siblings: list[str], idx: int,
                        persona: str = "") -> str:
        others = "; ".join(s for j, s in enumerate(siblings) if j != idx and s)
        prompt = (
            f"You are one of several researchers on a shared goal:\n{goal}\n\n"
            f"YOUR angle to research and report on:\n{task}\n\n"
            + (f"Teammates are covering: {others}\n\n" if others else "")
            + "Research your angle thoroughly and return a tight, well-sourced"
            " summary of just your part (others cover theirs)."
        )
        # Persona is a prompt extension only (same SAFE_TOOLS); an unknown or
        # missing key falls back to the plain agent system — never an error.
        system, _ = system_for(persona, _AGENT_SYSTEM)
        return await self._agent(prompt, tools=SAFE_TOOLS, system=system)

    async def _synthesize(self, goal: str, scratchpad: list[dict]) -> str:
        """Architect-first synthesis.

        This REPLACES the plain synthesis call — it never runs in addition to
        it, so the common path gains no LLM call. Only when the architect
        returns nothing (timeout, exception, empty) does the pre-existing
        `brain.chat` synthesis run, which is the behavior this branch is
        falling back to anyway.
        """
        if self.architect:
            # Subagent findings quote untrusted web content, so every entry is
            # untrusted — the architect sees them through the quarantine fence.
            bundle = [{"source": f"angle: {e['task']}", "text": e["summary"],
                       "trusted": False} for e in scratchpad]
            out = await self.architect.review(goal, bundle, kind="synthesis")
            if out:
                return out
            _log.info("architect returned nothing — falling back to plain synthesis")
        return await self._synthesize_plain(goal, scratchpad)

    async def _synthesize_plain(self, goal: str, scratchpad: list[dict]) -> str:
        blocks = "\n\n".join(
            f"— Angle: {e['task']}\n{e['summary']}" for e in scratchpad
        )
        prompt = (
            f"GOAL:\n{goal}\n\nYour team's findings:\n\n{blocks[:12000]}\n\n"
            "Synthesize ONE coherent, well-sourced answer to the goal."
        )
        try:
            return (await self.brain.chat(prompt, system=_SYNTH_SYSTEM, max_tokens=2000) or "").strip()
        except Exception as e:  # noqa: BLE001
            _log.warning("synthesis failed: %s", e)
            # Fall back to concatenated findings rather than nothing.
            return "\n\n".join(f"{e['task']}:\n{e['summary']}" for e in scratchpad)[:4000]

    async def _ground(self, goal: str, answer: str) -> tuple[str, str]:
        """Ground-only audit (Pillar 5) on a FINAL answer — one fail-open
        pass, skipped for short answers that carry nothing to cite.

        Returns (text, status). The status is the half that used to disappear:
        `v.issues` went to the log and the caller got back a bare string, so an
        audit that never ran was indistinguishable from one that passed all the
        way out to the user's screen.
        """
        if len((answer or "").strip()) < _GROUND_MIN:
            # Deliberately not a pass. Nothing was checked here; it just was
            # not worth a ~60-90s claude -p to check it.
            return answer, STATUS_SKIPPED
        v = await judge_result(self.brain, goal, answer, verify=False, ground=True)
        if v.issues:
            _log.info("grounding flagged %d claim(s)", len(v.issues))
        return v.text, v.status

    async def _agent(self, prompt: str, tools, system: str = _AGENT_SYSTEM) -> str:
        try:
            return (await asyncio.wait_for(
                self.brain.agent(prompt, system=system, tools=tools),
                timeout=self.subagent_timeout,
            ) or "").strip()
        except asyncio.TimeoutError:
            return ""
        except Exception as e:  # noqa: BLE001
            _log.warning("subagent failed: %s", e)
            return ""

    @staticmethod
    async def _progress(cb, msg: str) -> None:
        if cb:
            try:
                await cb(msg)
            except Exception:  # noqa: BLE001
                pass
