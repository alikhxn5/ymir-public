"""Max-backend regression for the litreview summarizer."""

from __future__ import annotations

import asyncio
import json
import unittest
from types import SimpleNamespace

from ymir.plugins.litreview import LitReviewPlugin


class LitReviewMaxTest(unittest.TestCase):
    def test_max_backend_uses_a_tool_free_agent_call(self):
        class Brain:
            cc = True

            def __init__(self):
                self.kw = None

            async def agent(self, prompt, **kw):
                self.kw = kw
                return json.dumps({
                    "title": "Paper",
                    "authors": ["A. Author"],
                    "rqs": ["What works?"],
                    "methods": "Experiment",
                    "datasets": "Sample",
                    "findings": "It worked",
                    "summary": "Short summary",
                })

            async def _call(self, *a, **kw):
                raise AssertionError("raw API loop called on Max backend")

        brain = Brain()
        result = asyncio.run(
            LitReviewPlugin._summarize(
                SimpleNamespace(brain=brain), "paper body"))
        self.assertEqual(result["title"], "Paper")
        self.assertEqual(brain.kw["tools"], [])
        self.assertFalse(brain.kw["owner_facts"])


if __name__ == "__main__":
    unittest.main()
