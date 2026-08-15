from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from ymir import provider_health
from ymir.brain import Brain, BrainError, BrainUnavailable, _cli_failure_detail
from ymir.config import Config


class ProviderCircuitTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()) / "provider.json"
        provider_health.reset_for_tests(self.tmp)

    def tearDown(self):
        provider_health.reset_for_tests()

    def test_failure_opens_then_half_open_success_closes(self):
        token = provider_health.before_call(now=100)
        state = provider_health.record_failure(
            token, "quota", "usage limit", exit_code=1, now=100
        )
        self.assertEqual(state["status"], "degraded")
        self.assertEqual(state["retry_after"], 160)
        with self.assertRaises(provider_health.CircuitOpen):
            provider_health.before_call(now=120)

        probe = provider_health.before_call(now=161)
        # A success from an older concurrent generation cannot hide the outage.
        provider_health.record_success(token, now=162)
        self.assertEqual(provider_health.status()["status"], "degraded")
        provider_health.record_success(probe, now=163)
        self.assertEqual(provider_health.status()["status"], "healthy")

    def test_snapshot_is_atomic_and_token_scrubbed(self):
        token = provider_health.before_call(now=10)
        secret = "a" * 40
        provider_health.record_failure(token, "auth", secret, exit_code=2, now=10)
        data = json.loads(self.tmp.read_text())
        self.assertEqual(data["status"], "degraded")
        self.assertEqual(data["detail"], "[redacted]")
        self.assertEqual(data["exit_code"], 2)

    def test_persisted_open_circuit_is_restored_safely(self):
        self.tmp.write_text(json.dumps({
            "status": "degraded", "failures": 3, "retry_after": 999,
            "last_failure": 100, "category": "quota", "detail": "limited",
        }))
        state = provider_health._load_snapshot(self.tmp)
        self.assertEqual(state["status"], "degraded")
        self.assertEqual(state["failures"], 3)
        self.assertEqual(state["retry_after"], 999)


class ClaudeDiagnosticTest(unittest.TestCase):
    def test_reads_structured_stdout_when_stderr_is_empty(self):
        category, detail = _cli_failure_detail(
            b'{"is_error":true,"result":"Usage limit reached until 2 PM"}',
            b"",
            1,
        )
        self.assertEqual(category, "quota")
        self.assertIn("exit=1", detail)
        self.assertIn("Usage limit reached", detail)

    def test_stderr_wins_and_long_tokens_are_scrubbed(self):
        category, detail = _cli_failure_detail(
            b"ignored stdout", b"authentication failed token=" + b"x" * 40, 7
        )
        self.assertEqual(category, "auth")
        self.assertIn("[redacted]", detail)
        self.assertNotIn("x" * 28, detail)


class BrainCircuitIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()) / "provider.json"
        provider_health.reset_for_tests(self.tmp)

    def tearDown(self):
        provider_health.reset_for_tests()

    def test_nonzero_cli_failure_opens_shared_circuit(self):
        class Proc:
            returncode = 1

            async def communicate(self):
                return b'{"is_error":true,"result":"Usage limit reached"}', b""

            def kill(self):
                pass

        spawn = AsyncMock(return_value=Proc())
        brain = Brain(Config())
        with patch("ymir.brain.asyncio.create_subprocess_exec", spawn):
            with self.assertRaisesRegex(BrainError, "category=quota exit=1"):
                asyncio.run(brain._cc("hello", allowed_tools=[]))
            with self.assertRaisesRegex(BrainUnavailable, "circuit open"):
                asyncio.run(brain._cc("hello again", allowed_tools=[]))
        self.assertEqual(spawn.await_count, 1)


if __name__ == "__main__":
    unittest.main()
