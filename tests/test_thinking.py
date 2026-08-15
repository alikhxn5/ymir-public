"""Tests for extended thinking on the Max-plan backend.

The `claude -p` CLI reads MAX_THINKING_TOKENS from its environment. Ymir
enables it for reasoning calls (chat / agent / judge) and keeps it OFF for
routing — the router must stay fast and cheap, it only picks an intent.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_thinking -v
"""

from __future__ import annotations

import asyncio
import os
import unittest

from ymir.brain import Brain
from ymir.config import Config


def _brain() -> Brain:
    return Brain(Config())


class ThinkingConfigTest(unittest.TestCase):
    def test_default_thinking_budget_is_on(self):
        self.assertGreater(Config().models.thinking_tokens, 0)

    def test_env_carries_thinking_budget(self):
        b = _brain()
        env = b._subprocess_env(thinking=True)
        self.assertEqual(env.get("MAX_THINKING_TOKENS"),
                         str(b.cfg.models.thinking_tokens))

    def test_env_strips_api_keys_regardless(self):
        os.environ["ANTHROPIC_API_KEY"] = "stale-key"
        try:
            b = _brain()
            for thinking in (True, False):
                env = b._subprocess_env(thinking=thinking)
                self.assertNotIn("ANTHROPIC_API_KEY", env)
                self.assertNotIn("ANTHROPIC_AUTH_TOKEN", env)
        finally:
            del os.environ["ANTHROPIC_API_KEY"]

    def test_thinking_off_removes_the_var(self):
        os.environ["MAX_THINKING_TOKENS"] = "999"   # stale outer value
        try:
            env = _brain()._subprocess_env(thinking=False)
            self.assertNotIn("MAX_THINKING_TOKENS", env)
        finally:
            del os.environ["MAX_THINKING_TOKENS"]

    def test_routing_disables_thinking(self):
        b = _brain()
        captured: dict = {}

        async def fake_cc(prompt, **kw):
            captured.update(kw)
            return '{"intent": "chat", "params": {}}'

        b._cc = fake_cc  # type: ignore[method-assign]
        asyncio.run(b._route_cc("hey", [], [{"intent": "chat", "description": "x"}], None))
        self.assertIs(captured.get("thinking"), False,
                      "the router must not spend thinking tokens")


if __name__ == "__main__":
    unittest.main()
