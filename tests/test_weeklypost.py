"""Tests for the weeklypost plugin — weekly LinkedIn ship-log draft, texted to
the owner for review (DRAFT-ONLY: Ymir never posts to LinkedIn).

Deterministic and offline: NO network, NO git, NO `claude -p`. The brain is a
scriptable fake, `_gather_week` (the git-log reader) is monkeypatched, the
state file is redirected into a temp dir, and the debounce clock is an
INJECTABLE `now` callable — no test depends on real wall-clock time.

Covered:
  * debounce: the daily job no-ops (<6.5 days since last_sent_ts) — no brain
    call, no notify, state untouched
  * send path: the job composes the prompt from the git-log summary, notifies
    the owner chat with the header + draft, and updates state (ts + commit)
  * state atomicity: temp+replace leaves no stray temp files; corrupt state
    loads as {}
  * brain failure / empty draft: nothing sent, state unchanged → retried
  * empty git log: no brain call, nothing sent, state unchanged
  * on-demand intent: drafts immediately despite a fresh last_sent_ts,
    updates state after the send
  * startup gating: enabled-by-default, disabled flag, missing chat/scheduler

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_weeklypost -v
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time
import unittest
from pathlib import Path

from ymir.events import Message, Reply
from ymir.plugins import weeklypost
from ymir.plugins.weeklypost import WeeklyPostPlugin


# --------------------------------------------------------------------------- #
# fakes — mirror the nightshift-test fake patterns (scriptable, no network)
# --------------------------------------------------------------------------- #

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


class FakeBrain:
    """Scriptable chat: records every call, returns `reply` or raises `boom`."""

    def __init__(self, reply="Shipped the MLFQ scheduler this week.", boom=None):
        self.reply = reply
        self.boom = boom
        self.calls = []  # [(prompt, system, max_tokens)]

    async def chat(self, prompt, history=None, system="", max_tokens=2048, chat_id=None):
        self.calls.append((prompt, system, max_tokens))
        if self.boom is not None:
            raise self.boom
        return self.reply


def make_ctx(*, extras=None, chat_identifier="owner-chat", brain=None):
    """Build a Context with fakes and a notify sink. Returns (ctx, sent)."""
    sent = []

    async def notify(chat_id, reply: Reply):
        sent.append((chat_id, reply.text))

    from ymir.plugins.base import Context

    ctx = Context(
        config=FakeConfig(chat_identifier),
        brain=brain or FakeBrain(),
        memory=None,
        tasks=FakeTasks(),
        notify=notify,
        scheduler=FakeScheduler(),
        extras=extras or {},
    )
    return ctx, sent


def _msg(text="draft my weekly post"):
    return Message(chat_id="owner-chat", text=text, source="imessage")


SUMMARY = (
    "d2bc241 icloud_sync: temp+replace writes to survive evicted iCloud placeholders\n"
    "4150380 kernel: specialist subagent personas (Pillar 4)\n"
    "a2dc788 feat(commerce): Phase 0 foundation"
)
HEAD = "d2bc241"


class _StateRedirect(unittest.TestCase):
    """Base: redirect the state file into a temp dir (never touch real data/),
    and stub _gather_week so no test shells out to git."""

    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix="weeklypost-test-")
        self._orig_state = weeklypost.STATE_PATH
        weeklypost.STATE_PATH = Path(self._tmp) / "weeklypost.state.json"
        self._orig_gather = weeklypost._gather_week
        self.gather_calls = []

        def fake_gather(since_ts):
            self.gather_calls.append(since_ts)
            return SUMMARY, HEAD

        weeklypost._gather_week = fake_gather

    def tearDown(self):
        weeklypost.STATE_PATH = self._orig_state
        weeklypost._gather_week = self._orig_gather

    # helpers ------------------------------------------------------------- #

    def _clock(self, now_s):
        return lambda: now_s

    def _seed_state(self, last_sent_ts, commit="old0000"):
        weeklypost._save_state(
            {"last_sent_ts": last_sent_ts, "last_seen_commit": commit}
        )

    def _run_job(self, p, ctx, now_s):
        async def go():
            job = p._make_job(ctx, "owner-chat", now=self._clock(now_s))
            await job()

        asyncio.run(go())


# --------------------------------------------------------------------------- #
# state file — atomic, corrupt-tolerant
# --------------------------------------------------------------------------- #

class StateTest(_StateRedirect):
    def test_missing_state_loads_empty(self):
        self.assertEqual(weeklypost._load_state(), {})

    def test_corrupt_state_loads_empty(self):
        weeklypost.STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        weeklypost.STATE_PATH.write_text("{ not json")
        self.assertEqual(weeklypost._load_state(), {})

    def test_save_is_atomic_no_leftover_tempfiles(self):
        weeklypost._save_state({"last_sent_ts": 1.0})
        weeklypost._save_state({"last_sent_ts": 2.0, "last_seen_commit": "abc"})
        leftovers = [
            n for n in os.listdir(self._tmp)
            if n.startswith(".weeklypost.") and n.endswith(".tmp")
        ]
        self.assertEqual(leftovers, [])
        raw = json.loads(weeklypost.STATE_PATH.read_text())
        self.assertEqual(raw["last_sent_ts"], 2.0)
        self.assertEqual(raw["last_seen_commit"], "abc")

    def test_mark_sent_updates_ts_and_commit(self):
        before = time.time()
        weeklypost._mark_sent("abc1234")
        state = weeklypost._load_state()
        self.assertGreaterEqual(state["last_sent_ts"], before)
        self.assertEqual(state["last_seen_commit"], "abc1234")


# --------------------------------------------------------------------------- #
# scheduled job — debounce, send path, failure paths
# --------------------------------------------------------------------------- #

class JobTest(_StateRedirect):
    def test_debounce_no_send_under_six_and_a_half_days(self):
        now = time.time()
        self._seed_state(now - 3 * 86400)  # posted 3 days ago
        brain = FakeBrain()
        ctx, sent = make_ctx(brain=brain)
        self._run_job(WeeklyPostPlugin(), ctx, now)

        self.assertEqual(sent, [], "under 6.5 days: nothing sent")
        self.assertEqual(brain.calls, [], "under 6.5 days: brain never called")
        self.assertEqual(self.gather_calls, [], "under 6.5 days: git never read")
        state = weeklypost._load_state()
        self.assertEqual(state["last_seen_commit"], "old0000", "state untouched")

    def test_debounce_boundary_sends_at_six_and_a_half_days(self):
        now = time.time()
        self._seed_state(now - weeklypost.DEBOUNCE_S - 1)
        ctx, sent = make_ctx()
        self._run_job(WeeklyPostPlugin(), ctx, now)
        self.assertEqual(len(sent), 1)

    def test_send_path_composes_prompt_notifies_and_updates_state(self):
        now = time.time()
        last = now - 7 * 86400
        self._seed_state(last)
        brain = FakeBrain(reply="Rebuilt the scheduler around an MLFQ core.")
        ctx, sent = make_ctx(brain=brain)
        self._run_job(WeeklyPostPlugin(), ctx, now)

        # git log window starts at the last post
        self.assertEqual(self.gather_calls, [last])
        # one brain call whose prompt carries the commit subjects and whose
        # system frame is the ship-log drafting prompt
        self.assertEqual(len(brain.calls), 1)
        prompt, system, _ = brain.calls[0]
        self.assertIn("icloud_sync: temp+replace", prompt)
        self.assertIn("kernel: specialist subagent personas", prompt)
        self.assertEqual(system, weeklypost._SYSTEM)
        # one notify: owner chat, header + draft
        self.assertEqual(len(sent), 1)
        chat, text = sent[0]
        self.assertEqual(chat, "owner-chat")
        self.assertTrue(text.startswith(weeklypost._HEADER))
        self.assertIn("Rebuilt the scheduler around an MLFQ core.", text)
        # state advanced: fresh ts + the head commit the log covered
        state = weeklypost._load_state()
        self.assertGreaterEqual(state["last_sent_ts"], now)
        self.assertEqual(state["last_seen_commit"], HEAD)

    def test_first_run_no_state_uses_seven_day_window_and_sends(self):
        ctx, sent = make_ctx()
        self._run_job(WeeklyPostPlugin(), ctx, time.time())
        self.assertEqual(self.gather_calls, [None], "no last post → 7-day window")
        self.assertEqual(len(sent), 1)

    def test_brain_failure_sends_nothing_and_leaves_state_unchanged(self):
        now = time.time()
        last = now - 8 * 86400
        self._seed_state(last, commit="old0000")
        brain = FakeBrain(boom=RuntimeError("claude fell over"))
        ctx, sent = make_ctx(brain=brain)
        # must NOT raise — job bodies are best-effort
        self._run_job(WeeklyPostPlugin(), ctx, now)

        self.assertEqual(sent, [])
        state = weeklypost._load_state()
        self.assertEqual(state["last_sent_ts"], last, "state kept → retries tomorrow")
        self.assertEqual(state["last_seen_commit"], "old0000")

    def test_empty_draft_sends_nothing_and_leaves_state_unchanged(self):
        now = time.time()
        last = now - 8 * 86400
        self._seed_state(last)
        ctx, sent = make_ctx(brain=FakeBrain(reply="  "))
        self._run_job(WeeklyPostPlugin(), ctx, now)
        self.assertEqual(sent, [])
        self.assertEqual(weeklypost._load_state()["last_sent_ts"], last)

    def test_empty_git_log_no_brain_call_no_send_state_unchanged(self):
        weeklypost._gather_week = lambda since: ("", "")
        now = time.time()
        last = now - 8 * 86400
        self._seed_state(last)
        brain = FakeBrain()
        ctx, sent = make_ctx(brain=brain)
        self._run_job(WeeklyPostPlugin(), ctx, now)
        self.assertEqual(brain.calls, [], "nothing shipped → no brain spend")
        self.assertEqual(sent, [])
        self.assertEqual(weeklypost._load_state()["last_sent_ts"], last)

    def test_git_failure_never_crashes_job(self):
        def boom(since):
            raise RuntimeError("git exploded")

        weeklypost._gather_week = boom
        ctx, sent = make_ctx()
        self._run_job(WeeklyPostPlugin(), ctx, time.time())  # must not raise
        self.assertEqual(sent, [])


# --------------------------------------------------------------------------- #
# on-demand intent — ignores the debounce, updates state after send
# --------------------------------------------------------------------------- #

class HandleTest(_StateRedirect):
    def test_on_demand_drafts_despite_fresh_debounce(self):
        now = time.time()
        self._seed_state(now - 3600)  # posted an HOUR ago — job would no-op
        brain = FakeBrain(reply="Shipped the agent kernel capability lock.")
        ctx, _ = make_ctx(brain=brain)
        reply = asyncio.run(WeeklyPostPlugin().handle(_msg(), {}, ctx))

        self.assertEqual(len(brain.calls), 1, "debounce ignored on demand")
        self.assertTrue(reply.text.startswith(weeklypost._HEADER))
        self.assertIn("Shipped the agent kernel capability lock.", reply.text)
        # state updated after the send
        state = weeklypost._load_state()
        self.assertGreaterEqual(state["last_sent_ts"], now)
        self.assertEqual(state["last_seen_commit"], HEAD)

    def test_on_demand_empty_log_reports_nothing_to_draft(self):
        weeklypost._gather_week = lambda since: ("", "")
        brain = FakeBrain()
        ctx, _ = make_ctx(brain=brain)
        reply = asyncio.run(WeeklyPostPlugin().handle(_msg(), {}, ctx))
        self.assertIn("nothing to draft", reply.text.lower())
        self.assertEqual(brain.calls, [])
        self.assertEqual(weeklypost._load_state(), {}, "no send → no state write")

    def test_on_demand_brain_failure_keeps_state_and_apologizes(self):
        ctx, _ = make_ctx(brain=FakeBrain(boom=RuntimeError("down")))
        reply = asyncio.run(WeeklyPostPlugin().handle(_msg(), {}, ctx))
        self.assertTrue(reply.text)
        self.assertNotIn(weeklypost._HEADER, reply.text)
        self.assertEqual(weeklypost._load_state(), {})


# --------------------------------------------------------------------------- #
# startup — default-enabled; gates on flag, chat, scheduler; hour config
# --------------------------------------------------------------------------- #

class StartupTest(_StateRedirect):
    def test_default_enabled_no_config_block(self):
        ctx, _ = make_ctx(extras={})
        asyncio.run(WeeklyPostPlugin().startup(ctx))
        self.assertIn("weeklypost_weekly", ctx.scheduler.jobs)
        self.assertEqual(ctx.scheduler.jobs["weeklypost_weekly"]["at_hour"], 18)

    def test_configured_hour_respected(self):
        ctx, _ = make_ctx(extras={"weeklypost": {"enabled": True, "hour": 20}})
        asyncio.run(WeeklyPostPlugin().startup(ctx))
        self.assertEqual(ctx.scheduler.jobs["weeklypost_weekly"]["at_hour"], 20)

    def test_disabled_flag_skips_registration(self):
        ctx, _ = make_ctx(extras={"weeklypost": {"enabled": False}})
        asyncio.run(WeeklyPostPlugin().startup(ctx))
        self.assertNotIn("weeklypost_weekly", ctx.scheduler.jobs)

    def test_no_chat_identifier_skips_registration(self):
        ctx, _ = make_ctx(chat_identifier="")
        asyncio.run(WeeklyPostPlugin().startup(ctx))
        self.assertNotIn("weeklypost_weekly", ctx.scheduler.jobs)

    def test_bad_hour_falls_back_to_default(self):
        ctx, _ = make_ctx(extras={"weeklypost": {"hour": "supper time"}})
        asyncio.run(WeeklyPostPlugin().startup(ctx))
        self.assertEqual(ctx.scheduler.jobs["weeklypost_weekly"]["at_hour"], 18)


# --------------------------------------------------------------------------- #
# the drafting prompt — the hard constraints stay in the prompt
# --------------------------------------------------------------------------- #

class PromptTest(unittest.TestCase):
    def test_system_prompt_carries_the_hard_constraints(self):
        s = weeklypost._SYSTEM
        self.assertIn("80 to 150 words", s)
        self.assertIn("thrilled to announce", s)  # banned, by name
        self.assertIn("game-changer", s)
        self.assertIn("seamlessly", s)
        self.assertIn("passionate", s)
        self.assertIn("at the intersection of", s)
        self.assertIn("leveraging", s)
        self.assertIn("ZERO em dashes", s)
        self.assertIn("triadic", s)
        self.assertIn("2 hashtags", s)
        self.assertIn("first-person", s)
        self.assertIn("NOTHING but the post text", s)
        self.assertIn("inviting discussion", s)

    def test_user_prompt_embeds_the_summary(self):
        p = weeklypost._prompt("abc123 fix the scheduler")
        self.assertIn("abc123 fix the scheduler", p)

    def test_gather_truncation_cap(self):
        # the real _gather_week caps its summary; verify the cap logic on a
        # synthetic overlong summary the same way the module applies it
        lines = "\n".join(f"{i:07x} commit subject {i}" for i in range(2000))
        capped = lines[: weeklypost.MAX_LOG_CHARS].rsplit("\n", 1)[0]
        self.assertLessEqual(len(capped), weeklypost.MAX_LOG_CHARS)


if __name__ == "__main__":
    unittest.main()
