"""Tests for reply_guard — the checks a reply passes at the send seam.

Two layers, both config-gated through `extras["reply_guard"]` and both
best-effort by design (a broken guard must never eat a real answer):

  * VALIDATORS: deterministic, zero-token regex checks on the outbound text.
    `shadow` logs hits and changes nothing; `enforce` swaps the reply for a
    blocked notice — but ONLY for the high-confidence credential rules, so a
    sentence like "the wifi password: hunter2" can never eat a real answer.
  * SHADOW JUDGE: a sampled, capped, after-send quality verdict via the
    tool-free kernel verify pass, logged to a jsonl for offline review. It
    never gates delivery, never runs on ephemeral replies, and never runs on
    error replies.

The wiring tests drive a REAL Dispatcher with a real Memory on a temp
database, mirroring tests/test_router.py: what reaches send() and what lands
in memory.db are the surfaces that matter, not mock call counts.

Fully offline: no network, no `claude -p`. The judge brain is a fake that
returns canned JSON.

Run:  cd ~/ymir && bash scripts/test.sh -p 'test_reply_guard.py'
"""

from __future__ import annotations

import asyncio
import json
import pathlib
import tempfile
import unittest
from dataclasses import dataclass, field

from ymir import reply_guard
from ymir.events import Message, Reply
from ymir.memory import Memory
from ymir.plugins.base import Context, Plugin
from ymir.reply_guard import Guard, GuardCfg, check_text
from ymir.router import Dispatcher

# Credential fixtures are ASSEMBLED, never written down. This file is tracked,
# and tests/test_publishable.py scans every tracked file for key shapes — a
# guard whose own tests publish a credential shape would be a poor advert for
# itself. Splitting each literal keeps that scanner honest while the runtime
# values stay exactly what the validators must catch.
SECRET = "sk-" + "ant-api03-" + "FAKE" * 6 + "-000000"
AWS_KEY = "AKIA" + "IOSFODNN7EXAMPLE"
GITHUB_TOKEN = "ghp_" + "ABCDEFGHIJKLMNOPQRSTUVWXYZ" + "12345678"
PRIVATE_KEY = "-----BEGIN RSA PRIVATE " + "KEY-----\nMII..."
SLACK_TOKEN = "xox" + "b-123456789012-abcdefghijklmnop"
JWT = "eyJ" + "hbGciOiJIUzI1NiJ9." + "eyJ" + "zdWIiOiIxMjM0NTY3ODkwIn0.x"


class InlineTasks:
    """run_sync that executes inline — the guard's only tasks dependency."""

    async def run_sync(self, fn, *args, **kwargs):
        return fn(*args, **kwargs)


def run(coro):
    return asyncio.run(coro)


# --------------------------------------------------------------------------- #
# config parsing — bad config must yield defaults, never an exception
# --------------------------------------------------------------------------- #

class CfgTest(unittest.TestCase):
    def test_defaults_are_shadow_validators_and_judge_off(self):
        cfg = GuardCfg.from_extras({})
        self.assertEqual(cfg.validators_mode, "shadow")
        self.assertEqual(cfg.judge_mode, "off")

    def test_explicit_block_parses(self):
        cfg = GuardCfg.from_extras({"reply_guard": {
            "validators": {"mode": "enforce"},
            "judge": {"mode": "shadow", "sample": 0.5, "daily_cap": 5,
                      "min_chars": 100},
        }})
        self.assertEqual(cfg.validators_mode, "enforce")
        self.assertEqual(cfg.judge_mode, "shadow")
        self.assertEqual(cfg.judge_sample, 0.5)
        self.assertEqual(cfg.judge_daily_cap, 5)
        self.assertEqual(cfg.judge_min_chars, 100)

    def test_garbage_config_yields_defaults_not_exceptions(self):
        for bad in ("nonsense", 7, ["list"], {"validators": "x"},
                    {"judge": {"sample": "many"}}, None):
            cfg = GuardCfg.from_extras({"reply_guard": bad})
            self.assertEqual(cfg.validators_mode, "shadow")
            self.assertEqual(cfg.judge_mode, "off")

    def test_unknown_modes_fall_back_to_safe_values(self):
        cfg = GuardCfg.from_extras({"reply_guard": {
            "validators": {"mode": "yolo"}, "judge": {"mode": "enforce"},
        }})
        self.assertEqual(cfg.validators_mode, "shadow")
        # the judge has no enforce mode — it must never gate delivery
        self.assertEqual(cfg.judge_mode, "off")

    def test_one_bad_judge_field_never_downgrades_the_validators(self):
        """A typo in a judge number must not silently turn enforce off.

        Parsing every field under one try meant `daily_cap: "unlimited"`
        threw before the validators mode was returned, so the whole block
        fell back to defaults and enforce quietly became shadow. The
        validators are the security layer; a judge typo must not touch them.
        """
        cfg = GuardCfg.from_extras({"reply_guard": {
            "validators": {"mode": "enforce"},
            "judge": {"mode": "shadow", "sample": 0.5,
                      "daily_cap": "unlimited", "min_chars": 100},
        }})
        self.assertEqual(cfg.validators_mode, "enforce")
        # the one bad field falls back on its own, the good ones survive
        self.assertEqual(cfg.judge_daily_cap, 15)
        self.assertEqual(cfg.judge_mode, "shadow")
        self.assertEqual(cfg.judge_sample, 0.5)
        self.assertEqual(cfg.judge_min_chars, 100)

    def test_each_numeric_field_falls_back_independently(self):
        for bad_field in ("sample", "daily_cap", "min_chars"):
            judge = {"mode": "shadow", "sample": 0.5, "daily_cap": 5,
                     "min_chars": 100}
            judge[bad_field] = object()
            cfg = GuardCfg.from_extras({"reply_guard": {
                "validators": {"mode": "enforce"}, "judge": judge,
            }})
            with self.subTest(bad_field=bad_field):
                self.assertEqual(cfg.validators_mode, "enforce")
                self.assertEqual(cfg.judge_mode, "shadow")
                # every field other than the bad one keeps its configured value
                if bad_field != "sample":
                    self.assertEqual(cfg.judge_sample, 0.5)
                if bad_field != "daily_cap":
                    self.assertEqual(cfg.judge_daily_cap, 5)
                if bad_field != "min_chars":
                    self.assertEqual(cfg.judge_min_chars, 100)

    def test_a_bad_validators_mode_does_not_wipe_the_judge_block(self):
        cfg = GuardCfg.from_extras({"reply_guard": {
            "validators": {"mode": object()},
            "judge": {"mode": "shadow", "sample": 0.25},
        }})
        self.assertEqual(cfg.validators_mode, "shadow")
        self.assertEqual(cfg.judge_mode, "shadow")
        self.assertEqual(cfg.judge_sample, 0.25)


# --------------------------------------------------------------------------- #
# validators — pure text checks
# --------------------------------------------------------------------------- #

class CheckTextTest(unittest.TestCase):
    def test_flags_each_credential_shape(self):
        cases = {
            "anthropic-key": f"here you go: {SECRET}",
            "aws-key": f"the key is {AWS_KEY} btw",
            "github-token": f"use {GITHUB_TOKEN}",
            "slack-token": f"token {SLACK_TOKEN}",
            "private-key": PRIVATE_KEY,
            "jwt": JWT,
            "password-pair": "your password: hunter2hunter2",
        }
        for rule, text in cases.items():
            hits = check_text(text)
            self.assertIn(rule, [h["rule"] for h in hits], f"missed {rule}")

    def test_clean_text_has_no_findings(self):
        self.assertEqual(check_text(
            "Your 3pm moved to 4. The AKIA thing you asked about is an AWS "
            "key prefix, and sk8er is not a secret."
        ), [])

    def test_findings_never_contain_the_secret_itself(self):
        hits = check_text(f"{SECRET} and {AWS_KEY}")
        dumped = json.dumps(hits)
        self.assertNotIn(SECRET, dumped)
        self.assertNotIn(AWS_KEY, dumped)


# --------------------------------------------------------------------------- #
# Guard.inspect — shadow logs, enforce blocks, off is inert
# --------------------------------------------------------------------------- #

class _GuardBase(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.data = pathlib.Path(self.tmpdir.name)
        self.addCleanup(self.tmpdir.cleanup)
        self.tasks = InlineTasks()

    def guard(self, **kw):
        return Guard(GuardCfg(**kw), data_dir=self.data)

    def hits_logged(self):
        p = self.data / reply_guard.GUARD_LOG
        if not p.exists():
            return []
        return [json.loads(l) for l in p.read_text().splitlines() if l.strip()]


class InspectTest(_GuardBase):
    def test_shadow_mode_logs_but_never_touches_the_reply(self):
        g = self.guard(validators_mode="shadow")
        original = Reply(text=f"sure: {SECRET}")
        out = run(g.inspect(original, "chat", "chat", self.tasks))
        self.assertIs(out, original)
        logged = self.hits_logged()
        self.assertEqual(len(logged), 1)
        self.assertEqual(logged[0]["rules"], ["anthropic-key"])
        self.assertFalse(logged[0]["blocked"])
        self.assertNotIn(SECRET, json.dumps(logged))

    def test_enforce_mode_blocks_credentials_and_drops_the_secret(self):
        g = self.guard(validators_mode="enforce")
        out = run(g.inspect(Reply(text=f"key: {SECRET}", files=["/x.txt"]),
                            "chat", "chat", self.tasks))
        self.assertNotIn(SECRET, out.text)
        self.assertIn("reply_guard", out.text)  # says who blocked it
        self.assertEqual(out.files, [])         # a file could carry the leak
        self.assertTrue(self.hits_logged()[0]["blocked"])

    def test_enforce_mode_never_blocks_on_low_confidence_rules(self):
        # "password: …" is informational: shadow-log it, send it anyway.
        g = self.guard(validators_mode="enforce")
        original = Reply(text="your wifi password: hunter2hunter2")
        out = run(g.inspect(original, "chat", "chat", self.tasks))
        self.assertIs(out, original)
        self.assertFalse(self.hits_logged()[0]["blocked"])

    def test_enforce_mode_leaves_clean_replies_alone(self):
        g = self.guard(validators_mode="enforce")
        original = Reply(text="all clear, nothing sensitive here")
        out = run(g.inspect(original, "chat", "chat", self.tasks))
        self.assertIs(out, original)
        self.assertEqual(self.hits_logged(), [])

    def test_off_mode_is_inert(self):
        g = self.guard(validators_mode="off")
        original = Reply(text=f"key: {SECRET}")
        out = run(g.inspect(original, "chat", "chat", self.tasks))
        self.assertIs(out, original)
        self.assertEqual(self.hits_logged(), [])


# --------------------------------------------------------------------------- #
# judge eligibility — sampled, capped, and never on the wrong replies
# --------------------------------------------------------------------------- #

class ShouldJudgeTest(_GuardBase):
    def msg(self):
        return Message(chat_id="owner", text="how do markets look", source="im")

    def long_reply(self):
        return Reply(text="a genuinely long answer " * 20)

    def test_eligible_when_shadow_sampled_and_long_enough(self):
        g = self.guard(judge_mode="shadow", judge_sample=1.0)
        self.assertTrue(run(g.should_judge(self.msg(), self.long_reply(),
                                           "chat", self.tasks)))

    def test_never_when_mode_off(self):
        g = self.guard(judge_mode="off", judge_sample=1.0)
        self.assertFalse(run(g.should_judge(self.msg(), self.long_reply(),
                                            "chat", self.tasks)))

    def test_never_below_min_chars(self):
        g = self.guard(judge_mode="shadow", judge_sample=1.0,
                       judge_min_chars=100)
        self.assertFalse(run(g.should_judge(self.msg(), Reply(text="short"),
                                            "chat", self.tasks)))

    def test_never_on_ephemeral_or_error_replies(self):
        g = self.guard(judge_mode="shadow", judge_sample=1.0)
        eph = Reply(text="x" * 500, ephemeral=True)
        err = Reply(text="⚠️ chat failed. " + "x" * 500)
        self.assertFalse(run(g.should_judge(self.msg(), eph, "chat", self.tasks)))
        self.assertFalse(run(g.should_judge(self.msg(), err, "chat", self.tasks)))

    def test_sampling_zero_never_judges(self):
        g = self.guard(judge_mode="shadow", judge_sample=0.0)
        self.assertFalse(run(g.should_judge(self.msg(), self.long_reply(),
                                            "chat", self.tasks)))

    def test_never_judges_a_reply_that_has_validator_findings(self):
        """The judge's `gap` is free text and lands in the log verbatim.

        The validator findings carry only a match LENGTH so a log can never
        re-leak what it found. The judge has no such discipline: it is handed
        the full reply and writes up to 400 chars of prose about it, so a
        verdict like `quotes the key sk-ant-… without explaining it` puts the
        secret straight back on disk. Length-only redaction upstream cannot
        help. So a reply with any finding is simply never judged.
        """
        g = self.guard(judge_mode="shadow", judge_sample=1.0)
        leaky = Reply(text=f"here is the key you asked for: {SECRET} " + "x" * 400)
        self.assertFalse(run(g.should_judge(self.msg(), leaky, "chat",
                                            self.tasks)))

    def test_skipping_a_leaky_reply_does_not_spend_a_cap_slot(self):
        g = self.guard(judge_mode="shadow", judge_sample=1.0, judge_daily_cap=1)
        leaky = Reply(text=f"key: {SECRET} " + "x" * 400)
        self.assertFalse(run(g.should_judge(self.msg(), leaky, "chat",
                                            self.tasks)))
        # the one slot is still there for a reply that deserves it
        self.assertTrue(run(g.should_judge(self.msg(), self.long_reply(),
                                           "chat", self.tasks)))

    def test_the_finding_gate_is_independent_of_validator_mode(self):
        # validators off still must not let a secret reach the judge log
        for mode in ("off", "shadow", "enforce"):
            g = self.guard(judge_mode="shadow", judge_sample=1.0,
                           validators_mode=mode)
            leaky = Reply(text=f"key: {SECRET} " + "x" * 400)
            with self.subTest(validators_mode=mode):
                self.assertFalse(run(g.should_judge(self.msg(), leaky, "chat",
                                                    self.tasks)))

    def test_low_confidence_findings_also_block_the_judge(self):
        # password-pair never BLOCKS a reply, but it must still never be
        # handed to the judge — the gap string would quote the password.
        g = self.guard(judge_mode="shadow", judge_sample=1.0)
        leaky = Reply(text="your wifi password: hunter2hunter2 " + "x" * 400)
        self.assertFalse(run(g.should_judge(self.msg(), leaky, "chat",
                                            self.tasks)))

    def test_daily_cap_stops_consuming_and_persists_on_disk(self):
        g = self.guard(judge_mode="shadow", judge_sample=1.0, judge_daily_cap=2)
        for _ in range(2):
            self.assertTrue(run(g.should_judge(self.msg(), self.long_reply(),
                                               "chat", self.tasks)))
        self.assertFalse(run(g.should_judge(self.msg(), self.long_reply(),
                                            "chat", self.tasks)))
        # a fresh Guard over the same data_dir sees the spent cap
        g2 = self.guard(judge_mode="shadow", judge_sample=1.0, judge_daily_cap=2)
        self.assertFalse(run(g2.should_judge(self.msg(), self.long_reply(),
                                             "chat", self.tasks)))


# --------------------------------------------------------------------------- #
# the judge itself — verdicts land in the jsonl, failures stay silent
# --------------------------------------------------------------------------- #

class JudgeBrain:
    """Tool-free judge double: returns canned verdict JSON."""

    def __init__(self, raw='{"ok": true, "gap": ""}'):
        self.raw = raw
        self.calls = []

    async def judge(self, prompt, system="", max_tokens=1024, chat_id=None):
        self.calls.append(prompt)
        return self.raw


class JudgeTest(_GuardBase):
    def verdicts(self):
        p = self.data / reply_guard.JUDGE_LOG
        if not p.exists():
            return []
        return [json.loads(l) for l in p.read_text().splitlines() if l.strip()]

    def test_verdict_row_lands_with_intent_and_ok(self):
        g = self.guard(judge_mode="shadow")
        brain = JudgeBrain('{"ok": false, "gap": "no source for the number"}')
        run(g.judge(brain, Message(chat_id="o", text="q", source="im"),
                    Reply(text="a" * 300), "markets", "markets", self.tasks))
        rows = self.verdicts()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["intent"], "markets")
        self.assertFalse(rows[0]["ok"])
        self.assertIn("no source", rows[0]["gap"])

    def test_judge_refuses_a_leaky_reply_even_when_called_directly(self):
        """Defence in depth for the gap-string leak.

        should_judge() is the gate, but judge() is spawned as its own task
        and a future caller could reach it directly. A verdict about a reply
        containing a credential must never be written, and the brain must
        never be handed the text in the first place.
        """
        g = self.guard(judge_mode="shadow")
        brain = JudgeBrain(f'{{"ok": false, "gap": "it prints {SECRET} raw"}}')
        run(g.judge(brain, Message(chat_id="o", text="q", source="im"),
                    Reply(text=f"key: {SECRET} " + "a" * 300),
                    "chat", "chat", self.tasks))
        self.assertEqual(self.verdicts(), [])
        self.assertEqual(brain.calls, [])  # the secret never reached the model

    def test_a_judge_crash_is_swallowed(self):
        class Boom:
            async def judge(self, *a, **k):
                raise RuntimeError("backend down")

        g = self.guard(judge_mode="shadow")
        run(g.judge(Boom(), Message(chat_id="o", text="q", source="im"),
                    Reply(text="a" * 300), "chat", "chat", self.tasks))
        # fail-open verify yields ok=True rather than nothing: the row records
        # that a judge ran and could not find fault, not silence.
        rows = self.verdicts()
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["ok"])


# --------------------------------------------------------------------------- #
# dispatcher wiring — the real seam, driven end to end
# --------------------------------------------------------------------------- #

class FakeBrain:
    cc = True
    usage = None

    def __init__(self, intent="probe"):
        self.intent = intent
        self.judged = []

    async def route(self, text, attachments, catalog, history=None):
        return {"intent": self.intent, "params": {}}

    async def judge(self, prompt, system="", max_tokens=1024, chat_id=None):
        self.judged.append(prompt)
        return '{"ok": true, "gap": ""}'


class FakeTasks:
    def __init__(self):
        self.spawned = []

    def spawn(self, name, chat_id, coro, timeout=None):
        self.spawned.append((name, coro))
        return "t1"

    async def run_sync(self, fn, *args, **kwargs):
        return fn(*args, **kwargs)


@dataclass
class FakeConfig:
    voice: object = None
    extras: dict = field(default_factory=dict)


class LeakyPlugin(Plugin):
    name = "probe"
    intents = ("probe",)
    description = "replies with a credential"

    async def handle(self, msg, params, ctx):
        return Reply(text=f"found it in your notes: {SECRET}")


class LongPlugin(Plugin):
    name = "probe"
    intents = ("probe",)
    description = "replies at judgeable length"

    async def handle(self, msg, params, ctx):
        return Reply(text="a considered answer " * 30)


class WiringTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp = pathlib.Path(self.tmpdir.name)
        self.addCleanup(self.tmpdir.cleanup)
        self.memory = Memory(path=self.tmp / "memory.db")

    def dispatch(self, plugin, guard_cfg):
        async def notify(chat_id, reply):
            return None

        extras = {"skills": {"enabled": False}, "reply_guard": guard_cfg}
        ctx = Context(config=FakeConfig(), brain=FakeBrain(),
                      memory=self.memory, tasks=FakeTasks(), notify=notify,
                      extras=extras)
        d = Dispatcher(ctx, [plugin])
        d.guard = Guard(GuardCfg.from_extras(extras), data_dir=self.tmp)
        sent = []

        async def send(reply):
            sent.append(reply)

        async def go():
            await d.handle(Message(chat_id="owner", text="probe me",
                                   source="imessage"), send)
            for _name, coro in ctx.tasks.spawned:
                await coro

        asyncio.run(go())
        return ctx, sent

    def test_enforce_blocks_the_secret_from_send_and_from_memory(self):
        ctx, sent = self.dispatch(
            LeakyPlugin(), {"validators": {"mode": "enforce"}})
        texts = [r.text for r in sent]
        self.assertEqual(len(texts), 1)
        self.assertNotIn(SECRET, texts[0])
        history = self.memory.history("owner")
        for turn in history:
            self.assertNotIn(SECRET, turn["content"])

    def test_shadow_lets_the_reply_through_untouched(self):
        ctx, sent = self.dispatch(
            LeakyPlugin(), {"validators": {"mode": "shadow"}})
        self.assertIn(SECRET, sent[0].text)

    def test_shadow_judge_spawns_after_send_and_logs_a_verdict(self):
        ctx, sent = self.dispatch(LongPlugin(), {
            "validators": {"mode": "shadow"},
            "judge": {"mode": "shadow", "sample": 1.0, "min_chars": 50},
        })
        self.assertEqual(len(sent), 1)  # the judge sent nothing extra
        names = [n for n, _ in ctx.tasks.spawned]
        self.assertIn("reply_guard:judge", names)
        rows = (self.tmp / reply_guard.JUDGE_LOG).read_text().splitlines()
        self.assertEqual(len(rows), 1)
        self.assertTrue(json.loads(rows[0])["ok"])

    def test_no_judge_task_when_mode_off(self):
        ctx, _ = self.dispatch(LongPlugin(), {
            "validators": {"mode": "shadow"}, "judge": {"mode": "off"},
        })
        names = [n for n, _ in ctx.tasks.spawned]
        self.assertNotIn("reply_guard:judge", names)


if __name__ == "__main__":
    unittest.main()
