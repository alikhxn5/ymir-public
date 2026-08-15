"""Incremental, bounded background fact extraction tests."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from ymir.brain import BrainError
from ymir.plugins import facts
from ymir.plugins.facts import FactsPlugin


class _Memory:
    def __init__(self, chats):
        self.chats = chats
        self.limit = None

    def recent_chats(self, limit=10):
        self.limit = limit
        return list(self.chats)


def _ctx(chats, extras=None):
    return SimpleNamespace(memory=_Memory(chats), extras=extras or {})


class FactsIncrementalTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.state = Path(self.temp.name) / "facts-state.json"
        self.state_patch = mock.patch.object(facts, "STATE", self.state)
        self.state_patch.start()

    def tearDown(self) -> None:
        self.state_patch.stop()
        self.temp.cleanup()

    def test_only_changed_chats_are_processed_and_cursor_is_durable(self) -> None:
        plugin = FactsPlugin()
        seen = []

        async def extract(ctx, chat_id):
            seen.append(chat_id)

        plugin._extract_chat = extract
        chats = [
            {"chat_id": "unchanged", "source": "imessage", "last_ts": 10},
            {"chat_id": "changed", "source": "imessage", "last_ts": 20},
        ]
        self.state.write_text(json.dumps({"unchanged": 10, "changed": 19}))

        ctx = _ctx(chats)
        asyncio.run(plugin._extract_all(ctx))
        self.assertEqual(seen, ["changed"])
        self.assertEqual(ctx.memory.limit, facts._MAX_CHAT_CAP)
        self.assertEqual(json.loads(self.state.read_text())["changed"], 20)

        seen.clear()
        asyncio.run(plugin._extract_all(ctx))
        self.assertEqual(seen, [])

    def test_run_is_capped_and_guest_chats_are_skipped(self) -> None:
        plugin = FactsPlugin()
        seen = []

        async def extract(ctx, chat_id):
            seen.append(chat_id)

        plugin._extract_chat = extract
        chats = [
            {"chat_id": "guest:1", "source": "guest", "last_ts": 5},
            *[
                {"chat_id": f"chat-{i}", "source": "imessage", "last_ts": i + 10}
                for i in range(8)
            ],
        ]
        ctx = _ctx(chats, {"facts": {"extract_chat_cap": 3}})
        asyncio.run(plugin._extract_all(ctx))
        self.assertEqual(seen, ["chat-0", "chat-1", "chat-2"])

    def test_provider_failure_aborts_remaining_batch_without_advancing_cursor(self) -> None:
        plugin = FactsPlugin()
        seen = []

        async def extract(ctx, chat_id):
            seen.append(chat_id)
            raise BrainError("provider unavailable")

        plugin._extract_chat = extract
        ctx = _ctx([
            {"chat_id": "first", "source": "imessage", "last_ts": 10},
            {"chat_id": "second", "source": "imessage", "last_ts": 20},
        ])
        with self.assertRaises(BrainError):
            asyncio.run(plugin._extract_all(ctx))
        self.assertEqual(seen, ["first"])
        self.assertFalse(self.state.exists())

    def test_invalid_config_falls_back_to_safe_bounds(self) -> None:
        cfg = FactsPlugin()._cfg(_ctx([], {"facts": {
            "enabled": "false",
            "extract_every_hours": "not-a-number",
            "extract_chat_cap": 999,
        }}))
        self.assertTrue(cfg["enabled"])
        self.assertEqual(cfg["extract_every_hours"], 6)
        self.assertEqual(cfg["extract_chat_cap"], facts._MAX_CHAT_CAP)


if __name__ == "__main__":
    unittest.main()
