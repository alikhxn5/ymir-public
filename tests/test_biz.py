"""Offline tests for ymir.plugins.biz (ported from jarvis tests/test_biz.py).

No network. We stub ctx.brain._call so the whole tool loop can be exercised
deterministically. The focus mirrors the jarvis audit:

  * READ/DRAFT-ONLY: the tool registry exposes no Shopify/write/spend
    capability and never references the Shopify write methods.
  * tool schemas are valid and 1:1 with the implementations.
  * graceful degradation when the commerce module is unavailable.
  * handle() never raises out to the dispatcher, even if a tool blows up.
  * the three intents (profit/sourcing/csuite) each return plain text.

(jarvis's usage-cap and API-key gates now live in Ymir's router/brain, so
those jarvis tests have no per-plugin equivalent here.)

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_biz -v
"""

from __future__ import annotations

import asyncio
import json
import unittest

from ymir.config import Config
from ymir.events import Message, Reply
from ymir.plugins import biz


def _msg(text: str = "hi") -> Message:
    return Message(chat_id="chat-1", text=text, source="web")


def _final_text(text: str):
    """A fake Anthropic response that ends the loop with a plain-text answer."""
    return {"stop_reason": "end_turn", "content": [{"type": "text", "text": text}]}


class FakeBrain:
    """Scriptable stand-in for ymir.brain.Brain._call."""

    def __init__(self, script):
        # script: callable(step_number, messages) -> response dict (may raise)
        self.script = script
        self.calls = 0

    async def _call(self, model, messages, system="", tools=None,
                    tool_choice=None, max_tokens=1024):
        self.calls += 1
        return self.script(self.calls, messages)


class FakeCtx:
    """Duck-typed plugins.base.Context: only what the biz plugin touches."""

    def __init__(self, brain):
        self.config = Config()
        self.brain = brain
        self.extras = {}


def _handle(script, text="hi", params=None):
    plugin = biz.BizPlugin()
    brain = FakeBrain(script)
    ctx = FakeCtx(brain)
    reply = asyncio.run(plugin.handle(_msg(text), params or {}, ctx))
    return reply, brain


class ToolRegistryTests(unittest.TestCase):
    def test_impls_and_schemas_are_one_to_one(self):
        impl_names = set(biz._TOOL_IMPLS)
        schema_names = {t["name"] for t in biz._TOOLS}
        self.assertEqual(impl_names, schema_names)

    def test_every_schema_is_well_formed(self):
        for t in biz._TOOLS:
            self.assertIn("name", t)
            self.assertIn("description", t)
            sch = t["input_schema"]
            self.assertEqual(sch.get("type"), "object")
            self.assertIn("properties", sch)
            self.assertIsInstance(sch["properties"], dict)
            # required keys (if any) must be declared properties
            for r in sch.get("required", []):
                self.assertIn(r, sch["properties"], f"{t['name']}.{r}")

    def test_no_write_capability_exposed(self):
        # No tool name implies a mutating Shopify/commerce action. We match on
        # whole underscore-separated tokens so benign names like "reorder_point"
        # (pure inventory math) and "breakeven_units" are not false positives.
        banned_tokens = {"update", "set", "checkout", "delete", "publish",
                         "spend", "pay", "buy", "purchase"}
        banned_prefixes = ("create",)
        for n in biz._TOOL_IMPLS:
            tokens = set(n.split("_"))
            self.assertFalse(
                tokens & banned_tokens,
                f"tool {n!r} looks like a write/spend capability",
            )
            self.assertFalse(
                n.startswith(banned_prefixes),
                f"tool {n!r} looks like a create/write capability",
            )

    def test_source_never_references_shopify_writes(self):
        import inspect

        src = inspect.getsource(biz)
        for w in ("update_variant_price", "create_draft_product", "set_inventory"):
            self.assertNotIn(w, src, f"biz.py must not reference write method {w}")


class CommerceToolTests(unittest.TestCase):
    def test_landed_unit_cost_happy_path(self):
        out = json.loads(biz.tool_landed_unit_cost(
            {"unit_cost": 4, "qty": 100, "freight_total": 100, "duty_rate": 0.05}))
        self.assertAlmostEqual(out["per_unit"], 4 + 1 + 0.2)

    def test_commerce_tool_never_raises_on_bad_args(self):
        # qty<=0 raises ValueError inside commerce; the tool must catch it and
        # surface the clean message (no traceback, never raises).
        out = biz.tool_landed_unit_cost({"unit_cost": "junk", "qty": 0})
        self.assertIsInstance(out, str)
        self.assertIn("landed_unit_cost", out)
        self.assertIn("qty must be > 0", out)

    def test_value_error_messages_are_consistent_across_commerce_tools(self):
        # landed_unit_cost / roi_pct / eoq surface ValueError with the same
        # "<tool>: <msg>" shape as price_for_margin (no "error" noise).
        cases = [
            (biz.tool_landed_unit_cost, {"unit_cost": 1, "qty": 0}, "landed_unit_cost: "),
            (biz.tool_roi_pct, {"gross_profit": 10, "investment": 0}, "roi_pct: "),
            (biz.tool_eoq,
             {"annual_units": 100, "order_cost": 5, "holding_cost_per_unit": 0}, "eoq: "),
            (biz.tool_price_for_margin,
             {"landed_unit": 10, "target_margin_pct": 200}, "price_for_margin: "),
        ]
        for fn, args, prefix in cases:
            out = fn(args)
            self.assertIsInstance(out, str)
            self.assertTrue(out.startswith(prefix), f"{fn.__name__}: {out!r}")
            # the clean ValueError path must NOT include the generic " error:" tag
            self.assertNotIn(" error:", out, f"{fn.__name__}: {out!r}")

    def test_commerce_unavailable_is_graceful(self):
        orig = biz._commerce
        biz._commerce = lambda: None  # type: ignore[assignment]
        try:
            self.assertEqual(biz.tool_eoq({}), biz._commerce_unavailable())
        finally:
            biz._commerce = orig  # type: ignore[assignment]


class HandlerTests(unittest.TestCase):
    def test_max_backend_never_calls_the_disabled_raw_api_loop(self):
        class MaxBrain:
            cc = True

            def __init__(self):
                self.kw = None

            async def agent(self, prompt, **kw):
                self.kw = kw
                return "auditable answer"

            async def _call(self, *a, **kw):
                raise AssertionError("raw API loop called on Max backend")

        brain = MaxBrain()
        reply = asyncio.run(
            biz.BizPlugin().handle(
                _msg("margin on a $20 item"), {"intent": "profit"},
                FakeCtx(brain)))
        self.assertEqual(reply.text, "auditable answer")
        self.assertEqual(brain.kw["tools"], [])
        self.assertIn("landed unit", brain.kw["system"])

    def test_all_three_intents_return_plain_text(self):
        for intent in ("profit", "sourcing", "csuite"):
            reply, brain = _handle(lambda n, m: _final_text("done"),
                                   params={"intent": intent})
            self.assertIsInstance(reply, Reply)
            self.assertEqual(reply.text, "done")

    def test_intent_guide_is_appended_to_prompt(self):
        seen = {}

        def _script(n, messages):
            seen["intro"] = messages[0]["content"]
            return _final_text("ok")

        _handle(_script, text="margins please", params={"intent": "sourcing"})
        self.assertIn("Task type: SOURCING", seen["intro"])
        self.assertIn("margins please", seen["intro"])

    def test_handle_never_raises_when_brain_throws(self):
        def _boom(n, m):
            raise RuntimeError("kaboom")

        reply, _ = _handle(_boom)
        self.assertIsInstance(reply, Reply)
        self.assertIn("error", reply.text.lower())

    def test_tool_loop_survives_a_crashing_tool(self):
        # First turn: model asks for a tool; second turn: it answers, and a
        # tool_result must have been appended for the previous turn.
        def _script(n, messages):
            if n == 1:
                return {
                    "stop_reason": "tool_use",
                    "content": [{"type": "tool_use", "id": "t1",
                                 "name": "landed_unit_cost",
                                 "input": {"unit_cost": 1, "qty": 1}}],
                }
            last = messages[-1]["content"]
            assert last and last[0]["type"] == "tool_result"
            return _final_text("after tool")

        reply, brain = _handle(_script)
        self.assertEqual(reply.text, "after tool")
        self.assertEqual(brain.calls, 2)

    def test_unknown_tool_does_not_crash_loop(self):
        def _script(n, messages):
            if n == 1:
                return {
                    "stop_reason": "tool_use",
                    "content": [{"type": "tool_use", "id": "t1",
                                 "name": "does_not_exist", "input": {}}],
                }
            return _final_text("recovered")

        reply, _ = _handle(_script)
        self.assertEqual(reply.text, "recovered")

    def test_tool_use_with_no_tool_block_falls_back_to_text(self):
        # Edge-case: stop_reason=='tool_use' but the content has NO tool_use
        # block (only text). We must NOT post an empty user content array
        # (which the API rejects with 400) — fall back to the assistant text.
        def _script(n, messages):
            return {
                "stop_reason": "tool_use",
                "content": [{"type": "text", "text": "partial answer"}],
            }

        reply, brain = _handle(_script)
        # one call only: we returned the text instead of looping
        self.assertEqual(brain.calls, 1)
        self.assertEqual(reply.text, "partial answer")

    def test_tool_use_with_no_block_and_no_text_returns_friendly(self):
        def _script(n, messages):
            return {"stop_reason": "tool_use",
                    "content": [{"type": "thinking", "thinking": "..."}]}

        reply, _ = _handle(_script)
        self.assertIsInstance(reply, Reply)
        self.assertTrue(reply.text.strip())
        self.assertIn("could not complete", reply.text.lower())

    def test_step_cap_returns_friendly_message(self):
        def _script(n, messages):
            return {
                "stop_reason": "tool_use",
                "content": [{"type": "tool_use", "id": f"t{n}",
                             "name": "roi_pct",
                             "input": {"gross_profit": 1, "investment": 1}}],
            }

        reply, brain = _handle(_script)
        self.assertIn("ran out of steps", reply.text)
        self.assertEqual(brain.calls, Config().limits.agent_max_steps)


class IntentGuessTests(unittest.TestCase):
    def test_guesses(self):
        self.assertEqual(biz._guess_intent("find a supplier for mugs"), "sourcing")
        self.assertEqual(biz._guess_intent("give me the c-suite brief"), "csuite")
        self.assertEqual(biz._guess_intent("what margin at $30?"), "profit")


if __name__ == "__main__":
    unittest.main()
