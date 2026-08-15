"""Tests for the ledger plugin — the personal-cash guardrail.

Deterministic and offline: no network, no brain. State is redirected to a
temp dir; status logic is exercised with explicit timestamps.

The contract these tests pin:
  - a fresh install ships EMPTY: no balances, no debts, no numbers in the
    module source, and the shipped example config leaves it off;
  - an empty ledger asks for a first line instead of inventing one, and its
    daily job stays silent;
  - a seed supplied by config.json (the owner's own, gitignored) reproduces
    the old behavior exactly: it lands in the state file on first run and
    drives red/yellow/green from there;
  - balances update from one plain line; a healthy fresh ledger is GREEN and
    the daily job stays SILENT on green non-check-in days; staleness alone
    degrades to YELLOW; the weekly check-in fires once per date, to the owner.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_ledger -v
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
from ymir.plugins import ledger as ledger_mod
from ymir.plugins.base import Context
from ymir.plugins.ledger import LedgerPlugin

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
LEDGER_SRC = REPO_ROOT / "ymir" / "plugins" / "ledger.py"


def _ts(y, mo, d, h=12) -> float:
    return time.mktime((y, mo, d, h, 0, 0, 0, 0, -1))


MONDAY = _ts(2026, 8, 3, 9)    # 2026-08-03 is a Monday
TUESDAY = _ts(2026, 8, 4, 9)

# A made-up starting position, shaped exactly like the block an owner keeps
# in their gitignored config.json. Nothing here belongs to anyone.
SEED_CFG = {
    "balances": {
        "chase": {"amount": 4.0, "ts": TUESDAY, "note": "low-balance alert"},
        "bofa": {"amount": None, "ts": TUESDAY, "note": "confirm amount"},
    },
    "debts": [
        {"id": "storecard-collections", "name": "Store card (collections)",
         "amount": None, "due": None, "status": "collections",
         "note": "confirm amount"},
    ],
}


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


def green_state(now):
    """A fully healthy ledger: fresh balances, no debts."""
    return {
        "balances": {
            "chase": {"amount": 400.0, "ts": now, "note": ""},
            "bofa": {"amount": 900.0, "ts": now, "note": ""},
        },
        "debts": [],
        "checkin_last_date": "",
    }


class LedgerBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self._orig = ledger_mod.LEDGER_PATH
        ledger_mod.LEDGER_PATH = pathlib.Path(self.tmp.name) / "ledger.json"
        self.addCleanup(setattr, ledger_mod, "LEDGER_PATH", self._orig)


class LedgerCleanSourceTest(unittest.TestCase):
    """The repo ships no one's money. This is the test that keeps it that way."""

    def test_fresh_install_seeds_nothing(self):
        state = ledger_mod._seed_state()
        self.assertEqual(state["balances"], {})
        self.assertEqual(state["debts"], [])
        self.assertTrue(ledger_mod.is_empty(state))

    def test_no_dollar_amounts_or_personal_names_in_source(self):
        src = LEDGER_SRC.read_text()
        self.assertEqual([], re.findall(r"\$\s?-?\d", src),
                         "a literal dollar amount is hard-coded in ledger.py")
        self.assertEqual([], re.findall(r"\b\d+\.\d{2}\b", src),
                         "a literal balance-shaped number is hard-coded in ledger.py")
        for token in ("Wilma", "Klarna", "TrueAccord", "Alikhan", "Adeptti"):
            self.assertNotIn(token.lower(), src.lower(),
                             f"personal detail {token!r} is in ledger.py")

    def test_example_config_ships_disabled_with_an_empty_seed(self):
        block = json.loads((REPO_ROOT / "config.example.json").read_text())["ledger"]
        self.assertIs(block["enabled"], False)
        self.assertEqual(block.get("seed", {}).get("balances"), {})
        self.assertEqual(block.get("seed", {}).get("debts"), [])


class LedgerEmptyTest(LedgerBase):
    def test_first_load_is_empty_and_asks_instead_of_inventing(self):
        state = ledger_mod._load()
        self.assertTrue(ledger_mod.is_empty(state))
        color, reasons = ledger_mod.compute_status(state, TUESDAY)
        self.assertEqual(color, "green")
        self.assertEqual(reasons, [])

        plugin = LedgerPlugin()
        ctx, _ = make_ctx()
        msg = Message(chat_id="owner-chat", text="money", source="imessage")
        reply = asyncio.run(plugin.handle(msg, {}, ctx))
        self.assertEqual(reply.text, ledger_mod.EMPTY_PROMPT)
        self.assertNotIn("$", reply.text)

    def test_daily_job_is_silent_while_nothing_is_tracked(self):
        plugin = LedgerPlugin()
        ctx, sink = make_ctx()
        asyncio.run(plugin.startup(ctx))
        job = ctx.scheduler.jobs["ledger_daily"]["run"]
        for when in (TUESDAY, MONDAY):  # including the weekly check-in day
            with mock.patch("time.time", return_value=when):
                asyncio.run(job())
        self.assertEqual(sink.sent, [])


class LedgerConfigSeedTest(LedgerBase):
    """Once the seed lives in config.json, behavior is what it always was."""

    def test_config_seed_lands_in_state_and_drives_status(self):
        state = ledger_mod._load(SEED_CFG)
        self.assertEqual(state["balances"]["chase"]["amount"], 4.0)
        self.assertIsNone(state["balances"]["bofa"]["amount"])
        color, reasons = ledger_mod.compute_status(state, TUESDAY)
        self.assertEqual(color, "red")
        joined = " ".join(reasons)
        self.assertIn("collections", joined)
        self.assertIn("chase $4.00", joined.lower())

    def test_seeded_status_reply_lists_the_debt(self):
        ctx, _ = make_ctx(extras={"ledger": {"seed": SEED_CFG}})
        plugin = LedgerPlugin()
        msg = Message(chat_id="owner-chat", text="money", source="imessage")
        reply = asyncio.run(plugin.handle(msg, {}, ctx))
        self.assertIn("money check", reply.text.lower())
        self.assertIn("Store card", reply.text)
        self.assertIn("collections", reply.text)

    def test_seed_applies_on_first_run_only(self):
        ledger_mod._save(green_state(TUESDAY))
        state = ledger_mod._load(SEED_CFG)  # state file wins from here on
        self.assertEqual(state["balances"]["chase"]["amount"], 400.0)
        self.assertEqual(state["debts"], [])

    def test_seeded_daily_job_texts_the_owner(self):
        ctx, sink = make_ctx(extras={"ledger": {"seed": SEED_CFG}})
        plugin = LedgerPlugin()
        asyncio.run(plugin.startup(ctx))
        job = ctx.scheduler.jobs["ledger_daily"]["run"]
        with mock.patch("time.time", return_value=TUESDAY):
            asyncio.run(job())
        self.assertEqual(len(sink.sent), 1)
        self.assertEqual(sink.sent[0][0], "owner-chat")
        self.assertIn("red", sink.sent[0][1].text.lower())

    def test_malformed_seed_is_ignored_not_fatal(self):
        for bad in ({"balances": "nope", "debts": 7}, {}, {"balances": {"chase": 3}}):
            state = ledger_mod._seed_state(bad)
            self.assertTrue(ledger_mod.is_empty(state))


class LedgerStatusTest(LedgerBase):
    def test_green_when_fresh_and_funded(self):
        now = TUESDAY
        color, reasons = ledger_mod.compute_status(green_state(now), now)
        self.assertEqual(color, "green")
        self.assertEqual(reasons, [])

    def test_stale_balance_degrades_to_yellow(self):
        now = TUESDAY
        state = green_state(now - 10 * ledger_mod.DAY)
        color, reasons = ledger_mod.compute_status(state, now)
        self.assertEqual(color, "yellow")
        self.assertIn("stale", " ".join(reasons))

    def test_debt_due_soon_is_yellow_overdue_is_red(self):
        now = TUESDAY
        state = green_state(now)
        state["debts"] = [{"id": "r", "name": "rent", "amount": 800.0,
                           "due": "2026-08-08", "status": "open"}]
        color, _ = ledger_mod.compute_status(state, now)
        self.assertEqual(color, "yellow")
        state["debts"][0]["due"] = "2026-08-01"
        color, reasons = ledger_mod.compute_status(state, now)
        self.assertEqual(color, "red")
        self.assertIn("overdue", " ".join(reasons))

    def test_parse_balances_multi_and_aliases(self):
        got = ledger_mod.parse_balances("chase 45.20 boa 120 paypal -12.50")
        self.assertEqual(got, {"chase": 45.20, "bofa": 120.0, "paypal": -12.50})


class LedgerHandleTest(LedgerBase):
    def setUp(self):
        super().setUp()
        self.plugin = LedgerPlugin()

    def _handle(self, text, ctx=None):
        ctx = ctx or make_ctx()[0]
        msg = Message(chat_id="owner-chat", text=text, source="imessage")
        return asyncio.run(self.plugin.handle(msg, {}, ctx))

    def test_balance_update_freshens_and_reports_color(self):
        reply = self._handle("chase 450 bofa 900")
        self.assertIn("chase $450.00", reply.text)
        state = ledger_mod._load()
        self.assertEqual(state["balances"]["chase"]["amount"], 450.0)
        self.assertLess(time.time() - state["balances"]["chase"]["ts"], 60)

    def test_first_balance_line_ends_the_empty_prompt(self):
        self._handle("chase 450")
        reply = self._handle("money")
        self.assertNotEqual(reply.text, ledger_mod.EMPTY_PROMPT)
        self.assertIn("chase: $450.00", reply.text)

    def test_paid_clears_a_seeded_debt(self):
        ctx, _ = make_ctx(extras={"ledger": {"seed": SEED_CFG}})
        reply = self._handle("paid store card", ctx)
        self.assertIn("Cleared", reply.text)
        state = ledger_mod._load()
        by_id = {d["id"]: d for d in state["debts"]}
        self.assertEqual(by_id["storecard-collections"]["status"], "paid")

    def test_paid_with_nothing_tracked_says_so(self):
        reply = self._handle("paid rent")
        self.assertIn("open debt", reply.text.lower())

    def test_debt_add_with_due(self):
        reply = self._handle("debt rent 800 due 2026-08-01")
        self.assertIn("rent", reply.text)
        self.assertIn("800.00", reply.text)
        state = ledger_mod._load()
        self.assertTrue(any(d["id"] == "rent" and d["due"] == "2026-08-01"
                            for d in state["debts"]))


class LedgerStartupTest(LedgerBase):
    def setUp(self):
        super().setUp()
        self.plugin = LedgerPlugin()

    def test_registers_daily_job_disabled_registers_none(self):
        ctx, _ = make_ctx()
        asyncio.run(self.plugin.startup(ctx))
        self.assertIn("ledger_daily", ctx.scheduler.jobs)
        ctx2, _ = make_ctx(extras={"ledger": {"enabled": False}})
        asyncio.run(self.plugin.startup(ctx2))
        self.assertEqual(ctx2.scheduler.jobs, {})

    def test_daily_silent_on_green_loud_on_red(self):
        ctx, sink = make_ctx()
        asyncio.run(self.plugin.startup(ctx))
        job = ctx.scheduler.jobs["ledger_daily"]["run"]

        # green + not the check-in day (Tuesday) -> silence
        ledger_mod._save(green_state(TUESDAY))
        with mock.patch("time.time", return_value=TUESDAY):
            asyncio.run(job())
        self.assertEqual(sink.sent, [])

        # red on a Tuesday -> one message to the owner
        red = green_state(TUESDAY)
        red["balances"]["chase"]["amount"] = 4.0
        ledger_mod._save(red)
        with mock.patch("time.time", return_value=TUESDAY):
            asyncio.run(job())
        self.assertEqual(len(sink.sent), 1)
        self.assertEqual(sink.sent[0][0], "owner-chat")
        self.assertIn("red", sink.sent[0][1].text.lower())

    def test_monday_checkin_fires_even_on_green_and_only_once(self):
        ctx, sink = make_ctx()
        asyncio.run(self.plugin.startup(ctx))
        job = ctx.scheduler.jobs["ledger_daily"]["run"]
        ledger_mod._save(green_state(MONDAY))
        with mock.patch("time.time", return_value=MONDAY):
            asyncio.run(job())
            asyncio.run(job())  # restart double-fire, same date
        self.assertEqual(len(sink.sent), 1)
        self.assertIn("check-in", sink.sent[0][1].text)


if __name__ == "__main__":
    unittest.main()
