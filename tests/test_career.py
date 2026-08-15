"""Offline tests for the career plugin (no network, no `claude -p`).

The point of these: WHO the plugin is advising is configuration and long-term
facts, never source. The module must name nobody, an unconfigured install must
leak no invented profile into the prompt and must ask who it is helping, and a
configured profile must land in the system prompt verbatim.

Every profile value below is invented.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_career -v
"""

from __future__ import annotations

import asyncio
import pathlib
import re
import unittest

from ymir.events import Message
from ymir.plugins import career
from ymir.plugins.base import Context

PROFILE = {
    "name": "Jo Rivers",
    "school": "a State University Computer Science major",
    "grad": "spring 2030",
    "focus": "distributed systems",
    "target": "the Toronto area",
    "base": "Halifax",
    "assets": "(1) a published benchmark study; (2) an open-source scheduler.",
}


class FakeTasks:
    async def run_sync(self, fn, *args, **kwargs):
        return fn(*args, **kwargs)


class FakeBrain:
    def __init__(self, cc=True, reply="advice"):
        self.cc = cc
        self.reply = reply
        self.calls = []

    async def agent(self, prompt, system="", tools=None, chat_id=None, **kw):
        self.calls.append({"prompt": prompt, "system": system, "tools": tools,
                           "chat_id": chat_id})
        return self.reply

    async def chat(self, prompt, system="", max_tokens=2048, **kw):
        self.calls.append({"prompt": prompt, "system": system, "tools": None,
                           "chat_id": None})
        return self.reply


class FakeMemory:
    def __init__(self, rows=None, boom=None):
        self.rows = rows or []
        self.boom = boom

    def facts(self, chat_id, limit=200):
        if self.boom:
            raise self.boom
        return self.rows


def make_ctx(extras=None, brain=None, memory=None):
    async def notify(chat_id, reply):
        return None

    return Context(
        config=None, brain=brain or FakeBrain(), memory=memory,
        tasks=FakeTasks(), notify=notify, scheduler=None, extras=extras or {},
    )


def run(ctx, text="how do I get a job?", params=None):
    msg = Message(chat_id="owner-chat", text=text, source="imessage")
    return asyncio.run(career.CareerPlugin().handle(msg, params or {}, ctx))


# --------------------------------------------------------------------------- #
# nothing personal in source
# --------------------------------------------------------------------------- #

class NoIdentityInSourceTest(unittest.TestCase):
    def source(self):
        return pathlib.Path(career.__file__).read_text().lower()

    def test_no_real_identity_is_compiled_in(self):
        for token in ("makhamadaliev", "adeptti", "belmont", "surfs",
                      "msr 2026", "aidev", "bay area", "san francisco",
                      "nashville", "may 2027", "ymir —"):
            self.assertNotIn(token, self.source(), token)

    def test_no_bare_coordinate_or_handle(self):
        src = self.source()
        self.assertEqual(re.findall(r"-?\d{1,3}\.\d{4,}", src), [])
        self.assertEqual(re.findall(r"\+\d{10,}", src), [])

    def test_the_module_constant_frame_carries_no_profile(self):
        # tests/test_quarantine.py reads this constant; it must stay generic
        self.assertIn("for whoever is asking", career._FRAME)
        self.assertNotIn("The user is", career._FRAME)


# --------------------------------------------------------------------------- #
# unconfigured: general assistant that asks who it is helping
# --------------------------------------------------------------------------- #

class UnconfiguredTest(unittest.TestCase):
    def test_it_still_answers_and_asks_who_it_is_helping(self):
        brain = FakeBrain()
        reply = run(make_ctx(brain=brain))
        self.assertEqual(reply.text, "advice")
        system = brain.calls[0]["system"]
        self.assertIn("You have NOT been told who they are", system)
        self.assertIn("END by asking for those four details", system)

    def test_no_profile_sentence_is_invented(self):
        brain = FakeBrain()
        run(make_ctx(brain=brain))
        self.assertNotIn("The user is", brain.calls[0]["system"])

    def test_the_task_text_names_no_field_or_market(self):
        brain = FakeBrain()
        run(make_ctx(brain=brain), text="where should I apply?")
        prompt = brain.calls[0]["prompt"]
        self.assertIn("the market the user names", prompt)
        self.assertIn("the field the user names", prompt)

    def test_a_junk_config_block_is_ignored(self):
        brain = FakeBrain()
        run(make_ctx(extras={"career": "not a dict"}, brain=brain))
        self.assertIn("for whoever is asking", brain.calls[0]["system"])


# --------------------------------------------------------------------------- #
# configured: the profile comes back verbatim
# --------------------------------------------------------------------------- #

class ConfiguredTest(unittest.TestCase):
    def ctx(self, brain=None, **over):
        cfg = dict(PROFILE)
        cfg.update(over)
        return make_ctx(extras={"career": cfg}, brain=brain)

    def test_every_configured_value_reaches_the_call(self):
        brain = FakeBrain()
        run(self.ctx(brain), text="where should I apply?")
        both = brain.calls[0]["system"] + "\n" + brain.calls[0]["prompt"]
        for key, value in PROFILE.items():
            self.assertIn(value, both, key)
        self.assertIn("for this specific user", brain.calls[0]["system"])

    def test_the_profile_sentence_reads_correctly(self):
        self.assertEqual(
            career._profile(PROFILE, []),
            "The user is Jo Rivers, a State University Computer Science major,"
            " graduating spring 2030, targeting a role oriented toward"
            " distributed systems in the Toronto area. Real assets to feature:"
            " (1) a published benchmark study; (2) an open-source scheduler.",
        )

    def test_a_partial_profile_still_reads_correctly(self):
        self.assertEqual(
            career._profile({"focus": "robotics"}, []),
            "The user is the owner of this assistant, targeting a role oriented"
            " toward robotics.",
        )

    def test_grad_date_and_base_shape_the_job_task(self):
        brain = FakeBrain()
        run(self.ctx(brain), text="where should I apply?")
        prompt = brain.calls[0]["prompt"]
        self.assertIn("referrals from a Halifax base", prompt)
        self.assertIn("for a spring 2030 grad", prompt)
        self.assertIn("the Toronto area", prompt)

    def test_focus_routing_still_works(self):
        for text, marker in (("fix my linkedin", "LinkedIn"),
                             ("review my resume", "resume guidance"),
                             ("where should I apply", "job-search plan"),
                             ("what's my plan", "full plan")):
            brain = FakeBrain()
            run(self.ctx(brain), text=text)
            self.assertIn(marker, brain.calls[0]["prompt"], text)

    def test_the_routed_intent_overrides_the_keyword_guess(self):
        brain = FakeBrain()
        run(self.ctx(brain), text="help", params={"intent": "resume"})
        self.assertIn("resume guidance", brain.calls[0]["prompt"])


# --------------------------------------------------------------------------- #
# facts memory
# --------------------------------------------------------------------------- #

class FactsTest(unittest.TestCase):
    def rows(self):
        return [
            {"subject": "user", "predicate": "studies", "value": "computer science"},
            {"subject": "user", "predicate": "graduates", "value": "spring 2030"},
            {"subject": "sister", "predicate": "birthday is", "value": "March 3"},
            {"subject": "user", "predicate": "allergic to", "value": "peanuts"},
        ]

    def test_only_career_shaped_owner_facts_are_pulled(self):
        ctx = make_ctx(memory=FakeMemory(self.rows()))
        got = career._facts(ctx, "owner-chat")
        self.assertEqual(got, ["user studies computer science",
                               "user graduates spring 2030"])

    def test_unrelated_and_third_party_facts_stay_out(self):
        ctx = make_ctx(memory=FakeMemory(self.rows()))
        joined = " ".join(career._facts(ctx, "owner-chat"))
        self.assertNotIn("peanuts", joined)     # not career-shaped
        self.assertNotIn("March 3", joined)     # not about the owner

    def test_facts_land_in_the_profile_when_config_is_empty(self):
        brain = FakeBrain()
        ctx = make_ctx(brain=brain, memory=FakeMemory(self.rows()))
        run(ctx)
        system = brain.calls[0]["system"]
        self.assertIn("Also on file: user studies computer science", system)
        self.assertIn("for this specific user", system)

    def test_no_memory_and_no_chat_id_are_both_safe(self):
        self.assertEqual(career._facts(make_ctx(), "owner-chat"), [])
        self.assertEqual(
            career._facts(make_ctx(memory=FakeMemory(self.rows())), None), [])

    def test_a_broken_memory_never_breaks_the_reply(self):
        ctx = make_ctx(memory=FakeMemory(boom=RuntimeError("db gone")))
        self.assertEqual(career._facts(ctx, "owner-chat"), [])

    def test_the_fact_slice_is_bounded(self):
        rows = [{"subject": "user", "predicate": "researched", "value": "x" * 500}
                for _ in range(50)]
        got = career._facts(make_ctx(memory=FakeMemory(rows)), "owner-chat")
        self.assertEqual(len(got), career._MAX_FACTS)
        self.assertTrue(all(len(g) <= career._FACT_CHARS for g in got))


# --------------------------------------------------------------------------- #
# degradation
# --------------------------------------------------------------------------- #

class DegradationTest(unittest.TestCase):
    def test_a_failed_agent_returns_a_plain_line(self):
        class Boom(FakeBrain):
            async def agent(self, *a, **k):
                raise RuntimeError("no web")

        reply = run(make_ctx(brain=Boom()))
        self.assertIn("Couldn't pull the career plan", reply.text)

    def test_the_no_cc_path_uses_chat_with_the_same_frame(self):
        brain = FakeBrain(cc=False)
        run(make_ctx(extras={"career": PROFILE}, brain=brain))
        self.assertIsNone(brain.calls[0]["tools"])   # chat(), not agent()
        self.assertIn("Jo Rivers", brain.calls[0]["system"])


if __name__ == "__main__":
    unittest.main()
