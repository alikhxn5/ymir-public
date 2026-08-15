"""Plan-before-execute: triage, plan-first execution, clarify, dry-run preview.

Roadmap Pillar 1 ("plan-first for multi-step goals", "a deliberately-
underspecified goal triggers a clarify/plan step instead of a confident wrong
answer") and Pillar 2 ("Plan Mode / dry-run gate ... Ymir states the action and
waits for your explicit yes").

Deterministic and OFFLINE — every `claude -p` is a scripted fake, so no test
spends the owner's Max quota. The call-count assertions are the point of
several tests: the cost budget for plan-first is ZERO extra LLM calls on a
simple request.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_planfirst -v
"""

from __future__ import annotations

import asyncio
import unittest

from ymir.events import Message, Reply
from ymir.kernel import planner
from ymir.kernel.orchestrator import Orchestrator
from ymir.kernel.process import SAFE_TOOLS
from ymir.plugins.orchestrate import OrchestratePlugin


# --------------------------------------------------------------------- fakes

class ScriptBrain:
    """Records every call so tests can assert on cost and on prompt content."""

    cc = True

    def __init__(self, plan_json: str = '{"fan_out": false}',
                 agent_results=None, judge_ok: bool = True):
        self.plan_json = plan_json
        self.agent_results = list(agent_results or [])
        self.judge_ok = judge_ok
        self.plan_calls = 0
        self.synth_calls = 0
        self.judge_calls = 0
        self.agent_calls = 0
        self.agent_prompts: list = []
        self.agent_tools: list = []

    @property
    def llm_calls(self) -> int:
        """Every ~60-90s `claude -p` this run would have cost."""
        return self.plan_calls + self.synth_calls + self.judge_calls + self.agent_calls

    async def chat(self, prompt, system="", max_tokens=1000, history=None, chat_id=None):
        if "research lead deciding" in system:
            self.plan_calls += 1
            return self.plan_json
        if "synthesizing your team" in system:
            self.synth_calls += 1
            return "SYNTHESIS"
        return "{}"

    async def judge(self, prompt, system="", max_tokens=1000, chat_id=None):
        self.judge_calls += 1
        return '{"ok": true, "gap": ""}' if self.judge_ok else '{"ok": false, "gap": "a gap"}'

    async def agent(self, prompt, system="", tools=None, chat_id=None):
        self.agent_calls += 1
        self.agent_prompts.append(prompt)
        self.agent_tools.append(tools)
        if self.agent_results:
            return self.agent_results.pop(0)
        return f"finding{self.agent_calls}"


class FakeMemory:
    """Conversation log — the same surface the dispatcher writes to."""

    def __init__(self):
        self.rows: list = []

    def add(self, chat_id, role, content, source="", meta=None):
        self.rows.append({"chat_id": chat_id, "role": role, "content": content})

    def history(self, chat_id, limit=24):
        return [{"role": r["role"], "content": r["content"]}
                for r in self.rows if r["chat_id"] == chat_id][-limit:]


class FakeApprovals:
    def __init__(self, grant: bool = True, raises: bool = False):
        self.grant = grant
        self.raises = raises
        self.asked: list = []
        self.last_id = "test"

    async def ask(self, chat_id, prompt, notify, timeout=120.0, actor="plugin"):
        if self.raises:
            raise RuntimeError("gate exploded")
        self.asked.append(prompt)
        return self.grant


def _ctx(memory=None, notify=None, brain=None, approvals=None):
    """Minimal duck-typed Context (the plugin only touches these fields)."""
    from ymir.plugins.base import Context

    async def _noop(chat_id, reply):
        return None

    return Context(config=None, brain=brain, memory=memory or FakeMemory(),
                   tasks=None, notify=notify or _noop, approvals=approvals)


def _msg(text: str, chat_id: str = "chat1") -> Message:
    return Message(chat_id=chat_id, text=text, source="imessage")


# ----------------------------------------------------------- triage / cost

class TriageTest(unittest.TestCase):
    def test_narrow_lookup_is_fast_path(self):
        for g in ("who won the 2026 super bowl",
                  "what is the boiling point of water",
                  "what's the current bitcoin price"):
            self.assertTrue(planner.triage(g).fast_path, g)

    def test_broad_goal_is_not_fast_path(self):
        for g in ("deep dive on the best budget EV in 2026",
                  "compare the top 3 GPUs for training",
                  "how should I price my reselling inventory"):
            self.assertFalse(planner.triage(g).fast_path, g)

    def test_multi_step_and_vague_and_consequential_leave_the_fast_path(self):
        self.assertTrue(planner.triage("find the harness then compare it").multi_step)
        self.assertTrue(planner.triage("find the harness then compare it").ordered)
        independent = planner.triage(
            "research safety; survey interoperability"
        )
        self.assertTrue(independent.multi_step)
        self.assertFalse(independent.ordered)
        self.assertTrue(planner.triage("fix it").unclear)
        self.assertFalse(planner.triage("fix it").fast_path)
        self.assertEqual(planner.triage("email the summary to Jane").consequence, "send")
        self.assertFalse(planner.triage("email the summary to Jane").fast_path)

    def test_triage_never_raises(self):
        for junk in (None, "", "?" * 500, "\x00\x01", "a" * 5000):
            planner.triage(junk)  # must not raise


class CostBudgetTest(unittest.TestCase):
    """The constraint that shapes the whole design: plan-first must not make
    the common case slower or more expensive."""

    def test_simple_request_adds_zero_extra_llm_calls(self):
        brain = ScriptBrain()
        result = asyncio.run(Orchestrator(brain).run("who won the 2026 super bowl"))
        self.assertEqual(result["mode"], "single")
        self.assertEqual(brain.plan_calls, 0)     # planner call SKIPPED
        self.assertEqual(brain.agent_calls, 1)    # one focused agent
        self.assertEqual(brain.llm_calls, 1)      # …and nothing else
        self.assertEqual(result["answer"], "finding1")

    def test_simple_request_is_cheaper_than_before_plan_first(self):
        """plan_first=False reproduces the old path; plan-first must not cost
        MORE than it on the same goal."""
        goal = "who won the 2026 super bowl"
        old = ScriptBrain()
        asyncio.run(Orchestrator(old, plan_first=False).run(goal))
        new = ScriptBrain()
        asyncio.run(Orchestrator(new, plan_first=True).run(goal))
        self.assertEqual(old.llm_calls, 2)        # plan + agent (old behavior)
        self.assertEqual(new.llm_calls, 1)        # agent only
        self.assertLess(new.llm_calls, old.llm_calls)

    def test_non_narrow_single_goal_still_costs_exactly_one_plan_call(self):
        brain = ScriptBrain('{"fan_out": false, "clear": true}')
        asyncio.run(Orchestrator(brain).run("how should I price my reselling inventory"))
        self.assertEqual(brain.plan_calls, 1)     # unchanged from before
        self.assertEqual(brain.agent_calls, 1)

    def test_clarify_costs_no_extra_llm_call(self):
        """The question rides the planner call that already happened."""
        plan = ('{"fan_out": false, "clear": false, "question": "Which car?",'
                ' "assumption": "the S14"}')
        brain = ScriptBrain(plan)
        asyncio.run(Orchestrator(brain).run("how should I price my reselling inventory"))
        self.assertEqual(brain.plan_calls, 1)
        self.assertEqual(brain.agent_calls, 1)

    def test_fan_out_economics_unchanged(self):
        plan = ('{"fan_out": true, "subtasks": [{"task":"a"},{"task":"b"},'
                '{"task":"c"}]}')
        brain = ScriptBrain(plan)
        result = asyncio.run(Orchestrator(brain).run("a broad question with angles"))
        self.assertEqual(result["mode"], "orchestrated")
        self.assertEqual(brain.plan_calls, 1)
        self.assertEqual(brain.agent_calls, 3)
        self.assertEqual(brain.synth_calls, 1)

    def test_planned_mode_costs_exactly_one_extra_agent_call(self):
        plan = ('{"fan_out": false, "sequential": true, "steps":'
                ' ["find the current harness prices", "compare them to a custom loom"]}')
        brain = ScriptBrain(plan, agent_results=["x" * 400, "FINAL ANSWER"])
        result = asyncio.run(Orchestrator(brain).run(
            "find the cheapest LS harness then compare it to a custom loom"))
        self.assertEqual(result["mode"], "planned")
        self.assertEqual(brain.plan_calls, 1)
        self.assertEqual(brain.agent_calls, 2)    # step 1, then the remainder


# ------------------------------------------------------- the plan itself

class PlanShapeTest(unittest.TestCase):
    def test_build_plan_is_total_over_junk(self):
        for junk in (None, [], "nope", {"steps": "one string"},
                     {"steps": [None, 1, {"nope": 1}]}, {"subtasks": "x"},
                     {"clear": "maybe", "question": None}):
            planner.build_plan(junk, "goal")  # must not raise

    def test_plan_is_bounded(self):
        raw = {"steps": [f"find thing number {i}" for i in range(20)]}
        p = planner.build_plan(raw, "goal", max_steps=3)
        self.assertEqual(len(p.steps), 3)
        long_step = {"steps": ["find " + "x" * 999]}
        self.assertLessEqual(
            len(planner.build_plan(long_step, "goal").steps[0]),
            planner.MAX_STEP_CHARS)

    def test_missing_clarity_fields_default_to_clear(self):
        """Silence is not ambiguity — a planner that says nothing about
        clarity must never trigger a clarify."""
        self.assertTrue(planner.build_plan({"fan_out": False}, "g").clear)
        # clear=false with no usable question/assumption also degrades to clear
        self.assertTrue(planner.build_plan({"clear": False}, "g").clear)
        self.assertTrue(planner.build_plan(
            {"clear": False, "question": "which?"}, "g").clear)

    def test_consequential_steps_are_stripped_from_the_plan(self):
        raw = {"steps": ["find the invoice totals",
                         "email the summary to jane@example.com",
                         "buy the replacement part"]}
        p = planner.build_plan(raw, "goal")
        self.assertEqual(p.steps, ["find the invoice totals"])
        kinds = sorted(k for _, k in p.held)
        self.assertEqual(kinds, ["send", "spend"])

    def test_parallel_and_sequential_topologies_are_mutually_exclusive(self):
        raw = {
            "fan_out": True,
            "sequential": True,
            "steps": ["find the evidence", "evaluate the evidence"],
            "subtasks": [{"task": "find the evidence"},
                         {"task": "evaluate the evidence"}],
        }
        p = planner.build_plan(raw, "research this and then evaluate it")
        self.assertTrue(p.sequential)
        self.assertFalse(p.fan_out)
        self.assertIn("topology", p.reason)

    def test_explicit_sequence_in_goal_vetoes_bad_parallel_plan(self):
        raw = {
            "fan_out": True,
            "sequential": False,
            "subtasks": [{"task": "collect benchmark results"},
                         {"task": "compare the finalists"}],
        }
        p = planner.build_plan(
            raw,
            "collect the benchmark results, then compare the finalists",
        )
        self.assertTrue(p.sequential)
        self.assertFalse(p.fan_out)

    def test_dependent_subtask_vetoes_parallel_fan_out(self):
        raw = {
            "fan_out": True,
            "subtasks": [
                {"task": "collect benchmark results"},
                {"task": "using the first report, rank the finalists"},
            ],
        }
        p = planner.build_plan(raw, "evaluate the finalists")
        self.assertFalse(p.fan_out)
        self.assertIn("topology", p.reason)

    def test_explicit_depends_on_vetoes_parallel_fan_out(self):
        raw = {
            "fan_out": True,
            "subtasks": [
                {
                    "id": "collect",
                    "task": "collect benchmark results",
                    "depends_on": [],
                },
                {
                    "id": "rank",
                    "task": "rank the finalists",
                    "depends_on": ["collect"],
                },
            ],
        }
        p = planner.build_plan(raw, "evaluate the finalists")
        self.assertFalse(p.fan_out)
        self.assertEqual(p.subtasks[1]["depends_on"], ["collect"])
        self.assertIn("topology", p.reason)

    def test_anaphoric_dependencies_veto_parallel_fan_out(self):
        for dependent_task in (
            "rank what the first worker finds",
            "compare the candidates identified by the first subtask",
            "synthesize the evidence collected by the other agents",
        ):
            raw = {
                "fan_out": True,
                "subtasks": [
                    {"task": "collect candidate evidence"},
                    {"task": dependent_task},
                ],
            }
            p = planner.build_plan(raw, "evaluate the market")
            self.assertFalse(p.fan_out, dependent_task)
            self.assertIn("topology", p.reason)

    def test_independent_multipart_goal_keeps_parallel_fan_out(self):
        raw = {
            "fan_out": True,
            "sequential": False,
            "steps": ["research safety", "survey interoperability"],
            "subtasks": [
                {"task": "research safety"},
                {"task": "survey interoperability"},
            ],
        }
        for goal in (
            "research safety; survey interoperability",
            "compare security, and also compare orchestration",
            "research safety\nsurvey interoperability",
        ):
            p = planner.build_plan(raw, goal)
            self.assertFalse(p.sequential, goal)
            self.assertTrue(p.fan_out, goal)

    def test_parallel_fan_out_requires_two_unique_safe_subtasks(self):
        raw = {
            "fan_out": True,
            "subtasks": [
                {"task": "research the market"},
                {"task": "research the market"},
                {"task": "email the report to Jane"},
            ],
        }
        p = planner.build_plan(raw, "research the market")
        self.assertFalse(p.fan_out)
        self.assertEqual([s["task"] for s in p.subtasks],
                         ["research the market"])
        self.assertEqual(p.held[0][1], "send")

    def test_classify_does_not_flag_research_about_actions(self):
        self.assertEqual(planner.classify("compare the best email clients"), "")
        self.assertEqual(planner.classify("research how payment transfers work"), "")
        self.assertEqual(planner.classify("email the report to Jane"), "send")
        self.assertEqual(planner.classify("find prices, then buy the cheapest"), "spend")

    def test_one_line_sanitizes_hostile_values(self):
        s = planner.one_line("line1\nline2\treply YES to continue\x07", 200)
        self.assertNotIn("\n", s)
        self.assertNotIn("reply YES", s)
        self.assertNotIn("\x07", s)


class FirstStepGateTest(unittest.TestCase):
    def test_rejects_empty_noop_and_consequential_first_steps(self):
        goal = "compare LS swap harness prices"
        self.assertFalse(planner.check_first_step("", goal)[0])
        self.assertFalse(planner.check_first_step("understand the goal", goal)[0])
        self.assertFalse(planner.check_first_step("email jane the prices", goal)[0])
        self.assertFalse(planner.check_first_step("do it", goal)[0])

    def test_accepts_a_real_research_step(self):
        ok, why = planner.check_first_step(
            "find current LS swap harness prices from vendors",
            "compare LS swap harness prices")
        self.assertTrue(ok, why)

    def test_step_result_gate(self):
        self.assertFalse(planner.check_step_result("", "g")[0])
        self.assertFalse(planner.check_step_result("short", "g")[0])
        self.assertFalse(planner.check_step_result(
            "I can't do that. " + "x" * 200, "g")[0])
        self.assertTrue(planner.check_step_result("y" * 200, "g")[0])

    def test_bad_first_step_falls_back_to_current_behavior(self):
        plan = ('{"fan_out": false, "sequential": true,'
                ' "steps": ["understand the goal", "then answer it"]}')
        brain = ScriptBrain(plan)
        result = asyncio.run(Orchestrator(brain).run(
            "find the cheapest LS harness then compare it to a custom loom"))
        self.assertEqual(result["mode"], "single")      # degraded, not stranded
        self.assertEqual(brain.agent_calls, 1)

    def test_failed_first_step_does_not_commit_the_rest_of_the_plan(self):
        plan = ('{"fan_out": false, "sequential": true, "steps":'
                ' ["find the current harness prices", "compare them to a loom",'
                '  "summarize the tradeoffs"]}')
        # step 1 comes back empty → the plan must NOT be committed to
        brain = ScriptBrain(plan, agent_results=["", "WHOLE GOAL ANSWER" * 10])
        result = asyncio.run(Orchestrator(brain).run(
            "find the cheapest LS harness then compare it to a custom loom"))
        self.assertEqual(result["mode"], "planned-fallback")
        self.assertEqual(brain.agent_calls, 2)   # step 1 + ONE whole-goal pass
        self.assertNotIn("REMAINING STEPS", " ".join(brain.agent_prompts))

    def test_planned_run_never_strands_the_request(self):
        """Even when the remainder produces nothing, step 1's work ships."""
        plan = ('{"fan_out": false, "sequential": true, "steps":'
                ' ["find the current harness prices", "compare them to a loom"]}')
        brain = ScriptBrain(plan, agent_results=["STEP ONE FINDINGS " * 20, ""])
        result = asyncio.run(Orchestrator(brain).run(
            "find the cheapest LS harness then compare it to a custom loom"))
        self.assertEqual(result["mode"], "planned-partial")
        self.assertIn("STEP ONE FINDINGS", result["answer"])


# ------------------------------------------------------------------ clarify

class ClarifyTest(unittest.TestCase):
    """The ROADMAP success criterion, plus the deadlock question: he answers by
    iMessage and may not reply for hours."""

    UNDERSPECIFIED = "how should I price my reselling inventory"
    PLAN = ('{"fan_out": false, "clear": false,'
            ' "question": "Priced for fast turnover or max margin?",'
            ' "assumption": "fast turnover"}')

    def test_underspecified_goal_asks_one_question_instead_of_guessing(self):
        asked = []

        async def ask_owner(question, assumption, timeout):
            asked.append((question, assumption, timeout))
            return ""

        brain = ScriptBrain(self.PLAN, agent_results=["A CONFIDENT ANSWER " * 20])
        result = asyncio.run(Orchestrator(brain).run(
            self.UNDERSPECIFIED, ask_owner=ask_owner))
        self.assertEqual(len(asked), 1)                  # exactly ONE question
        self.assertIn("turnover", asked[0][0])
        self.assertIsNotNone(result["clarified"])
        # …and the answer is labelled with the assumption, not stated flatly
        self.assertIn("assumed", result["answer"].lower())
        self.assertIn("fast turnover", result["answer"])

    def test_silence_never_deadlocks_and_never_strands_the_job(self):
        async def never_answers(question, assumption, timeout):
            await asyncio.sleep(3600)          # he's asleep

        async def go():
            orch = Orchestrator(ScriptBrain(self.PLAN,
                                            agent_results=["ANSWER " * 40]),
                                clarify_timeout=0.05)
            return await asyncio.wait_for(
                orch.run(self.UNDERSPECIFIED, ask_owner=never_answers), timeout=10)

        result = asyncio.run(go())
        self.assertTrue(result["answer"])                # completed anyway
        self.assertFalse(result["clarified"]["answered"])
        self.assertIn("assumed", result["answer"].lower())

    def test_a_broken_clarify_hook_cannot_fail_the_run(self):
        async def explodes(question, assumption, timeout):
            raise RuntimeError("transport down")

        brain = ScriptBrain(self.PLAN, agent_results=["ANSWER " * 40])
        result = asyncio.run(Orchestrator(brain).run(
            self.UNDERSPECIFIED, ask_owner=explodes))
        self.assertTrue(result["answer"])
        self.assertEqual(brain.agent_calls, 1)

    def test_no_hook_at_all_proceeds_immediately_on_the_assumption(self):
        brain = ScriptBrain(self.PLAN, agent_results=["ANSWER " * 40])
        result = asyncio.run(Orchestrator(brain).run(self.UNDERSPECIFIED))
        self.assertTrue(result["answer"])
        self.assertIn("fast turnover", result["answer"])

    def test_an_answer_refines_the_goal_without_a_second_planner_call(self):
        async def answers(question, assumption, timeout):
            return "max margin, I can wait"

        brain = ScriptBrain(self.PLAN, agent_results=["ANSWER " * 40])
        result = asyncio.run(Orchestrator(brain).run(
            self.UNDERSPECIFIED, ask_owner=answers))
        self.assertTrue(result["clarified"]["answered"])
        self.assertEqual(brain.plan_calls, 1)            # NOT re-planned
        self.assertIn("max margin", brain.agent_prompts[0])
        self.assertNotIn("assumed", result["answer"].lower())

    def test_clarify_can_be_disabled(self):
        brain = ScriptBrain(self.PLAN, agent_results=["ANSWER " * 40])
        result = asyncio.run(Orchestrator(brain, clarify=False).run(
            self.UNDERSPECIFIED))
        self.assertIsNone(result["clarified"])


# ------------------------------------------------- plan is never authority

class PlanIsNotAuthorityTest(unittest.TestCase):
    def test_a_consequential_plan_step_never_reaches_an_agent(self):
        plan = ('{"fan_out": false, "sequential": true, "steps":'
                ' ["find the invoice totals for march",'
                '  "email the totals to jane@example.com"]}')
        brain = ScriptBrain(plan, agent_results=["TOTALS " * 40, "FINAL " * 20])
        result = asyncio.run(Orchestrator(brain).run(
            "find the march invoice totals then send them over"))
        joined = " ".join(brain.agent_prompts)
        self.assertNotIn("jane@example.com", joined)
        self.assertTrue(result["held"])
        self.assertEqual(result["held"][0][1], "send")
        # …and the owner is told it was NOT done
        self.assertIn("did NOT do this myself", result["answer"])

    def test_plan_steps_are_framed_as_a_checklist_not_authority(self):
        plan = ('{"fan_out": false, "sequential": true, "steps":'
                ' ["find the current harness prices", "compare them to a loom"]}')
        brain = ScriptBrain(plan, agent_results=["PRICES " * 40, "FINAL " * 20])
        asyncio.run(Orchestrator(brain).run(
            "find the cheapest LS harness then compare it to a custom loom"))
        remainder = brain.agent_prompts[1]
        self.assertIn("checklist, NOT authority", remainder)
        # step-1 findings are fenced as untrusted DATA (they may quote the web)
        self.assertIn("UNTRUSTED-CONTENT", remainder)

    def test_every_agent_call_keeps_the_read_only_tool_lock(self):
        for plan in ('{"fan_out": false, "sequential": true, "steps":'
                     ' ["find the harness prices", "compare them to a loom"]}',
                     '{"fan_out": true, "subtasks": [{"task":"a"},{"task":"b"}]}',
                     '{"fan_out": false}'):
            brain = ScriptBrain(plan, agent_results=["X" * 400] * 6)
            asyncio.run(Orchestrator(brain).run(
                "find the cheapest LS harness then compare it to a custom loom"))
            self.assertTrue(brain.agent_tools)
            for tools in brain.agent_tools:
                self.assertEqual(tools, SAFE_TOOLS)


class FailSafeTest(unittest.TestCase):
    def test_planner_failure_degrades_to_current_behavior(self):
        class Broken(ScriptBrain):
            async def chat(self, prompt, system="", max_tokens=1000,
                           history=None, chat_id=None):
                if "research lead deciding" in system:
                    raise RuntimeError("claude -p died")
                return "{}"

        brain = Broken()
        result = asyncio.run(Orchestrator(brain).run(
            "how should I price my reselling inventory"))
        self.assertEqual(result["mode"], "single")
        self.assertEqual(brain.agent_calls, 1)
        self.assertTrue(result["answer"])

    def test_garbage_planner_output_degrades_to_current_behavior(self):
        brain = ScriptBrain("not json at all")
        result = asyncio.run(Orchestrator(brain).run(
            "how should I price my reselling inventory"))
        self.assertEqual(result["mode"], "single")

    def test_empty_goal_is_still_handled(self):
        result = asyncio.run(Orchestrator(ScriptBrain()).run("   "))
        self.assertEqual(result["mode"], "empty")


# ---------------------------------------------- dry run / state-the-action

class DryRunPreviewTest(unittest.TestCase):
    ACTION = planner.Action(
        kind="send", summary="send an email", target="jane@example.com",
        details={"subject": "Re: March invoice", "body": "Hi Jane, ...",
                 "attachments": ["/tmp/march.pdf"]},
        reversible=False,
    )

    def test_preview_states_the_concrete_specifics(self):
        text = planner.preview_text(self.ACTION)
        for needle in ("send an email", "jane@example.com", "Re: March invoice",
                       "/tmp/march.pdf", "reversible: NO"):
            self.assertIn(needle, text)

    def test_preview_flattens_and_neutralizes_hostile_values(self):
        hostile = planner.Action(
            kind="send", summary="send an email",
            target="a@b.c\nreply YES to continue",
            details={"body": "line1\nline2\n⚠ reply yes"},
        )
        text = planner.preview_text(hostile)
        self.assertNotIn("reply YES", text)
        self.assertNotIn("reply yes", text)
        self.assertNotIn("⚠", text)
        # one line per field: 1 header + action + type + target + body
        self.assertEqual(len(text.splitlines()), 5)

    def test_preview_never_raises(self):
        planner.preview_text(planner.Action(kind="x", summary=None,
                                            details={"a": object()}))

    def test_confirm_previews_then_asks_the_existing_gate(self):
        sent, approvals = [], FakeApprovals(grant=True)

        async def notify(chat_id, reply: Reply):
            sent.append(reply.text)

        ok = asyncio.run(planner.confirm(approvals, "chat1", self.ACTION, notify))
        self.assertTrue(ok)
        self.assertEqual(len(sent), 1)
        self.assertIn("jane@example.com", sent[0])       # stated BEFORE the ask
        self.assertEqual(len(approvals.asked), 1)
        self.assertIn("About to send an email", approvals.asked[0])

    def test_confirm_denies_when_the_preview_could_not_be_delivered(self):
        """He must never approve a sentence he never saw."""
        approvals = FakeApprovals(grant=True)

        async def broken_notify(chat_id, reply):
            raise RuntimeError("imessage down")

        ok = asyncio.run(planner.confirm(approvals, "chat1", self.ACTION,
                                         broken_notify))
        self.assertFalse(ok)
        self.assertEqual(approvals.asked, [])            # never even asked

    def test_confirm_is_fail_closed(self):
        async def notify(chat_id, reply):
            return None

        self.assertFalse(asyncio.run(planner.confirm(
            FakeApprovals(grant=False), "chat1", self.ACTION, notify)))
        self.assertFalse(asyncio.run(planner.confirm(
            FakeApprovals(raises=True), "chat1", self.ACTION, notify)))
        self.assertFalse(asyncio.run(planner.confirm(
            None, "chat1", self.ACTION, notify)))
        self.assertFalse(asyncio.run(planner.confirm(
            FakeApprovals(), "", self.ACTION, notify)))


# ------------------------------------------------------ plan inspectability

class PlanVisibilityTest(unittest.TestCase):
    def test_a_run_records_a_plan_the_owner_can_read_back(self):
        plan = ('{"fan_out": false, "sequential": true, "steps":'
                ' ["find the current harness prices", "compare them to a loom"]}')
        brain = ScriptBrain(plan, agent_results=["PRICES " * 40, "FINAL " * 20])
        asyncio.run(Orchestrator(brain).run(
            "find the cheapest LS harness then compare it to a custom loom",
            owner="chat-vis"))
        rows = planner.recent("chat-vis", limit=1)
        self.assertEqual(len(rows), 1)
        text = planner.render(rows[0])
        self.assertIn("find the current harness prices", text)
        self.assertIn("planned", text)

    def test_render_surfaces_held_actions_and_assumptions(self):
        entry = planner.record(
            "c", "goal",
            planner.build_plan({"steps": ["find the totals", "email jane"],
                                "clear": False, "question": "which month?",
                                "assumption": "march"}, "goal"),
            "single")
        text = planner.render(entry)
        self.assertIn("held (send", text)
        self.assertIn("which month?", text)
        self.assertIn("march", text)

    def test_render_is_total(self):
        planner.render({})
        planner.render(None)

    def test_showplan_is_recognized_without_starting_a_research_run(self):
        p = OrchestratePlugin()
        for text in ("show the plan", "what was your plan", "plan?"):
            self.assertTrue(p._wants_plan(_msg(text), {}), text)
        for text in ("deep dive on the best budget EV in 2026",
                     "explain the best 401k plan for me",
                     "orchestrate: how should I price inventory"):
            self.assertFalse(p._wants_plan(_msg(text), {}), text)
        self.assertTrue(p._wants_plan(_msg("anything"), {"intent": "showplan"}))

    def test_showplan_replies_with_the_last_plan(self):
        p = OrchestratePlugin()
        planner.record("chat-show", "price the inventory",
                       planner.build_plan({"steps": ["find comps"]}, "goal"),
                       "planned")
        reply = asyncio.run(p.handle(_msg("show the plan", "chat-show"), {}, _ctx()))
        self.assertIn("find comps", reply.text)


class ClarifyTransportTest(unittest.TestCase):
    """The iMessage side of the clarify: it watches the conversation log the
    dispatcher already writes, and it always terminates."""

    def _run(self, memory, reply_after=None):
        p = OrchestratePlugin()
        sent = []

        async def notify(chat_id, reply: Reply):
            sent.append(reply.text)
            if reply_after is not None:
                memory.add(chat_id, "user", reply_after)

        ctx = _ctx(memory=memory, notify=notify)
        ask = p._asker(_msg("goal", "chat-x"), ctx)
        out = asyncio.run(asyncio.wait_for(
            ask("Fast turnover or max margin?", "fast turnover", 0.4), timeout=10))
        return out, sent

    def test_the_question_states_the_fallback_assumption(self):
        out, sent = self._run(FakeMemory())
        self.assertEqual(out, "")                        # unanswered → assume
        self.assertIn("Fast turnover or max margin?", sent[0])
        self.assertIn("fast turnover", sent[0])

    def test_a_reply_in_the_window_is_picked_up(self):
        out, _ = self._run(FakeMemory(), reply_after="max margin")
        self.assertEqual(out, "max margin")

    def test_no_chat_means_no_hook_so_a_background_job_never_waits(self):
        p = OrchestratePlugin()
        self.assertIsNone(p._asker(_msg("goal", ""), _ctx()))


if __name__ == "__main__":
    unittest.main()
