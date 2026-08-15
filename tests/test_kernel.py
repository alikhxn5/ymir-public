"""Regression tests for Kernel robustness fixes (adversarial-review findings).

Deterministic, no network: a scriptable FakeBrain drives the agent path.

Covers:
  * kill() → the agent ends "killed" and NEVER emits a "finished" report.
  * a per-agent wall-clock timeout fails the agent (can't run forever).
  * a notify (delivery) failure does NOT flip a done agent to failed.
  * successful results are persisted to memory (survive a dropped web socket).
  * agentctl._which won't spawn/kill from arbitrary non-agent text.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_kernel -v
"""

from __future__ import annotations

import asyncio
import unittest

from ymir.events import Reply
from ymir.kernel.process import Kernel
from ymir.plugins.agentctl import AgentCtlPlugin


class FakeBrain:
    def __init__(self, behavior: str = "ok"):
        self.behavior = behavior

    async def agent(self, prompt, system="", tools=None, chat_id=None):
        if self.behavior == "raise":
            raise RuntimeError("boom — /Users/you/.ssh/secret leaked here")
        if self.behavior == "slow":
            await asyncio.sleep(30)
        return "the answer"

    async def chat(self, prompt, system="", max_tokens=1000, history=None, chat_id=None):
        # verifier call → accept by default so existing tests are unaffected
        return '{"ok": true, "gap": ""}'

    async def judge(self, prompt, system="", max_tokens=1000, chat_id=None):
        # tool-free judge (verify+ground) → accept by default
        return '{"ok": true, "gap": ""}'


class FakeMemory:
    def __init__(self):
        self.rows = []

    def add(self, chat_id, role, content, source="", meta=None):
        self.rows.append({"chat_id": chat_id, "role": role, "content": content,
                          "source": source, "meta": meta or {}})


class KernelTest(unittest.TestCase):
    def _notify(self):
        sent = []

        async def notify(chat_id, reply: Reply):
            sent.append((chat_id, reply.text))

        return notify, sent

    def test_killed_agent_never_reports_finished(self):
        notify, sent = self._notify()

        async def go():
            k = Kernel(FakeBrain("slow"), notify, default_owner="u")
            proc = k.spawn("do X")
            await asyncio.sleep(0.02)          # let _run reach the await
            ok = k.kill(proc.id)
            try:
                await proc._task
            except asyncio.CancelledError:
                pass
            return ok, proc

        ok, proc = asyncio.run(go())
        self.assertTrue(ok)
        self.assertEqual(proc.state, "killed")
        self.assertEqual(proc.detail, "killed by user")
        self.assertFalse(any("finished" in t for _, t in sent),
                         "a killed agent must not emit a finished report")

    def test_timeout_fails_the_agent(self):
        notify, sent = self._notify()

        async def go():
            k = Kernel(FakeBrain("slow"), notify, default_owner="u", max_runtime_s=0.05)
            proc = k.spawn("do X")
            try:
                await proc._task
            except asyncio.CancelledError:
                pass
            return proc

        proc = asyncio.run(go())
        self.assertEqual(proc.state, "failed")
        self.assertIn("time budget", proc.detail)
        self.assertTrue(any("too long" in t for _, t in sent))

    def test_notify_failure_does_not_flip_done_to_failed(self):
        sent = []

        async def bad_notify(chat_id, reply):
            sent.append(reply.text)
            raise RuntimeError("transport down")

        async def go():
            k = Kernel(FakeBrain("ok"), bad_notify, default_owner="u")
            proc = k.spawn("do X")
            await proc._task
            return proc

        proc = asyncio.run(go())
        self.assertEqual(proc.state, "done", "a delivery failure must not fail a done agent")
        self.assertEqual(proc.result, "the answer")

    def test_result_is_persisted_to_memory(self):
        notify, _ = self._notify()
        mem = FakeMemory()

        async def go():
            k = Kernel(FakeBrain("ok"), notify, default_owner="u", memory=mem)
            proc = k.spawn("do X")
            await proc._task
            return proc

        asyncio.run(go())
        self.assertTrue(mem.rows, "successful result should be written to memory")
        self.assertEqual(mem.rows[0]["role"], "assistant")
        self.assertIn("the answer", mem.rows[0]["content"])

    def test_an_agent_that_emits_no_checkpoint_behaves_exactly_as_before(self):
        """Checkpointing rides the agent's OUTPUT, so a reply without a
        progress block must be untouched: same result, no checkpoint, nothing
        resumable, and no extra brain call. (The full checkpoint/resume
        behaviour lives in tests/test_checkpoint.py.)"""
        notify, sent = self._notify()

        async def go():
            k = Kernel(FakeBrain("ok"), notify, default_owner="u",
                       checkpoint_store=False)
            proc = k.spawn("do X")
            await proc._task
            return proc, k.resume(proc.id)

        proc, (resumed, why) = asyncio.run(go())
        self.assertEqual(proc.result, "the answer")
        self.assertEqual(proc.checkpoints, [])
        self.assertFalse(proc.resumable)
        self.assertIsNone(resumed)
        self.assertIn("saved no progress", why)
        self.assertTrue(any("finished" in t for _, t in sent))
        self.assertNotIn("resume", " ".join(t for _, t in sent))

    def test_failure_message_to_user_is_sanitized(self):
        notify, sent = self._notify()

        async def go():
            k = Kernel(FakeBrain("raise"), notify, default_owner="u")
            proc = k.spawn("do X")
            await proc._task
            return proc

        proc = asyncio.run(go())
        self.assertEqual(proc.state, "failed")
        user_text = " ".join(t for _, t in sent)
        self.assertNotIn(".ssh", user_text, "raw internal error must not reach the user")
        self.assertIn("hit an error", user_text)


class VerifyGateTest(unittest.TestCase):
    def _notify(self):
        async def notify(chat_id, reply):
            pass
        return notify

    def test_incomplete_result_triggers_one_retry(self):
        class VB:
            def __init__(self):
                self.agent_calls = 0
                self.chat_calls = 0

            async def agent(self, prompt, system="", tools=None, chat_id=None):
                self.agent_calls += 1
                return f"v{self.agent_calls}"

            async def judge(self, prompt, system="", max_tokens=1000, chat_id=None):
                self.chat_calls += 1
                # first judge → incomplete (forces a retry); the post-retry
                # ground-only audit gets the same JSON, whose missing
                # "grounded" key defaults to true (no revision).
                return '{"ok": false, "gap": "needs sources"}'

        vb = VB()

        async def go():
            k = Kernel(vb, self._notify(), default_owner="u", self_verify=True)
            proc = k.spawn("do X")
            await proc._task
            return proc, vb

        proc, vb = asyncio.run(go())
        self.assertEqual(proc.state, "done")
        self.assertEqual(vb.agent_calls, 2, "an incomplete result should be retried once")
        self.assertEqual(proc.result, "v2")

    def test_self_verify_off_skips_verification(self):
        class VB:
            def __init__(self):
                self.chat_calls = 0

            async def agent(self, prompt, system="", tools=None, chat_id=None):
                return "ok"

            async def judge(self, prompt, system="", max_tokens=1000, chat_id=None):
                self.chat_calls += 1
                return '{"ok": true}'

        vb = VB()

        async def go():
            # ground_results off too — this test isolates the self_verify flag
            # (the Pillar-5 grounding audit is a separate, legitimate judge call).
            k = Kernel(vb, self._notify(), default_owner="u",
                       self_verify=False, ground_results=False)
            proc = k.spawn("do X")
            await proc._task
            return vb

        vb = asyncio.run(go())
        self.assertEqual(vb.chat_calls, 0, "verification must not run when self_verify=False")


class WhichRoutingTest(unittest.TestCase):
    def setUp(self):
        self.p = AgentCtlPlugin()

    def test_non_agent_text_defaults_to_ps_not_spawn(self):
        for text in ("make me a sandwich", "run the report at 5pm", "start over"):
            self.assertEqual(self.p._which("", text), "ps", f"{text!r} must not spawn")

    def test_real_spawn_and_kill_still_route(self):
        self.assertEqual(self.p._which("", "spawn an agent to research SSDs"), "spawn")
        self.assertEqual(self.p._which("", "kill agent 1a2b3c4d"), "killagent")

    def test_explicit_intent_wins(self):
        self.assertEqual(self.p._which("spawn", "whatever"), "spawn")


if __name__ == "__main__":
    unittest.main()
