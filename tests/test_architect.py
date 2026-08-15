"""The kernel architect — high-compute, tool-free synthesis.

No network / no quota: every test stubs Brain._cc or hands the code a fake
brain. Nothing here may make a live `claude -p` call.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_architect -v
"""

from __future__ import annotations

import asyncio
import re
import unittest

from ymir import quarantine
from ymir.brain import Brain, _JUDGE_DENY
from ymir.config import Config, Models
from ymir.events import Message
from ymir.kernel.architect import Architect, _SOFTWARE_SYSTEM
from ymir.kernel.orchestrator import Orchestrator
from ymir.plugins.architect import ArchitectPlugin


class DeliberateCall(unittest.TestCase):
    def _brain(self, **model_kw):
        cfg = Config(models=Models(**model_kw))
        return Brain(cfg)

    def test_deliberate_is_tool_free_and_uses_the_architect_budget(self):
        b = self._brain(architect="", architect_thinking=31999)
        seen = {}

        async def fake_cc(prompt, **kw):
            seen.update(kw)
            seen["prompt"] = prompt
            return "brief"

        b._cc = fake_cc
        out = asyncio.run(b.deliberate("goal", system="sys"))
        self.assertEqual(out, "brief")
        self.assertEqual(seen["disallowed_tools"], _JUDGE_DENY)
        self.assertEqual(seen["permission_mode"], "manual")
        self.assertEqual(seen["thinking_tokens"], 31999)
        # no allowlist at all → manual mode + full deny = nothing can run
        self.assertFalse(seen.get("allowed_tools"))

    def test_architect_model_defaults_to_reasoning_when_unset(self):
        b = self._brain(architect="", reasoning="claude-opus-4-8")
        seen = {}

        async def fake_cc(prompt, **kw):
            seen.update(kw)
            return "x"

        b._cc = fake_cc
        asyncio.run(b.deliberate("goal"))
        self.assertEqual(seen["model"], "claude-opus-4-8")

    def test_explicit_architect_model_wins(self):
        b = self._brain(architect="claude-opus-5", reasoning="claude-opus-4-8")
        seen = {}

        async def fake_cc(prompt, **kw):
            seen.update(kw)
            return "x"

        b._cc = fake_cc
        asyncio.run(b.deliberate("goal"))
        self.assertEqual(seen["model"], "claude-opus-5")

    def test_subprocess_env_override_sets_the_bigger_budget(self):
        b = self._brain(thinking_tokens=10000)
        env = b._subprocess_env(thinking=True, thinking_tokens=31999)
        self.assertEqual(env["MAX_THINKING_TOKENS"], "31999")
        env2 = b._subprocess_env(thinking=True)
        self.assertEqual(env2["MAX_THINKING_TOKENS"], "10000")
        self.assertNotIn("ANTHROPIC_API_KEY", env)


class _FakeBrain:
    def __init__(self, out="ANSWER: done\n[HIGH] a claim", boom=False):
        self.out, self.boom, self.prompts = out, boom, []

    async def deliberate(self, prompt, system="", max_tokens=4096,
                         chat_id=None, timeout=300.0):
        self.prompts.append((prompt, system))
        if self.boom:
            raise RuntimeError("brain down")
        return self.out


class ArchitectReview(unittest.TestCase):
    BUNDLE = [
        {"source": "subagent 1", "text": "found X", "trusted": False},
        {"source": "plan", "text": "step 1 do Y", "trusted": True},
    ]

    @staticmethod
    def _fenced(prompt: str) -> str:
        """Everything inside quarantine fences, concatenated."""
        return "\n".join(re.findall(
            re.escape(quarantine.BEGIN_PREFIX) + r".*?" + re.escape(quarantine.END_MARK),
            prompt, re.S,
        ))

    def test_untrusted_entries_are_quarantined_trusted_are_not(self):
        b = _FakeBrain()
        out = asyncio.run(Architect(b).review("goal", self.BUNDLE))
        self.assertTrue(out)
        prompt = b.prompts[0][0]
        self.assertIn("found X", prompt)
        self.assertIn("step 1 do Y", prompt)
        self.assertIn("subagent 1", prompt)
        # the untrusted span sits inside the fence, the trusted one does not
        fenced = self._fenced(prompt)
        self.assertIn("found X", fenced)
        self.assertNotIn("step 1 do Y", fenced)

    def test_failure_returns_empty_so_the_caller_can_fall_back(self):
        out = asyncio.run(Architect(_FakeBrain(boom=True)).review("goal", self.BUNDLE))
        self.assertEqual(out, "")

    def test_empty_output_returns_empty(self):
        out = asyncio.run(Architect(_FakeBrain(out="   ")).review("goal", self.BUNDLE))
        self.assertEqual(out, "")

    def test_empty_bundle_returns_empty_without_calling_the_brain(self):
        b = _FakeBrain()
        self.assertEqual(asyncio.run(Architect(b).review("goal", [])), "")
        self.assertEqual(b.prompts, [])

    def test_textless_entries_are_dropped(self):
        b = _FakeBrain()
        blank = [{"source": "s", "text": "  ", "trusted": True},
                 {"source": "t", "text": "", "trusted": False}]
        self.assertEqual(asyncio.run(Architect(b).review("goal", blank)), "")
        self.assertEqual(b.prompts, [])

    def test_bundle_is_capped(self):
        b = _FakeBrain()
        big = [{"source": "s", "text": "z" * 50000, "trusted": True}]
        asyncio.run(Architect(b, max_bundle_chars=1000).review("goal", big))
        self.assertLess(len(b.prompts[0][0]), 6000)

    def test_software_kind_asks_for_a_blueprint_not_code(self):
        b = _FakeBrain()
        asyncio.run(Architect(b).review("design a cache", self.BUNDLE, kind="software"))
        system = b.prompts[0][1].lower()
        self.assertIn("architecture", system)

    def test_synthesis_kind_keeps_the_trust_tag_contract(self):
        b = _FakeBrain()
        asyncio.run(Architect(b).review("goal", self.BUNDLE))
        system = b.prompts[0][1]
        self.assertIn("[HIGH]", system)
        self.assertNotEqual(system, _SOFTWARE_SYSTEM)


class _SynthBrain:
    def __init__(self, deliberate_out="architect brief", chat_out="plain synthesis"):
        self.deliberate_out, self.chat_out = deliberate_out, chat_out
        self.calls = []
        self.prompts = []

    async def deliberate(self, prompt, system="", max_tokens=4096,
                         chat_id=None, timeout=300.0):
        self.calls.append("deliberate")
        self.prompts.append((prompt, system))
        return self.deliberate_out

    async def chat(self, prompt, system="", max_tokens=2048, **kw):
        self.calls.append("chat")
        return self.chat_out


class OrchestratorUsesArchitect(unittest.TestCase):
    PAD = [{"task": "angle one", "summary": "finding one"},
           {"task": "angle two", "summary": "finding two"}]

    def test_synthesis_goes_through_the_architect_exactly_once(self):
        b = _SynthBrain()
        o = Orchestrator(b)
        out = asyncio.run(o._synthesize("goal", self.PAD))
        self.assertEqual(out, "architect brief")
        self.assertEqual(b.calls, ["deliberate"])      # call-count neutral

    def test_architect_failure_falls_back_to_plain_synthesis(self):
        b = _SynthBrain(deliberate_out="")
        o = Orchestrator(b)
        out = asyncio.run(o._synthesize("goal", self.PAD))
        self.assertEqual(out, "plain synthesis")

    def test_fallback_costs_exactly_one_extra_call_never_two_on_success(self):
        # The failure path is allowed a second call (that IS the fallback);
        # the success path must never make one.
        b = _SynthBrain(deliberate_out="")
        asyncio.run(Orchestrator(b)._synthesize("goal", self.PAD))
        self.assertEqual(b.calls, ["deliberate", "chat"])

    def test_architect_can_be_disabled(self):
        b = _SynthBrain()
        o = Orchestrator(b, architect=False)
        out = asyncio.run(o._synthesize("goal", self.PAD))
        self.assertEqual(out, "plain synthesis")
        self.assertEqual(b.calls, ["chat"])

    def test_subagent_findings_enter_the_bundle_untrusted(self):
        b = _SynthBrain()
        asyncio.run(Orchestrator(b)._synthesize("goal", self.PAD))
        prompt = b.prompts[0][0]
        self.assertIn(quarantine.BEGIN_PREFIX, prompt)
        for summary in ("finding one", "finding two"):
            self.assertIn(summary, ArchitectReview._fenced(prompt))

    def test_architect_defaults_on_and_positional_callers_still_work(self):
        # `architect` is the LAST parameter, so every existing positional call
        # site keeps working unchanged.
        o = Orchestrator(_SynthBrain(), 5, 240.0, True, True)
        self.assertIsNotNone(o.architect)


class _PluginCtx:
    """Minimal Context stand-in — the plugin only touches ctx.brain."""

    def __init__(self, brain):
        self.brain = brain


class ArchitectPluginBehavior(unittest.TestCase):
    @staticmethod
    def _msg(text):
        return Message(chat_id="c", text=text, source="imessage")

    def test_returns_the_brief(self):
        brain = _FakeBrain(out="BLUEPRINT: do it this way")
        reply = asyncio.run(
            ArchitectPlugin().handle(
                self._msg("architect: design a caching layer"), {}, _PluginCtx(brain)))
        self.assertIn("BLUEPRINT", reply.text)

    def test_empty_goal_asks_for_one_without_calling_the_brain(self):
        brain = _FakeBrain()
        reply = asyncio.run(
            ArchitectPlugin().handle(self._msg("architect:"), {}, _PluginCtx(brain)))
        self.assertEqual(brain.prompts, [])
        self.assertTrue(reply.text)

    def test_the_prefix_is_stripped_and_the_goal_is_trusted(self):
        brain = _FakeBrain()
        asyncio.run(ArchitectPlugin().handle(
            self._msg("architect: design a caching layer"), {}, _PluginCtx(brain)))
        prompt = brain.prompts[0][0]
        self.assertIn("design a caching layer", prompt)
        self.assertNotIn("architect:", prompt)
        # the owner's own request is trusted — it is not fenced
        self.assertNotIn("design a caching layer", ArchitectReview._fenced(prompt))

    def test_it_asks_for_a_software_blueprint(self):
        brain = _FakeBrain()
        asyncio.run(ArchitectPlugin().handle(
            self._msg("architect: design a cache"), {}, _PluginCtx(brain)))
        self.assertEqual(brain.prompts[0][1], _SOFTWARE_SYSTEM)

    def test_a_failed_brief_degrades_to_a_plain_message(self):
        brain = _FakeBrain(boom=True)
        reply = asyncio.run(ArchitectPlugin().handle(
            self._msg("architect: design a cache"), {}, _PluginCtx(brain)))
        self.assertTrue(reply.text)

    def test_plugin_declares_its_intent_and_a_router_description(self):
        p = ArchitectPlugin()
        self.assertEqual(p.name, "architect")
        self.assertIn("architect", p.intents)
        self.assertGreater(len(p.description), 40)

    def test_no_intent_collides_with_another_plugin(self):
        from ymir.plugins.base import discover

        seen: dict[str, str] = {}
        for plug in discover():
            for intent in plug.intents:
                self.assertNotIn(intent, seen,
                                 f"{intent!r}: {plug.name} vs {seen.get(intent)}")
                seen[intent] = plug.name
        self.assertEqual(seen.get("architect"), "architect")


if __name__ == "__main__":
    unittest.main()
