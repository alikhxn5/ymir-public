"""Tests for specialist subagent personas (roadmap Pillar 4 extension).

Deterministic, no network: a capturing FakeBrain drives every path.

Spec under test:
  * SPECIALISTS registry integrity — six personas, each with a nonempty
    name/description/prompt, and NO tool-grant language (a persona is a prompt
    extension only; the read-only SAFE_TOOLS lock is never widened).
  * every persona prompt explicitly keeps the base HARD RULES / SOURCE QUALITY
    discipline in force ("still apply").
  * Kernel.spawn(goal, persona=...) appends the persona prompt to the agent
    system prompt (base _AGENT_SYSTEM always first, never replaced) and keeps
    SAFE_TOOLS; the persona key rides along in AgentProcess.as_dict().
  * unknown persona keys fall back to a plain agent — never fail the spawn.
  * the orchestrator planner is shown the persona catalog, and a per-subtask
    "persona" in the plan JSON routes that persona to the subagent; unknown or
    missing persona → plain agent, never an error.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_specialists -v
"""

from __future__ import annotations

import asyncio
import unittest

from ymir.events import Reply
from ymir.kernel.orchestrator import Orchestrator
from ymir.kernel.process import _AGENT_SYSTEM, SAFE_TOOLS, Kernel
from ymir.kernel.specialists import SPECIALISTS, catalog, get, system_for

EXPECTED_PERSONAS = {
    "researcher", "fact_checker", "markets_analyst", "scout", "writer", "engineer",
}

# A persona must never read like a tool grant — the lock lives in brain.py and
# SAFE_TOOLS, and prompts must not even gesture at widening it.
TOOL_GRANT_LANGUAGE = ("WebFetch", "Bash", "allowedTools", "NotebookEdit")


class CapturingBrain:
    """Records every agent() call; judge accepts everything (merged
    verify+ground judge, same shape as tests/test_kernel.py)."""

    def __init__(self, plan_json='{"fan_out": false, "subtasks": []}'):
        self.agent_calls: list[dict] = []
        self.plan_json = plan_json
        self.plan_prompts: list[str] = []

    async def agent(self, prompt, system="", tools=None, chat_id=None):
        self.agent_calls.append({"prompt": prompt, "system": system, "tools": tools})
        return "the answer"

    async def chat(self, prompt, system="", max_tokens=1000, history=None, chat_id=None):
        if "research lead deciding" in system:       # orchestrator _PLAN_SYSTEM
            self.plan_prompts.append(prompt)
            return self.plan_json
        if "synthesizing your team" in system:       # orchestrator _SYNTH_SYSTEM
            return "SYNTHESIS"
        return "{}"

    async def judge(self, prompt, system="", max_tokens=1000, chat_id=None):
        return '{"ok": true, "gap": ""}'


class RegistryTest(unittest.TestCase):
    def test_registry_has_exactly_the_expected_personas(self):
        self.assertEqual(set(SPECIALISTS), EXPECTED_PERSONAS)

    def test_every_persona_is_complete(self):
        for key, sp in SPECIALISTS.items():
            self.assertTrue(sp.name.strip(), f"{key}: empty name")
            self.assertTrue(sp.description.strip(), f"{key}: empty description")
            self.assertTrue(sp.prompt.strip(), f"{key}: empty prompt")

    def test_personas_never_contain_tool_grant_language(self):
        for key, sp in SPECIALISTS.items():
            for banned in TOOL_GRANT_LANGUAGE:
                self.assertNotIn(banned, sp.prompt,
                                 f"{key}: persona prompt must never mention {banned}")
                self.assertNotIn(banned, sp.description,
                                 f"{key}: persona description must never mention {banned}")

    def test_personas_keep_base_rules_in_force(self):
        for key, sp in SPECIALISTS.items():
            self.assertIn("still apply", sp.prompt.lower(),
                          f"{key}: persona must state the base rules still apply")

    def test_lookup_normalizes_and_unknown_returns_none(self):
        self.assertIsNotNone(get("researcher"))
        self.assertIsNotNone(get("  Researcher "))
        self.assertIsNone(get("astrologer"))
        self.assertIsNone(get(""))
        self.assertIsNone(get(None))

    def test_system_for_appends_extension_after_base(self):
        system, resolved = system_for("fact_checker", _AGENT_SYSTEM)
        self.assertTrue(system.startswith(_AGENT_SYSTEM),
                        "the base agent system must come first, never be replaced")
        self.assertIn(SPECIALISTS["fact_checker"].prompt, system)
        self.assertEqual(resolved, "fact_checker")

    def test_system_for_unknown_returns_base_unchanged(self):
        system, resolved = system_for("astrologer", _AGENT_SYSTEM)
        self.assertEqual(system, _AGENT_SYSTEM)
        self.assertEqual(resolved, "")

    def test_catalog_lists_every_persona_name_and_description(self):
        text = catalog()
        for key, sp in SPECIALISTS.items():
            self.assertIn(key, text)
            self.assertIn(sp.description, text)


class KernelPersonaTest(unittest.TestCase):
    def _notify(self):
        async def notify(chat_id, reply: Reply):
            pass
        return notify

    def _spawn(self, brain, persona):
        async def go():
            k = Kernel(brain, self._notify(), default_owner="u")
            proc = k.spawn("do X", persona=persona)
            await proc._task
            return proc

        return asyncio.run(go())

    def test_spawn_with_persona_reaches_the_system_prompt(self):
        brain = CapturingBrain()
        proc = self._spawn(brain, "fact_checker")
        self.assertEqual(proc.state, "done")
        system = brain.agent_calls[0]["system"]
        self.assertTrue(system.startswith(_AGENT_SYSTEM),
                        "the persona must EXTEND the base system, not replace it")
        self.assertIn(SPECIALISTS["fact_checker"].prompt, system)

    def test_persona_keeps_the_safe_tools_lock(self):
        brain = CapturingBrain()
        self._spawn(brain, "engineer")
        self.assertEqual(brain.agent_calls[0]["tools"], SAFE_TOOLS,
                         "a persona must never change the toolset")

    def test_unknown_persona_falls_back_and_never_fails(self):
        brain = CapturingBrain()
        proc = self._spawn(brain, "astrologer")
        self.assertEqual(proc.state, "done")
        self.assertEqual(brain.agent_calls[0]["system"], _AGENT_SYSTEM)
        self.assertEqual(proc.as_dict()["persona"], "")

    def test_as_dict_carries_the_persona(self):
        brain = CapturingBrain()
        proc = self._spawn(brain, "markets_analyst")
        self.assertEqual(proc.as_dict()["persona"], "markets_analyst")

    def test_no_persona_is_the_plain_agent(self):
        brain = CapturingBrain()
        proc = self._spawn(brain, "")
        self.assertEqual(brain.agent_calls[0]["system"], _AGENT_SYSTEM)
        self.assertEqual(proc.as_dict()["persona"], "")


class OrchestratorPersonaTest(unittest.TestCase):
    def test_planner_is_shown_the_persona_catalog(self):
        brain = CapturingBrain()
        asyncio.run(Orchestrator(brain).run("a narrow question"))
        self.assertTrue(brain.plan_prompts)
        plan_prompt = brain.plan_prompts[0]
        self.assertIn("persona", plan_prompt)
        for key in EXPECTED_PERSONAS:
            self.assertIn(key, plan_prompt)

    def test_planned_persona_routes_to_the_subagent(self):
        plan = ('{"fan_out": true, "subtasks": ['
                '{"task": "alpha", "persona": "researcher"},'
                '{"task": "beta", "persona": "astrologer"},'
                '{"task": "gamma"}]}')
        brain = CapturingBrain(plan_json=plan)
        result = asyncio.run(Orchestrator(brain).run("a broad question"))
        self.assertEqual(result["mode"], "orchestrated")
        self.assertEqual(len(brain.agent_calls), 3)

        by_task = {}
        for call in brain.agent_calls:
            for task in ("alpha", "beta", "gamma"):
                if f"YOUR angle to research and report on:\n{task}" in call["prompt"]:
                    by_task[task] = call
        self.assertEqual(set(by_task), {"alpha", "beta", "gamma"})

        self.assertIn(SPECIALISTS["researcher"].prompt, by_task["alpha"]["system"])
        self.assertTrue(by_task["alpha"]["system"].startswith(_AGENT_SYSTEM))
        self.assertEqual(by_task["beta"]["system"], _AGENT_SYSTEM,
                         "unknown persona must run a plain agent, never error")
        self.assertEqual(by_task["gamma"]["system"], _AGENT_SYSTEM,
                         "missing persona must run a plain agent")
        for call in brain.agent_calls:
            self.assertEqual(call["tools"], SAFE_TOOLS)

    def test_single_mode_uses_the_plain_agent(self):
        brain = CapturingBrain()
        asyncio.run(Orchestrator(brain).run("a narrow question"))
        self.assertEqual(brain.agent_calls[0]["system"], _AGENT_SYSTEM)

    def test_non_string_persona_in_plan_json_never_errors(self):
        # planner JSON is untrusted-shaped: an int persona must not raise
        plan = ('{"fan_out": true, "subtasks": ['
                '{"task": "alpha", "persona": 3},'
                '{"task": "beta", "persona": null}]}')
        brain = CapturingBrain(plan_json=plan)
        result = asyncio.run(Orchestrator(brain).run("a broad question"))
        self.assertEqual(result["mode"], "orchestrated")
        for call in brain.agent_calls:
            self.assertEqual(call["system"], _AGENT_SYSTEM)


if __name__ == "__main__":
    unittest.main()
