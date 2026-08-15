"""Tests for the multi-agent Orchestrator (roadmap Pillar 4). Deterministic —
a scriptable brain drives plan / subagents / synthesis / verify.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_orchestrator -v
"""

from __future__ import annotations

import asyncio
import json
import unittest
from unittest import mock

from ymir.audit import sha256_hex
from ymir.kernel.orchestrator import Orchestrator


class ScriptBrain:
    def __init__(self, plan_json: str, verify_ok: bool = True):
        self.plan_json = plan_json
        self.verify_ok = verify_ok
        self.agent_calls = 0
        self.synth_calls = 0
        self.plan_calls = 0

    async def chat(self, prompt, system="", max_tokens=1000, history=None, chat_id=None):
        if "research lead deciding" in system:      # _PLAN_SYSTEM
            self.plan_calls += 1
            return self.plan_json
        if "synthesizing your team" in system:       # _SYNTH_SYSTEM
            self.synth_calls += 1
            return "SYNTHESIS"
        if "strict verifier" in system:              # verify_result
            return '{"ok": true, "gap": ""}' if self.verify_ok else '{"ok": false, "gap": "missing angle X"}'
        return "{}"

    async def judge(self, prompt, system="", max_tokens=1000, chat_id=None):
        # merged verify+ground judge; missing "grounded" defaults to true
        return '{"ok": true, "gap": ""}' if self.verify_ok else '{"ok": false, "gap": "missing angle X"}'

    async def agent(self, prompt, system="", tools=None, chat_id=None):
        self.agent_calls += 1
        return f"finding{self.agent_calls}"


class OrchestratorTest(unittest.TestCase):
    def test_single_mode_when_not_parallelizable(self):
        brain = ScriptBrain('{"fan_out": false, "subtasks": []}')
        result = asyncio.run(Orchestrator(brain).run("a narrow question"))
        self.assertEqual(result["mode"], "single")
        self.assertEqual(brain.agent_calls, 1)   # one coherent agent, no fan-out
        self.assertEqual(result["answer"], "finding1")

    def test_orchestrated_fan_out_and_synthesis(self):
        plan = '{"fan_out": true, "subtasks": [{"task":"a"},{"task":"b"},{"task":"c"}]}'
        brain = ScriptBrain(plan, verify_ok=True)
        result = asyncio.run(Orchestrator(brain).run("a broad question with angles"))
        self.assertEqual(result["mode"], "orchestrated")
        self.assertEqual(brain.agent_calls, 3)   # one subagent per angle
        self.assertEqual(brain.synth_calls, 1)   # single-threaded synthesis
        self.assertIn("SYNTHESIS", result["answer"])
        self.assertEqual(result["rounds"], 1)

    def test_gap_fill_round_on_failed_verification(self):
        plan = '{"fan_out": true, "subtasks": [{"task":"a"},{"task":"b"},{"task":"c"}]}'
        brain = ScriptBrain(plan, verify_ok=False)  # verify fails → one gap-fill
        result = asyncio.run(Orchestrator(brain).run("a broad question"))
        self.assertEqual(result["mode"], "orchestrated")
        self.assertEqual(brain.agent_calls, 4)   # 3 subagents + 1 gap-fill
        self.assertEqual(brain.synth_calls, 2)   # synth, then re-synth after gap-fill
        self.assertEqual(result["rounds"], 2)

    def test_max_subagents_cap(self):
        subs = ",".join(f'{{"task":"t{i}"}}' for i in range(10))
        brain = ScriptBrain(f'{{"fan_out": true, "subtasks": [{subs}]}}', verify_ok=True)
        asyncio.run(Orchestrator(brain, max_subagents=4).run("broad"))
        self.assertEqual(brain.agent_calls, 4)   # capped at 4, not 10

    def test_run_emits_content_minimized_durable_receipt(self):
        plan = '{"fan_out": true, "subtasks": [{"task":"a"},{"task":"b"}]}'
        goal = "  private broad research goal \n"
        normalized_goal = goal.strip()
        with mock.patch("ymir.kernel.orchestrator.audit_emit") as emit:
            result = asyncio.run(
                Orchestrator(ScriptBrain(plan)).run(goal, owner="owner-chat")
            )
        self.assertEqual(result["mode"], "orchestrated")
        row = emit.call_args.kwargs
        self.assertEqual(row["actor"], "owner-chat")
        self.assertEqual(row["action"], "workflow.complete")
        self.assertEqual(row["result"], "ok")
        self.assertEqual(row["args"]["provider"], "anthropic-claude-code")
        self.assertEqual(row["args"]["phase"], "complete")
        self.assertEqual(row["args"]["subagent_count"], 2)
        self.assertEqual(row["args"]["rounds"], 1)
        self.assertEqual(row["args"]["goal_chars"], len(normalized_goal))
        self.assertEqual(
            row["args"]["goal_sha256"],
            sha256_hex(normalized_goal),
        )
        self.assertEqual(len(row["args"]["goal_sha256"]), 64)
        serialized = json.dumps(row)
        self.assertNotIn(normalized_goal, serialized)
        self.assertNotIn(result["answer"], serialized)

    def test_cancelled_run_receipt_preserves_known_phase(self):
        started = None

        class BlockingBrain(ScriptBrain):
            async def agent(self, prompt, system="", tools=None, chat_id=None):
                started.set()
                await asyncio.Future()

        async def scenario():
            nonlocal started
            started = asyncio.Event()
            task = asyncio.create_task(
                Orchestrator(BlockingBrain("{}")).run(
                    "who won the 2026 super bowl",
                    owner="owner-chat",
                )
            )
            await started.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        with mock.patch("ymir.kernel.orchestrator.audit_emit") as emit:
            asyncio.run(scenario())
        row = emit.call_args.kwargs
        self.assertEqual(row["action"], "workflow.cancelled")
        self.assertEqual(row["result"], "cancelled")
        self.assertEqual(row["args"]["phase"], "single")
        self.assertEqual(row["args"]["mode"], "single")

    def test_failed_run_receipt_records_the_last_known_phase(self):
        orch = Orchestrator(ScriptBrain("{}"))
        orch._run = mock.AsyncMock(side_effect=RuntimeError("boom"))
        with mock.patch("ymir.kernel.orchestrator.audit_emit") as emit:
            with self.assertRaises(RuntimeError):
                asyncio.run(orch.run("research privately"))
        row = emit.call_args.kwargs
        self.assertEqual(row["action"], "workflow.failed")
        self.assertEqual(row["result"], "failed")
        self.assertEqual(row["args"]["phase"], "starting")

    def test_audit_failure_never_changes_the_workflow_result(self):
        with mock.patch(
            "ymir.kernel.orchestrator.audit_emit",
            side_effect=RuntimeError("audit down"),
        ):
            result = asyncio.run(
                Orchestrator(ScriptBrain("{}")).run(
                    "who won the 2026 super bowl"
                )
            )
        self.assertEqual(result["mode"], "single")
        self.assertEqual(result["answer"], "finding1")


if __name__ == "__main__":
    unittest.main()
