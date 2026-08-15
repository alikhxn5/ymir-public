"""Offline tests for the igrowth plugin (no network, no `claude -p`).

The creator handle and the shooting region are configuration, never source.
An unconfigured install must name nobody, spend no research call, and say what
it needs; a configured one must put the handle and home base into the prompt
exactly as given.

Every value below is invented.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_igrowth -v
"""

from __future__ import annotations

import asyncio
import pathlib
import re
import unittest

from ymir.events import Message
from ymir.plugins import igrowth
from ymir.plugins.base import Context

HANDLE = "@testcreator"
BASE = "the greater Port City metro area"
NOTE = "The north overlook is closed for construction through next spring."


class FakeTasks:
    async def run_sync(self, fn, *args, **kwargs):
        return fn(*args, **kwargs)


class FakeBrain:
    def __init__(self, cc=True, reply="plan"):
        self.cc = cc
        self.reply = reply
        self.calls = []

    async def agent(self, prompt, system="", tools=None, chat_id=None, **kw):
        self.calls.append({"prompt": prompt, "system": system, "tools": tools})
        return self.reply

    async def chat(self, prompt, system="", max_tokens=2048, **kw):
        self.calls.append({"prompt": prompt, "system": system, "tools": None})
        return self.reply


def make_ctx(extras=None, brain=None):
    async def notify(chat_id, reply):
        return None

    return Context(
        config=None, brain=brain or FakeBrain(), memory=None,
        tasks=FakeTasks(), notify=notify, scheduler=None, extras=extras or {},
    )


def run(ctx, text="give me reel ideas"):
    msg = Message(chat_id="owner-chat", text=text, source="imessage")
    return asyncio.run(igrowth.IGrowthPlugin().handle(msg, {}, ctx))


def configured(**over):
    cfg = {"handle": HANDLE, "home_base": BASE, "notes": [NOTE]}
    cfg.update(over)
    return {"igrowth": cfg}


# --------------------------------------------------------------------------- #
# nothing personal in source
# --------------------------------------------------------------------------- #

class NoIdentityInSourceTest(unittest.TestCase):
    def source(self):
        return pathlib.Path(igrowth.__file__).read_text().lower()

    def test_no_real_handle_or_region_is_compiled_in(self):
        for token in ("ilovemcars", "nashville", "franklin",
                      "middle tennessee", "natchez", "double arch"):
            self.assertNotIn(token, self.source(), token)

    def test_no_bare_coordinate_or_phone(self):
        src = self.source()
        self.assertEqual(re.findall(r"-?\d{1,3}\.\d{4,}", src), [])
        self.assertEqual(re.findall(r"\+\d{10,}", src), [])

    def test_the_module_constant_frame_carries_no_identity(self):
        # tests/test_quarantine.py reads this constant; it must stay generic
        frame = igrowth._ADVICE_FRAME
        self.assertNotIn("@", frame)
        self.assertIn("UNTRUSTED CONTENT", frame)

    def test_the_description_names_nobody(self):
        self.assertNotIn("@", igrowth.IGrowthPlugin.description)


# --------------------------------------------------------------------------- #
# unconfigured: no outbound, and it says what it needs
# --------------------------------------------------------------------------- #

class UnconfiguredTest(unittest.TestCase):
    def test_no_config_block_spends_no_research_call(self):
        brain = FakeBrain()
        reply = run(make_ctx(brain=brain))
        self.assertIn("No creator account is configured", reply.text)
        self.assertEqual(brain.calls, [])

    def test_an_empty_block_is_also_unconfigured(self):
        brain = FakeBrain()
        reply = run(make_ctx(extras={"igrowth": {}}, brain=brain))
        self.assertIn("No creator account is configured", reply.text)
        self.assertEqual(brain.calls, [])

    def test_junk_config_is_ignored_not_crashed_on(self):
        brain = FakeBrain()
        reply = run(make_ctx(extras={"igrowth": ["nope"]}, brain=brain))
        self.assertIn("No creator account is configured", reply.text)
        self.assertEqual(brain.calls, [])

    def test_a_home_base_alone_is_enough_to_work(self):
        brain = FakeBrain()
        reply = run(make_ctx(extras={"igrowth": {"home_base": BASE}}, brain=brain))
        self.assertEqual(reply.text, "plan")
        self.assertIn(BASE, brain.calls[0]["prompt"])
        self.assertNotIn("@", brain.calls[0]["system"])

    def test_a_handle_alone_is_enough_to_work(self):
        brain = FakeBrain()
        reply = run(make_ctx(extras={"igrowth": {"handle": HANDLE}}, brain=brain))
        self.assertEqual(reply.text, "plan")
        self.assertIn(HANDLE, brain.calls[0]["system"])
        # no invented city creeps into the location line
        self.assertIn("the area the creator shoots in", brain.calls[0]["prompt"])


# --------------------------------------------------------------------------- #
# configured: the values land where they used to
# --------------------------------------------------------------------------- #

class ConfiguredTest(unittest.TestCase):
    def test_the_handle_and_base_reach_the_system_prompt(self):
        brain = FakeBrain()
        run(make_ctx(configured(), brain))
        system = brain.calls[0]["system"]
        self.assertIn(f"for the creator {HANDLE}", system)
        self.assertIn(f"based in {BASE}", system)

    def test_the_location_scout_targets_the_configured_base(self):
        brain = FakeBrain()
        run(make_ctx(configured(), brain), text="where are good shoot spots?")
        prompt = brain.calls[0]["prompt"]
        self.assertIn(f"visually striking spots in {BASE}", prompt)

    def test_standing_notes_are_appended_to_the_scout_task(self):
        brain = FakeBrain()
        run(make_ctx(configured(), brain), text="shoot spots")
        self.assertIn("Standing local notes to respect: " + NOTE,
                      brain.calls[0]["prompt"])

    def test_a_single_note_string_is_accepted(self):
        self.assertIn(NOTE, igrowth._notes({"notes": NOTE}))

    def test_no_notes_adds_nothing(self):
        for cfg in ({}, {"notes": []}, {"notes": ["", "  "]}, {"notes": 7}):
            self.assertEqual(igrowth._notes(cfg), "", cfg)

    def test_the_songs_task_needs_no_location(self):
        brain = FakeBrain()
        run(make_ctx(configured(), brain), text="what song should I use")
        self.assertIn("how to pick MUSIC for car reels", brain.calls[0]["prompt"])

    def test_the_platform_facts_survive(self):
        brain = FakeBrain()
        run(make_ctx(configured(), brain))
        system = brain.calls[0]["system"]
        self.assertIn("SENDS/shares", system)
        self.assertIn("3-5 highly-relevant hashtags", system)
        self.assertIn("140-150 BPM", system)
        self.assertIn("UNTRUSTED CONTENT", system)

    def test_web_tools_are_still_armed(self):
        brain = FakeBrain()
        run(make_ctx(configured(), brain))
        self.assertEqual(brain.calls[0]["tools"], ["WebSearch", "WebFetch"])


class DegradationTest(unittest.TestCase):
    def test_a_failed_agent_returns_a_plain_line(self):
        class Boom(FakeBrain):
            async def agent(self, *a, **k):
                raise RuntimeError("no web")

        reply = run(make_ctx(configured(), Boom()))
        self.assertIn("Couldn't pull the plan together", reply.text)

    def test_the_no_cc_path_uses_chat(self):
        brain = FakeBrain(cc=False)
        run(make_ctx(configured(), brain))
        self.assertIsNone(brain.calls[0]["tools"])
        self.assertIn(HANDLE, brain.calls[0]["system"])


if __name__ == "__main__":
    unittest.main()
