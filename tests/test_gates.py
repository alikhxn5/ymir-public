"""Tests for the gates plugin — exposure deadlines and the weekly nudge.

Deterministic and offline: no network, no brain, no osascript. State is
redirected to a temp dir; time-dependent logic is exercised with explicit
timestamps (build_nag takes `now`; scheduled jobs are run with time.time
patched inside a with-block).

The contract these tests pin:
  - a fresh install seeds NOTHING: no gate list, no nudge text, no personal
    name anywhere in the module, and the shipped example config leaves the
    jobs off;
  - gates supplied by config.json (the owner's own, gitignored) land in the
    state file on first run and behave exactly as the old hard-coded list
    did: status, nags, done, push;
  - nags fire daily inside 7 days, Mondays inside 30, never for done gates;
  - the weekly nudge is a no-op with no text, and with text it reaches the
    OWNER only, only on its configured day, and never twice on one date.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_gates -v
"""

from __future__ import annotations

import asyncio
import json
import pathlib
import re
import tempfile
import time
import unittest
from unittest import mock

from ymir.events import Message
from ymir.plugins import gates as gates_mod
from ymir.plugins.base import Context
from ymir.plugins.gates import GatesPlugin

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
GATES_SRC = REPO_ROOT / "ymir" / "plugins" / "gates.py"


def _ts(y, mo, d, h=12) -> float:
    return time.mktime((y, mo, d, h, 0, 0, 0, 0, -1))


# 2026-08-02 is a Sunday, 2026-08-03 a Monday.
SUNDAY = _ts(2026, 8, 2, 20)
MONDAY = _ts(2026, 8, 3, 10)
TUESDAY = _ts(2026, 8, 4, 10)

# A made-up gate list, shaped exactly like the block an owner keeps in their
# gitignored config.json. Nothing here belongs to anyone.
SEED_CFG = [
    {"id": "publish-lib", "title": "publish the library", "due": "2026-08-08"},
    {"id": "first-10-apps", "title": "send the first 10 applications", "due": "2026-09-01"},
    {"id": "profile-refresh", "title": "finish the profile refresh", "due": "2026-08-24"},
]
CALL_TEXT = "Sunday: make the call you keep postponing."


class FakeTasks:
    async def run_sync(self, fn, *args, **kwargs):
        return fn(*args, **kwargs)


class FakeScheduler:
    def __init__(self):
        self.jobs = {}

    def register(self, name, run, every_hours=None, at_hour=None):
        self.jobs[name] = {"run": run, "every_hours": every_hours, "at_hour": at_hour}


class FakeIMessage:
    def __init__(self, chat_identifier="owner-chat"):
        self.chat_identifier = chat_identifier


class FakeConfig:
    def __init__(self, chat_identifier="owner-chat"):
        self.imessage = FakeIMessage(chat_identifier)


class NotifySink:
    def __init__(self):
        self.sent = []

    async def __call__(self, chat_id, reply):
        self.sent.append((chat_id, reply))


def make_ctx(extras=None, chat="owner-chat"):
    sink = NotifySink()
    ctx = Context(
        config=FakeConfig(chat),
        brain=None,
        memory=None,
        tasks=FakeTasks(),
        notify=sink,
        scheduler=FakeScheduler(),
        extras=extras or {},
    )
    return ctx, sink


class GatesBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self._orig = gates_mod.GATES_PATH
        gates_mod.GATES_PATH = pathlib.Path(self.tmp.name) / "gates.json"
        self.addCleanup(setattr, gates_mod, "GATES_PATH", self._orig)


class GatesCleanSourceTest(unittest.TestCase):
    """The repo ships nobody's to-do list. This is the test that holds it."""

    def test_seed_gates_and_call_text_are_empty(self):
        self.assertEqual(gates_mod.SEED_GATES, ())
        self.assertEqual(gates_mod.DEFAULT_CALL_TEXT, "")
        self.assertEqual(gates_mod._blank_state()["gates"], [])

    def test_no_dollar_amounts_or_personal_names_in_source(self):
        src = GATES_SRC.read_text()
        self.assertEqual([], re.findall(r"\$\s?-?\d", src),
                         "a literal dollar amount is hard-coded in gates.py")
        tokens = ["NVIDIA", "LinkedIn", "warden", "Alikhan", "Adeptti"]
        # Third-party names this guard watches for live OUTSIDE the tracked
        # tree — putting them here would ship the very strings the test
        # exists to keep out. data/gates_private_tokens.json (untracked, a
        # JSON list) supplies them on the owner's machines; a fresh clone
        # simply guards the generic set.
        extra = REPO_ROOT / "data" / "gates_private_tokens.json"
        if extra.exists():
            tokens += [str(t) for t in json.loads(extra.read_text())]
        for token in tokens:
            self.assertNotIn(token.lower(), src.lower(),
                             f"personal detail {token!r} is in gates.py")

    def test_example_config_ships_disabled_and_stripped(self):
        block = json.loads((REPO_ROOT / "config.example.json").read_text())["gates"]
        self.assertIs(block["enabled"], False)
        self.assertEqual(block["call_text"], "")
        self.assertEqual(block.get("seed_gates"), [])


class GatesEmptyTest(GatesBase):
    def test_first_load_seeds_nothing(self):
        state = gates_mod._load()
        self.assertEqual(state["gates"], [])
        self.assertEqual(gates_mod.build_nag(state, TUESDAY), "")

    def test_status_on_a_fresh_install_invites_a_first_gate(self):
        plugin = GatesPlugin()
        ctx, _ = make_ctx()
        msg = Message(chat_id="owner-chat", text="gates", source="imessage")
        reply = asyncio.run(plugin.handle(msg, {}, ctx))
        self.assertIn("nothing tracked", reply.text.lower())
        self.assertIn("gate add", reply.text)

    def test_daily_job_stays_quiet_with_no_gates(self):
        plugin = GatesPlugin()
        ctx, sink = make_ctx()
        asyncio.run(plugin.startup(ctx))
        job = ctx.scheduler.jobs["gates_daily"]["run"]
        with mock.patch("time.time", return_value=TUESDAY):
            asyncio.run(job())
        self.assertEqual(sink.sent, [])


class GatesConfigSeedTest(GatesBase):
    """With the list back in config.json, nothing about the plugin changed."""

    def test_config_seed_lands_in_state(self):
        state = gates_mod._load(gates_mod.seed_gates_from_config({"seed_gates": SEED_CFG}))
        ids = {g["id"] for g in state["gates"]}
        self.assertEqual(ids, {"publish-lib", "first-10-apps", "profile-refresh"})
        self.assertTrue(all(not g["done"] for g in state["gates"]))

    def test_seed_applies_on_first_run_only(self):
        seed = gates_mod.seed_gates_from_config({"seed_gates": SEED_CFG})
        gates_mod._save({"gates": [{"id": "kept", "title": "kept", "due": "2026-09-09",
                                    "done": False}], "call_last_date": ""})
        state = gates_mod._load(seed)  # the state file owns it from here on
        self.assertEqual([g["id"] for g in state["gates"]], ["kept"])

    def test_seed_entries_are_normalized_and_junk_dropped(self):
        seed = gates_mod.seed_gates_from_config({"seed_gates": [
            {"title": "no id given", "due": "2026-08-08"},
            {"nothing": "useful"},
            "not even a dict",
        ]})
        self.assertEqual(len(seed), 1)
        self.assertEqual(seed[0]["id"], "no-id-given")

    def test_no_seed_key_means_no_gates(self):
        self.assertEqual(gates_mod.seed_gates_from_config({}), ())
        self.assertEqual(gates_mod.seed_gates_from_config({"seed_gates": "nope"}), ())

    def test_seeded_status_done_and_push(self):
        plugin = GatesPlugin()
        ctx, _ = make_ctx(extras={"gates": {"seed_gates": SEED_CFG}})

        def handle(text):
            msg = Message(chat_id="owner-chat", text=text, source="imessage")
            return asyncio.run(plugin.handle(msg, {}, ctx))

        self.assertIn("publish the library", handle("gates").text)
        self.assertIn("shipped", handle("gate done publish library").text.lower())
        by_id = {g["id"]: g for g in gates_mod._load()["gates"]}
        self.assertTrue(by_id["publish-lib"]["done"])
        self.assertFalse(by_id["first-10-apps"]["done"])
        self.assertIn("2026-09-15", handle("gate push applications to 2026-09-15").text)
        self.assertEqual(gates_mod._load()["gates"][1]["due"], "2026-09-15")

    def test_seeded_daily_nag_goes_to_the_owner(self):
        plugin = GatesPlugin()
        ctx, sink = make_ctx(extras={"gates": {"seed_gates": SEED_CFG}})
        asyncio.run(plugin.startup(ctx))
        job = ctx.scheduler.jobs["gates_daily"]["run"]
        with mock.patch("time.time", return_value=_ts(2026, 8, 4, 9)):
            asyncio.run(job())
        self.assertEqual(len(sink.sent), 1)
        self.assertEqual(sink.sent[0][0], "owner-chat")
        self.assertIn("publish the library", sink.sent[0][1].text)


class GatesStateTest(GatesBase):
    def test_parse_date_forms(self):
        self.assertEqual(gates_mod._parse_date("2026-09-01"), "2026-09-01")
        # M/D already past this year rolls to next year
        now = _ts(2026, 8, 1)
        self.assertEqual(gates_mod._parse_date("9/15", now), "2026-09-15")
        self.assertEqual(gates_mod._parse_date("1/15", now), "2027-01-15")
        self.assertIsNone(gates_mod._parse_date("soonish"))

    def test_nag_policy_daily_weekly_silent(self):
        state = {
            "gates": [
                {"id": "a", "title": "due in 3", "due": "2026-08-07", "done": False},
                {"id": "b", "title": "due in 20", "due": "2026-08-24", "done": False},
                {"id": "c", "title": "far out", "due": "2026-12-01", "done": False},
                {"id": "d", "title": "done one", "due": "2026-08-05", "done": True},
            ],
            "call_last_date": "",
        }
        tuesday_nag = gates_mod.build_nag(state, TUESDAY)
        self.assertIn("due in 3", tuesday_nag)
        self.assertNotIn("due in 20", tuesday_nag)  # 8-30d waits for Monday
        self.assertNotIn("far out", tuesday_nag)
        self.assertNotIn("done one", tuesday_nag)

        monday_nag = gates_mod.build_nag(state, MONDAY)
        self.assertIn("due in 20", monday_nag)

        # nothing urgent, not Monday -> quiet day
        state["gates"] = [state["gates"][2]]
        self.assertEqual(gates_mod.build_nag(state, TUESDAY), "")

    def test_overdue_marks_and_nags(self):
        state = {"gates": [{"id": "x", "title": "late thing", "due": "2026-08-01",
                            "done": False}], "call_last_date": ""}
        nag = gates_mod.build_nag(state, TUESDAY)
        self.assertIn("overdue", nag.lower())


class GatesHandleTest(GatesBase):
    def setUp(self):
        super().setUp()
        self.plugin = GatesPlugin()

    def _handle(self, text, ctx=None):
        ctx = ctx or make_ctx()[0]
        msg = Message(chat_id="owner-chat", text=text, source="imessage")
        return asyncio.run(self.plugin.handle(msg, {}, ctx))

    def test_done_no_match(self):
        reply = self._handle("gate done flying car")
        self.assertIn("open gate", reply.text.lower())

    def test_add_and_push(self):
        reply = self._handle("gate add ship the blog by 2026-10-01")
        self.assertIn("2026-10-01", reply.text)
        reply = self._handle("gate push blog to 2026-10-15")
        self.assertIn("2026-10-15", reply.text)
        state = gates_mod._load()
        blog = [g for g in state["gates"] if "blog" in g["id"]][0]
        self.assertEqual(blog["due"], "2026-10-15")


class GatesStartupTest(GatesBase):
    def setUp(self):
        super().setUp()
        self.plugin = GatesPlugin()

    def test_daily_registers_but_the_nudge_needs_text(self):
        ctx, _ = make_ctx()
        asyncio.run(self.plugin.startup(ctx))
        self.assertIn("gates_daily", ctx.scheduler.jobs)
        self.assertNotIn("gates_weekly_call", ctx.scheduler.jobs)

    def test_blank_call_text_never_sends_a_blank_message(self):
        for text in ("", "   ", None):
            ctx, sink = make_ctx(extras={"gates": {"call_text": text}})
            asyncio.run(self.plugin.startup(ctx))
            self.assertNotIn("gates_weekly_call", ctx.scheduler.jobs)
            self.assertEqual(sink.sent, [])

    def test_disabled_registers_nothing(self):
        ctx, _ = make_ctx(extras={"gates": {"enabled": False}})
        asyncio.run(self.plugin.startup(ctx))
        self.assertEqual(ctx.scheduler.jobs, {})

    def test_call_disabled_keeps_the_daily_nag(self):
        ctx, _ = make_ctx(extras={"gates": {"call_enabled": False, "call_text": CALL_TEXT}})
        asyncio.run(self.plugin.startup(ctx))
        self.assertIn("gates_daily", ctx.scheduler.jobs)
        self.assertNotIn("gates_weekly_call", ctx.scheduler.jobs)

    def test_call_nudge_only_on_call_day_and_once(self):
        ctx, sink = make_ctx(extras={"gates": {"call_text": CALL_TEXT}})
        asyncio.run(self.plugin.startup(ctx))
        job = ctx.scheduler.jobs["gates_weekly_call"]["run"]

        with mock.patch("time.time", return_value=MONDAY):
            asyncio.run(job())
        self.assertEqual(sink.sent, [])  # Monday: not the day

        with mock.patch("time.time", return_value=SUNDAY):
            asyncio.run(job())
            asyncio.run(job())  # restart double-fire on the same date
        self.assertEqual(len(sink.sent), 1)
        chat, reply = sink.sent[0]
        self.assertEqual(chat, "owner-chat")
        self.assertEqual(reply.text, CALL_TEXT)

    def test_call_day_and_hour_are_configurable(self):
        ctx, sink = make_ctx(extras={"gates": {
            "call_text": CALL_TEXT, "call_day": 1, "call_hour": 7}})
        asyncio.run(self.plugin.startup(ctx))
        job = ctx.scheduler.jobs["gates_weekly_call"]
        self.assertEqual(job["at_hour"], 7)
        with mock.patch("time.time", return_value=SUNDAY):
            asyncio.run(job["run"]())
        self.assertEqual(sink.sent, [])
        with mock.patch("time.time", return_value=TUESDAY):
            asyncio.run(job["run"]())
        self.assertEqual(len(sink.sent), 1)


if __name__ == "__main__":
    unittest.main()
