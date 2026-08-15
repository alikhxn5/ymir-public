"""Route + isolation tests for the guest web transport (guestweb.py) and the
Brain.guest_chat lock. All offline: TestClient + a fake brain — no daemon, no
`claude -p` calls, no real config.json touched.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_guestweb -v
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import functools
import inspect
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
import unittest
from html import parser as html_parser
from datetime import datetime
from pathlib import Path
from unittest import mock

import httpx
from starlette.testclient import TestClient

import ymir.transports.guestweb as gw
from ymir.brain import BrainTimeout, BrainUnavailable
from ymir.config import Config, IMessageCfg
from ymir.transports.guestweb import GuestWebTransport

OK_CLIENT = ("127.0.0.1", 50000)
# Shaped like real invite tokens: 32 characters, mixed classes. They used to be
# "v" * 32, which the token grader now (correctly) calls weak, so every test in
# this file would have run against a roster the owner is being told to rotate.
VTOK = "v7Qm2xKp9LrT4wZa8BnE6sYd3JcF1hUg"
CTOK = "c4Xt8vNb2mQw6zRe0yUi3oPa5sDf7gHj"
DTOK = "d9Kf3nZp7qWs1xLc5vBt2mYr8jHg4dNu"
#: A token an owner would plausibly type, and the shape the grader must warn
#: about without evicting: it clears the old floor and nothing else.
SHORTTOK = "letmeinwilma1234"
#: Short AND drawn from three characters: worth guessing, so it is refused.
THINTOK = "abcabcabcabcabcabc"


def _tok(seed: str) -> str:
    """A distinct 32-char mixed-class token per seed, for multi-guest rosters."""
    return (seed + "Zq7Mx2Pk9Lw4Ts6Vb1Nd3Rf5Hj8Gc0Y")[:32]


def guests_block(**over):
    block = {
        "enabled": True,
        "host": "127.0.0.1",
        "port": 8788,
        "daily_message_cap": 3,
        "global_daily_cap": 5,
        "people": [
            {"id": "wilma", "name": "Wilma", "token": VTOK, "enabled": True},
            {"id": "cody", "name": "Cody", "token": CTOK, "enabled": True},
            {"id": "mallory", "name": "Mallory", "token": DTOK, "enabled": False},
        ],
    }
    block.update(over)
    return block


class FakeBrain:
    """Records guest_chat / trusted_guest_chat calls; the only two brain
    surfaces the transport may use. Each call records which method carried it
    so routing-by-tier is testable."""

    def __init__(self, reply="fake-reply"):
        self.reply = reply
        self.calls = []

    async def guest_chat(self, prompt, system="", history=None):
        self.calls.append({"method": "guest_chat", "prompt": prompt,
                           "system": system, "history": list(history or [])})
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply

    async def trusted_guest_chat(self, prompt, system="", history=None):
        self.calls.append({"method": "trusted_guest_chat", "prompt": prompt,
                           "system": system, "history": list(history or [])})
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


class OwnerInbox:
    """The one outbound capability main.py injects, faked: an async callable
    taking a single string, already bound to the owner's own chat. It has no
    destination argument on purpose — that is the whole point of the shape."""

    def __init__(self, fail: Exception | None = None):
        self.messages: list[str] = []
        self.fail = fail

    async def send(self, text):
        if self.fail is not None:
            raise self.fail
        self.messages.append(text)


class FakeDesk:
    """The narrow workbook-backed capability injected for one business guest."""

    def __init__(self, reply="There are 12 vehicles on the lot.",
                 handles=True, fail=None):
        self.reply = reply
        self.handles_result = handles
        self.fail = fail
        self.handled = []
        self.asked = []

    def handles(self, text):
        self.handled.append(text)
        if self.fail == "handles":
            raise RuntimeError("match failed")
        return self.handles_result

    async def ask(self, text):
        self.asked.append(text)
        if self.fail == "ask":
            raise RuntimeError("workbook failed")
        return self.reply


class SyncTasks:
    async def run_sync(self, fn, *a, **kw):
        return fn(*a, **kw)


class PoolTasks:
    """The real thing: ymir.tasks.TaskManager.run_sync hands work to a
    ThreadPoolExecutor, so a read-modify-write genuinely interleaves. SyncTasks
    runs inline and therefore cannot expose a missing lock."""

    def __init__(self, workers=6):
        self.pool = concurrent.futures.ThreadPoolExecutor(max_workers=workers)

    async def run_sync(self, fn, *a, **kw):
        return await asyncio.get_running_loop().run_in_executor(
            self.pool, functools.partial(fn, *a, **kw))


class LogCapture(logging.Handler):
    """Every line the transport logged, level included."""

    def __init__(self):
        super().__init__()
        self.lines = []

    def emit(self, record):
        try:
            self.lines.append(f"{record.levelname} {record.getMessage()}")
        except Exception:  # noqa: BLE001
            self.lines.append(f"{record.levelname} {record.msg}")

    def loud(self):
        return [ln for ln in self.lines
                if ln.startswith(("WARNING", "ERROR", "CRITICAL"))]

    def text(self):
        return "\n".join(self.lines)


class GuestWebCase(unittest.TestCase):
    """Scaffolding: a temp dir holding both the config file and DATA state."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="guestweb-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def capture_logs(self):
        """Capture ymir log output for the rest of this test. Attach BEFORE
        constructing a transport when the boot-time audit is what's asserted."""
        logger = logging.getLogger("ymir")
        cap = LogCapture()
        old = logger.level
        logger.addHandler(cap)
        logger.setLevel(logging.DEBUG)
        self.addCleanup(logger.setLevel, old)
        self.addCleanup(logger.removeHandler, cap)
        return cap

    def write_config(self, block):
        return self.write_raw_config({"guests": block})

    def write_raw_config(self, raw):
        """Whole-file write: `raw` may omit "guests" entirely, or be garbage."""
        p = self.tmp / "config.json"
        p.write_text(raw if isinstance(raw, str) else json.dumps(raw))
        # nudge mtime forward so the mtime-cached roster always sees the change
        st = p.stat()
        os.utime(p, (st.st_atime + 2, st.st_mtime + 2))
        return p

    def make(self, brain=None, block=None, write_file=True, briefs=None,
             desks=None, owner=None):
        block = guests_block() if block is None else block
        cfgpath = (self.write_config(block) if write_file
                   else self.tmp / "missing-config.json")
        brain = brain or FakeBrain()
        wt = GuestWebTransport(
            Config(extras={"guests": block}), brain, SyncTasks(),
            config_path=cfgpath, data_dir=self.tmp / "data", briefs=briefs,
            desks=desks,
            send_to_owner=(owner.send if owner is not None else None),
        )
        return wt, self.client_for(wt), brain

    def clear_device_bindings(self):
        """Start an independent invite-flow scenario in this test temp dir."""
        (self.tmp / "data" / "guests" / "_devices.json").unlink(
            missing_ok=True)

    @staticmethod
    def client_for(wt):
        # https base_url so the Secure cookie is stored and replayed by the jar
        return TestClient(wt.app, base_url="https://testserver", client=OK_CLIENT)

    # tiny flow helpers
    def open_page(self, client, token=VTOK):
        return client.get(f"/g/{token}")

    def consent(self, client, ua="TestAgent/1.0"):
        return client.post("/gapi/consent", json={"accept": True},
                           headers={"User-Agent": ua})

    def send(self, client, text="hello there"):
        return client.post("/gapi/send", json={"text": text})


# ---------------------------------------------------------------- token gate

class TokenGateTest(GuestWebCase):
    def test_unknown_token_is_generic_404(self):
        _, c, _ = self.make()
        r = self.open_page(c, "x" * 32)
        self.assertEqual(r.status_code, 404)
        self.assertNotIn("Wilma", r.text)

    def test_disabled_guest_is_generic_404(self):
        _, c, _ = self.make()
        self.assertEqual(self.open_page(c, DTOK).status_code, 404)

    def test_short_token_rejected(self):
        _, c, _ = self.make()
        self.assertEqual(self.open_page(c, "abc").status_code, 404)

    def test_valid_token_serves_page_and_sets_cookie(self):
        _, c, _ = self.make()
        r = self.open_page(c)
        self.assertEqual(r.status_code, 200)
        self.assertIn("Wilma", r.text)          # greeting personalized
        self.assertNotIn("{{GUEST_NAME}}", r.text)  # template fully substituted
        sc = r.headers["set-cookie"].lower()
        self.assertIn("httponly", sc)
        self.assertIn("secure", sc)
        self.assertIn("samesite=strict", sc)
        self.assertEqual(r.headers["cache-control"], "no-store")

    def test_cookie_reload_serves_page_without_token_url(self):
        _, c, _ = self.make()
        self.open_page(c)
        r = c.get("/g/")   # the page rewrites its URL to /g/ — reload path
        self.assertEqual(r.status_code, 200)
        self.assertIn("Wilma", r.text)

    def test_g_slash_without_cookie_404(self):
        _, c, _ = self.make()
        self.assertEqual(c.get("/g/").status_code, 404)

    def test_gapi_without_cookie_401(self):
        _, c, _ = self.make()
        self.assertEqual(c.get("/gapi/history").status_code, 401)
        self.assertEqual(self.send(c).status_code, 401)
        self.assertEqual(self.consent(c).status_code, 401)

    def test_config_flip_revokes_live(self):
        # tokens are read per request from disk: enabled:false kills a leaked
        # link on the next request, no restart needed
        _, c, _ = self.make()
        self.open_page(c)
        self.assertEqual(c.get("/gapi/history").status_code, 200)
        block = guests_block()
        block["people"][0]["enabled"] = False
        self.write_config(block)
        self.assertEqual(c.get("/gapi/history").status_code, 401)
        self.assertEqual(self.open_page(c).status_code, 404)

    def test_master_switch_revokes_live(self):
        # The field the owner flips to turn the feature ON must be the field
        # that turns it OFF — on the next request. It used to be read exactly
        # once, at boot (main.py), so the obvious panic action did nothing.
        _, c, _ = self.make()
        self.open_page(c)
        self.consent(c)
        self.assertEqual(c.get("/gapi/history").status_code, 200)
        self.write_config(guests_block(enabled=False))
        self.assertEqual(c.get("/gapi/history").status_code, 401)
        self.assertEqual(self.send(c).status_code, 401)
        self.assertEqual(self.open_page(c).status_code, 404)
        self.assertEqual(c.get("/g/").status_code, 404)

    def test_deleting_the_guests_block_revokes_live(self):
        # A config.json that parses but has no dict at "guests" is a deny-all,
        # not "keep the last roster and never look again".
        _, c, _ = self.make()
        self.open_page(c)
        self.consent(c)
        self.write_raw_config({"other": 1})
        self.assertEqual(c.get("/gapi/history").status_code, 401)
        self.assertEqual(self.send(c).status_code, 401)
        self.assertEqual(self.open_page(c).status_code, 404)
        # and it stays revoked on repeat calls (the stamp must not latch a
        # stale roster in)
        self.assertEqual(c.get("/gapi/history").status_code, 401)

    def test_nulled_or_listed_guests_block_revokes_live(self):
        for bad in (None, [], "off", 3):
            self.clear_device_bindings()
            _, c, _ = self.make()
            self.open_page(c)
            self.assertEqual(c.get("/gapi/history").status_code, 200)
            self.write_raw_config({"guests": bad})
            self.assertEqual(c.get("/gapi/history").status_code, 401,
                             msg=repr(bad))
            self.assertEqual(self.open_page(c).status_code, 404, msg=repr(bad))

    def test_torn_config_keeps_roster_then_re_reads(self):
        # A mid-write config must neither lock everyone out nor latch: the stamp
        # is only advanced once a parse actually produced a roster decision.
        _, c, _ = self.make()
        self.open_page(c)
        self.assertEqual(c.get("/gapi/history").status_code, 200)
        self.write_raw_config('{"guests": {"enabled": tru')      # torn
        self.assertEqual(c.get("/gapi/history").status_code, 200)  # last good
        self.write_raw_config({})                                # now a real delete
        self.assertEqual(c.get("/gapi/history").status_code, 401)

    def test_non_ascii_token_is_generic_404_not_500(self):
        # hmac.compare_digest on str raises TypeError on non-ASCII: that used to
        # surface as a 500 (distinguishable from the uniform 404) plus a free
        # unauthenticated log line per attempt.
        _, c, _ = self.make()
        self.assertEqual(self.open_page(c, "á" * 32).status_code, 404)
        # raw latin-1 bytes: Starlette decodes headers that way, so a non-ASCII
        # cookie really does reach the compare
        r = c.get("/gapi/history",
                  headers={"cookie": ("ymir_guest=" + "é" * 32).encode("latin-1")})
        self.assertEqual(r.status_code, 401)

    def test_non_ascii_roster_token_does_not_break_everyone(self):
        block = guests_block()
        block["people"][0]["token"] = "á" * 32
        _, c, _ = self.make(block=block)
        self.assertEqual(self.open_page(c, "á" * 32).status_code, 404)
        self.assertEqual(self.open_page(c, CTOK).status_code, 200)  # cody fine

    def test_example_placeholder_tokens_never_authenticate(self):
        # config.example.json is committed to a public remote, so its
        # placeholders must not be usable credentials if the owner flips only
        # the master switch.
        example = json.loads(
            (Path(gw.ROOT) / "config.example.json").read_text())["guests"]
        toks = [p["token"] for p in example["people"]]
        block = dict(example, enabled=True)
        _, c, _ = self.make(block=block)
        for tok in toks:
            self.assertIn("REPLACE", tok.upper())   # still a placeholder
            self.assertEqual(self.open_page(c, tok).status_code, 404, msg=tok)


# -------------------------------------------------------------- consent gate

class ConsentGateTest(GuestWebCase):
    def test_send_before_consent_409(self):
        _, c, _ = self.make()
        self.open_page(c)
        r = self.send(c)
        self.assertEqual(r.status_code, 409)

    def test_consent_then_send_works(self):
        _, c, brain = self.make()
        self.open_page(c)
        self.assertEqual(self.consent(c).status_code, 200)
        r = self.send(c)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["reply"], "fake-reply")
        self.assertEqual(r.json()["remaining"], 2)
        self.assertEqual(len(brain.calls), 1)

    def test_consent_entry_fields(self):
        _, c, _ = self.make()
        self.open_page(c)
        self.consent(c, ua="WilmaPhone/17.0")
        data = json.loads((self.tmp / "data" / "guests_consent.json").read_text())
        (entry,) = data["entries"]
        self.assertEqual(entry["guest_id"], "wilma")
        self.assertEqual(entry["name"], "Wilma")
        self.assertEqual(entry["user_agent"], "WilmaPhone/17.0")
        self.assertGreater(entry["ts"], 0)
        self.assertIn("T", entry["iso"])
        self.assertTrue(entry["terms_version"])

    def test_ledger_is_append_only(self):
        wt, c1, _ = self.make()
        self.open_page(c1)
        self.consent(c1)
        c2 = self.client_for(wt)
        self.open_page(c2, CTOK)
        self.consent(c2)
        data = json.loads((self.tmp / "data" / "guests_consent.json").read_text())
        ids = [e["guest_id"] for e in data["entries"]]
        self.assertEqual(ids, ["wilma", "cody"])  # first entry survived

    def test_non_accept_records_nothing(self):
        _, c, _ = self.make()
        self.open_page(c)
        for body in ({"accept": False}, {"accept": "true"}, {}, None):
            r = c.post("/gapi/consent", json=body)
            self.assertEqual(r.status_code, 400, msg=repr(body))
        self.assertFalse((self.tmp / "data" / "guests_consent.json").exists())

    def test_consent_is_idempotent_per_terms_version(self):
        # Re-tapping Okay must not grow the owner's ledger: the handler rewrites
        # the WHOLE file each time and every send re-parses it, so an unbounded
        # append was O(n^2) disk churn a guest could drive at will.
        _, c, _ = self.make()
        self.open_page(c)
        for _ in range(8):
            self.assertEqual(self.consent(c).status_code, 200)
        data = json.loads((self.tmp / "data" / "guests_consent.json").read_text())
        self.assertEqual(len(data["entries"]), 1)

    def test_new_terms_version_gets_its_own_row_and_re_gates(self):
        wt, c, _ = self.make()
        self.open_page(c)
        self.consent(c)
        self.assertEqual(self.send(c).status_code, 200)
        wt._terms = "2099-01-01.deadbeef"      # the copy changed
        self.assertEqual(self.send(c).status_code, 409)          # re-gated
        self.assertFalse(c.get("/gapi/history").json()["consented"])
        self.assertEqual(self.consent(c).status_code, 200)
        self.assertEqual(self.send(c).status_code, 200)
        data = json.loads((self.tmp / "data" / "guests_consent.json").read_text())
        self.assertEqual(len(data["entries"]), 2)               # append-only
        self.assertEqual(data["entries"][1]["terms_version"],
                         "2099-01-01.deadbeef")

    def test_ledger_is_capped(self):
        wt, c, _ = self.make()
        old = [{"guest_id": "old", "terms_version": f"v{i}"}
               for i in range(gw.MAX_LEDGER + 5)]
        (self.tmp / "data").mkdir(parents=True, exist_ok=True)
        (self.tmp / "data" / "guests_consent.json").write_text(
            json.dumps({"version": 1, "entries": old}))
        self.open_page(c)
        self.consent(c)
        data = json.loads((self.tmp / "data" / "guests_consent.json").read_text())
        self.assertEqual(len(data["entries"]), gw.MAX_LEDGER)
        self.assertEqual(data["entries"][-1]["guest_id"], "wilma")

    def test_concurrent_consent_keeps_every_entry(self):
        # The ledger is a read-modify-write dispatched to a REAL thread pool.
        # Without _consent_lock, overlapping accepts read the same base list and
        # the last os.replace wins: entries the server acknowledged vanish.
        block = guests_block()
        toks = [_tok(chr(ord("a") + i)) for i in range(6)]
        block["people"] = [
            {"id": f"guest{i}", "name": f"Guest{i}", "token": t, "enabled": True}
            for i, t in enumerate(toks)
        ]
        tasks = PoolTasks()
        self.addCleanup(tasks.pool.shutdown, True)
        wt = GuestWebTransport(
            Config(extras={"guests": block}), FakeBrain(), tasks,
            config_path=self.write_config(block), data_dir=self.tmp / "data",
        )
        # Widen the window the same way real disk latency does, so the race is
        # deterministic rather than lucky.
        orig_load = wt._load_consent

        def slow_load():
            time.sleep(0.05)
            return orig_load()

        wt._load_consent = slow_load
        for i, token in enumerate(toks):
            wt._bind_device(
                f"guest{i}", gw._fp("token", token), "", "?/?/?")

        async def drive():
            transport = httpx.ASGITransport(app=wt.app, client=OK_CLIENT)
            async with httpx.AsyncClient(transport=transport,
                                         base_url="https://testserver") as ac:
                rs = await asyncio.gather(*[
                    ac.post("/gapi/consent", json={"accept": True},
                            headers={"cookie": f"ymir_guest={t}"})
                    for t in toks
                ])
            return [r.status_code for r in rs]

        self.assertEqual(asyncio.run(drive()), [200] * 6)
        data = json.loads((self.tmp / "data" / "guests_consent.json").read_text())
        self.assertEqual(sorted(e["guest_id"] for e in data["entries"]),
                         [f"guest{i}" for i in range(6)])


# ------------------------------------------------------------------- quotas

class QuotaTest(GuestWebCase):
    def test_per_guest_daily_cap(self):
        _, c, _ = self.make()   # cap = 3
        self.open_page(c)
        self.consent(c)
        remaining = [self.send(c).json()["remaining"] for _ in range(3)]
        self.assertEqual(remaining, [2, 1, 0])
        r = self.send(c)
        self.assertEqual(r.status_code, 429)
        self.assertEqual(r.json()["remaining"], 0)

    def test_cap_persists_across_restart(self):
        _, c, _ = self.make()
        self.open_page(c)
        self.consent(c)
        for _ in range(3):
            self.assertEqual(self.send(c).status_code, 200)
        # simulated restart: brand-new transport over the same DATA dir
        wt2, c2, _ = self.make()
        c2.cookies.set(gw.COOKIE, c.cookies.get(gw.COOKIE))
        c2.cookies.set(gw.DEVICE_COOKIE, c.cookies.get(gw.DEVICE_COOKIE))
        self.open_page(c2)
        self.assertEqual(self.send(c2).status_code, 429)  # not reset
        # and consent persisted too (it was 429-cap, not 409-consent)

    def test_global_daily_cap(self):
        wt, c1, _ = self.make()  # global = 5, per-guest = 3
        self.open_page(c1)
        self.consent(c1)
        for _ in range(3):
            self.assertEqual(self.send(c1).status_code, 200)
        c2 = self.client_for(wt)
        self.open_page(c2, CTOK)
        self.consent(c2)
        self.assertEqual(self.send(c2).status_code, 200)
        self.assertEqual(self.send(c2).status_code, 200)   # total now 5
        r = self.send(c2)                                  # cody under his own cap
        self.assertEqual(r.status_code, 429)               # but global is spent

    def test_unavailable_brain_refunds_quota(self):
        # BrainUnavailable is the ONLY refundable class: no CLI was found, so no
        # subprocess ran and no Max quota was spent.
        _, c, brain = self.make()
        self.open_page(c)
        self.consent(c)
        brain.reply = BrainUnavailable("no claude on PATH")
        self.assertEqual(self.send(c).status_code, 502)
        brain.reply = "ok now"
        r = self.send(c)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["remaining"], 2)  # the failure wasn't charged

    def test_timeout_is_charged_not_refunded(self):
        # A timeout means `claude -p` ran to the 180s deadline: the quota is
        # genuinely gone. Refunding it made the daily cap unenforceable — a
        # guest could spend 180s of compute per request, forever, with the
        # counter frozen at zero.
        _, c, brain = self.make()   # cap = 3
        self.open_page(c)
        self.consent(c)
        brain.reply = BrainTimeout("claude-code call timed out after 180s")
        for _ in range(3):
            self.assertEqual(self.send(c).status_code, 502)
        usage = json.loads((self.tmp / "data" / "guests_usage.json").read_text())
        self.assertEqual(usage["per_guest"]["wilma"], 3)
        self.assertEqual(usage["total"], 3)
        r = self.send(c)                            # cap really binds now
        self.assertEqual(r.status_code, 429)
        self.assertEqual(r.json()["scope"], "guest")
        self.assertEqual(c.get("/gapi/history").json()["remaining"], 0)

    def test_error_response_is_charged_not_refunded(self):
        # is_error / usage-limit-reached comes back in seconds but the child
        # still ran. Same rule as the timeout.
        _, c, brain = self.make()
        self.open_page(c)
        self.consent(c)
        brain.reply = RuntimeError("claude-code error: usage limit reached")
        self.assertEqual(self.send(c).status_code, 502)
        self.assertEqual(c.get("/gapi/history").json()["remaining"], 2)

    def test_attempts_counter_bounds_a_refundable_failure_loop(self):
        # Belt to the refund braces: `attempts` is never given back, so no
        # refund path (present or future) can leave a day unbounded.
        _, c, brain = self.make()   # cap = 3, slack = 5
        self.open_page(c)
        self.consent(c)
        brain.reply = BrainUnavailable("no claude on PATH")
        for i in range(3 + gw.ATTEMPT_SLACK):
            self.assertEqual(self.send(c).status_code, 502, msg=i)
        r = self.send(c)
        self.assertEqual(r.status_code, 429)
        self.assertEqual(len(brain.calls), 3 + gw.ATTEMPT_SLACK)  # bounded

    def test_empty_reply_is_charged_but_never_stored(self):
        # "(no reply)" used to be written as an assistant turn, which then rode
        # along in every later prompt as context.
        _, c, brain = self.make()
        self.open_page(c)
        self.consent(c)
        brain.reply = "   \n "
        r = self.send(c, "hello?")
        self.assertEqual(r.status_code, 502)
        self.assertNotIn("no reply", r.text)
        self.assertFalse((self.tmp / "data" / "guests" / "wilma.json").exists())
        body = c.get("/gapi/history").json()
        self.assertEqual(body["turns"], [])
        self.assertEqual(body["remaining"], 2)      # the CLI ran: charged

    def test_remaining_reflects_whichever_cap_binds(self):
        # The meter used to read "30 messages left today" right up to a
        # global-capacity refusal.
        block = guests_block(daily_message_cap=30, global_daily_cap=2)
        wt, c1, _ = self.make(block=block)
        self.open_page(c1)
        self.consent(c1)
        for _ in range(2):
            self.assertEqual(self.send(c1).status_code, 200)
        c2 = self.client_for(wt)
        self.open_page(c2, CTOK)
        self.consent(c2)
        self.assertEqual(c2.get("/gapi/history").json()["remaining"], 0)
        r = self.send(c2)
        self.assertEqual(r.status_code, 429)
        self.assertEqual(r.json()["scope"], "global")   # not "your own limit"
        self.assertEqual(r.json()["remaining"], 0)

    def test_state_files_are_owner_only(self):
        _, c, _ = self.make()
        self.open_page(c)
        self.consent(c)
        self.send(c)
        for name in ("guests_consent.json", "guests_usage.json",
                     "guests/wilma.json"):
            mode = (self.tmp / "data" / name).stat().st_mode & 0o777
            self.assertEqual(mode, 0o600, msg=name)


# ------------------------------------------------------------ history scope

class HistoryScopeTest(GuestWebCase):
    def test_history_is_scoped_and_client_ids_ignored(self):
        wt, c1, _ = self.make()
        self.open_page(c1)
        self.consent(c1)
        self.send(c1, "wilma secret plans")
        c2 = self.client_for(wt)
        self.open_page(c2, CTOK)
        self.consent(c2)
        self.send(c2, "cody asks a thing")
        # cody tries every identity-shaped parameter — all must be ignored
        r = c2.get("/gapi/history?session=wilma&guest_id=wilma&id=wilma")
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["name"], "Cody")
        texts = " ".join(t["text"] for t in body["turns"])
        self.assertIn("cody asks a thing", texts)
        self.assertNotIn("wilma", texts)

    def test_history_returns_own_turns_and_state(self):
        _, c, _ = self.make()
        self.open_page(c)
        self.consent(c)
        self.send(c, "first question")
        body = c.get("/gapi/history").json()
        self.assertTrue(body["consented"])
        self.assertEqual(body["remaining"], 2)
        self.assertEqual([t["role"] for t in body["turns"]],
                         ["user", "assistant"])
        self.assertEqual(body["turns"][0]["text"], "first question")

    def test_history_before_consent_reports_unconsented(self):
        _, c, _ = self.make()
        self.open_page(c)
        body = c.get("/gapi/history").json()
        self.assertFalse(body["consented"])
        self.assertEqual(body["turns"], [])


# ----------------------------------------------------------- one in flight

class BusyLockTest(GuestWebCase):
    def test_second_concurrent_send_is_friendly_429(self):
        wt, c, _ = self.make()
        self.open_page(c)
        self.consent(c)
        lock = wt._lock_for("wilma")
        asyncio.run(lock.acquire())   # simulate an in-flight brain call
        try:
            r = self.send(c)
            self.assertEqual(r.status_code, 429)
            self.assertTrue(r.json()["busy"])
            self.assertIn("thinking", r.json()["error"].lower())
        finally:
            lock.release()
        self.assertEqual(self.send(c).status_code, 200)

    def test_busy_reply_spends_no_quota(self):
        wt, c, _ = self.make()
        self.open_page(c)
        self.consent(c)
        lock = wt._lock_for("wilma")
        asyncio.run(lock.acquire())
        try:
            self.send(c)
        finally:
            lock.release()
        self.assertEqual(c.get("/gapi/history").json()["remaining"], 3)


# ------------------------------------------------- owner-plumbing isolation

class IsolationTest(GuestWebCase):
    def test_constructor_takes_no_owner_plumbing(self):
        params = inspect.signature(GuestWebTransport.__init__).parameters
        for banned in ("dispatcher", "ctx", "memory", "notify", "approvals"):
            self.assertNotIn(banned, params)

    def test_module_imports_no_owner_modules(self):
        import ymir.transports.guestweb as gw
        src = inspect.getsource(gw)
        for needle in ("from ..router", "from ..memory", "from ..plugins",
                       "import ymir.router", "import ymir.memory",
                       ".approvals", "ctx.notify"):
            self.assertNotIn(needle, src)

    def test_flow_never_touches_dispatcher_memory_or_notify(self):
        import ymir.memory
        import ymir.router
        boom = mock.MagicMock(side_effect=AssertionError("owner path touched"))
        with mock.patch.object(ymir.router.Dispatcher, "handle", new=boom), \
                mock.patch.object(ymir.memory.Memory, "add", new=boom), \
                mock.patch.object(ymir.memory.Memory, "history", new=boom):
            _, c, _ = self.make()
            self.assertEqual(self.open_page(c).status_code, 200)
            self.assertEqual(self.consent(c).status_code, 200)
            self.assertEqual(self.send(c).status_code, 200)
            self.assertEqual(c.get("/gapi/history").status_code, 200)
        boom.assert_not_called()

    def test_transcript_lives_under_data_not_memory_db(self):
        _, c, _ = self.make()
        self.open_page(c)
        self.consent(c)
        self.send(c, "store me")
        doc = json.loads(
            (self.tmp / "data" / "guests" / "wilma.json").read_text())
        self.assertEqual(doc["guest_id"], "wilma")
        self.assertEqual([t["role"] for t in doc["turns"]],
                         ["user", "assistant"])
        self.assertFalse(list(self.tmp.rglob("memory.db")))

    def test_guest_system_prompt_and_history_reach_brain(self):
        _, c, brain = self.make()
        self.open_page(c)
        self.consent(c)
        self.send(c, "first")
        self.send(c, "second")
        call = brain.calls[1]
        self.assertIn("Wilma", call["system"])
        self.assertIn("no tools", call["system"])
        self.assertEqual([m["role"] for m in call["history"]],
                         ["user", "assistant"])
        self.assertEqual(call["history"][0]["content"], "first")
        self.assertEqual(call["prompt"], "second")

    def test_system_prompt_forbids_hedging_on_the_data_disclosure(self):
        # Observed live before this was pinned: asked "does Adeptti read these?"
        # the model answered "I honestly don't know", which contradicts the terms
        # the guest just accepted. The consent is only meaningful if the
        # assistant confirms it when asked, so the prompt must say so and must
        # not be overridden by the "never share anything about him" rule.
        _, c, brain = self.make()
        self.open_page(c)
        self.consent(c)
        self.send(c, "is this private?")
        sysmsg = brain.calls[0]["system"]
        self.assertIn("reads guest conversations", sysmsg)
        self.assertIn("Never deny it", sysmsg)
        self.assertIn("never hedge", sysmsg)
        self.assertIn("never say you do not know", sysmsg)
        # The disclosure must be stated AFTER the secrecy rule so it wins.
        self.assertLess(sysmsg.index("never speak as him"),
                        sysmsg.index("Third, and it overrides"))


# --------------------------------------------------------- Brain.guest_chat

class BrainGuestChatTest(unittest.TestCase):
    """The guest lock on the brain itself: judge()-grade tool denial, no
    owner-memory injection, chat()-style history flattening."""

    def _brain(self):
        from ymir.brain import Brain
        return Brain(Config())   # backend is claude-code by default

    def test_no_tools_and_judge_deny(self):
        from ymir.brain import _JUDGE_DENY
        brain = self._brain()
        recorded = {}

        async def fake_cc(prompt, system="", model="", allowed_tools=None,
                          disallowed_tools="", permission_mode="",
                          timeout=0, **kw):
            recorded.update(prompt=prompt, system=system,
                            allowed_tools=allowed_tools,
                            disallowed_tools=disallowed_tools,
                            permission_mode=permission_mode)
            return "hi"

        brain._cc = fake_cc
        out = asyncio.run(brain.guest_chat("hello", system="guest sys"))
        asyncio.run(brain.close())
        self.assertEqual(out, "hi")
        self.assertIsNone(recorded["allowed_tools"])   # no allowlist at all
        self.assertEqual(recorded["disallowed_tools"], _JUDGE_DENY)
        self.assertEqual(recorded["permission_mode"], "manual")
        self.assertEqual(recorded["system"], "guest sys")
        # the deny list really is the everything-list — including the read
        # tools that were missing while the posture rested entirely on
        # "manual mode denies a tool with no allow rule"
        for tool in ("Bash", "Write", "Edit", "WebFetch", "WebSearch",
                     "Read", "Glob", "Grep", "NotebookRead", "LS"):
            self.assertIn(tool, _JUDGE_DENY)

    def test_guest_call_binds_the_empty_capability_principal(self):
        # The call originates in ymir.transports.guestweb, which is neither a
        # plugin nor the kernel, so principal resolution landed on CORE — the
        # widest profile in the system, and the one branch of plan_call that
        # emits no BARE capability denies at all.
        from ymir import capabilities as C
        brain = self._brain()
        seen = {}

        async def fake_cc(prompt, **kw):
            who = C.current_principal()
            plan = C.plan_call(None, brain.cfg)
            seen.update(name=who.name,
                        caps=sorted(C.profile(who.name, who.declared)),
                        settings=plan.settings, principal=plan.principal)
            return "ok"

        brain._cc = fake_cc
        asyncio.run(brain.guest_chat("hi"))
        asyncio.run(brain.close())
        self.assertEqual(seen["name"], C.GUEST_PRINCIPAL)
        self.assertEqual(seen["principal"], C.GUEST_PRINCIPAL)
        self.assertNotEqual(seen["name"], C.CORE)
        self.assertEqual(seen["caps"], [])          # holds nothing at all
        deny = json.loads(seen["settings"])["permissions"]["deny"]
        for bare in ("Read", "Glob", "Grep", "NotebookRead", "WebSearch",
                     "WebFetch", "mcp__*"):
            self.assertIn(bare, deny)

    def test_guest_principal_is_declared_and_holds_nothing(self):
        from ymir import capabilities as C
        self.assertIn(C.GUEST_PRINCIPAL, C.MANIFEST)
        self.assertEqual(C.profile(C.GUEST_PRINCIPAL), frozenset())

    def test_with_facts_is_never_called(self):
        brain = self._brain()
        facts_calls = []
        brain._with_facts = lambda *a, **k: facts_calls.append(1) or "poisoned"

        async def fake_cc(prompt, **kw):
            return "ok"

        brain._cc = fake_cc
        asyncio.run(brain.guest_chat("hello", system="s",
                                     history=[{"role": "user", "content": "a"}]))
        asyncio.run(brain.close())
        self.assertEqual(facts_calls, [])

    def test_history_flattened_like_chat_and_capped_at_12(self):
        brain = self._brain()
        recorded = {}

        async def fake_cc(prompt, **kw):
            recorded["prompt"] = prompt
            return "ok"

        brain._cc = fake_cc
        history = [{"role": "user", "content": f"turn-{i}"} for i in range(14)]
        asyncio.run(brain.guest_chat("latest", history=history))
        asyncio.run(brain.close())
        prompt = recorded["prompt"]
        self.assertIn("Conversation so far:", prompt)
        self.assertIn("user: turn-13", prompt)
        self.assertNotIn("turn-0", prompt)   # only the last 12 ride along
        self.assertNotIn("turn-1\n", prompt)
        self.assertTrue(prompt.endswith("user: latest"))


# ------------------------------------------------------------------ hygiene

class LogHygieneTest(GuestWebCase):
    class _Capture(logging.Handler):
        def __init__(self):
            super().__init__()
            self.lines = []

        def emit(self, record):
            try:
                self.lines.append(record.getMessage())
            except Exception:  # noqa: BLE001
                self.lines.append(str(record.msg))

    def test_token_and_message_text_never_logged(self):
        logger = logging.getLogger("ymir")
        cap = self._Capture()
        old_level = logger.level
        logger.addHandler(cap)
        logger.setLevel(logging.DEBUG)
        try:
            _, c, brain = self.make()
            self.open_page(c)                       # token in path
            self.open_page(c, "z" * 32)             # 404 path with a token
            self.consent(c)
            self.send(c, "SECRET-GUEST-TEXT-42")
            brain.reply = RuntimeError("kaboom details")
            self.send(c, "ANOTHER-SECRET-LINE")
            c.get("/gapi/history")
        finally:
            logger.removeHandler(cap)
            logger.setLevel(old_level)
        joined = "\n".join(cap.lines)
        self.assertNotIn(VTOK, joined)
        self.assertNotIn("z" * 32, joined)
        self.assertNotIn("SECRET-GUEST-TEXT-42", joined)
        self.assertNotIn("ANOTHER-SECRET-LINE", joined)
        self.assertNotIn("kaboom details", joined)
        self.assertNotIn("/g/" + VTOK[:8], joined)

    def test_a_relayed_message_is_not_logged_either(self):
        # It goes to the owner's phone by design; the app log is a different
        # place with a different lifetime, and it holds none of it.
        logger = logging.getLogger("ymir")
        cap = self._Capture()
        logger.addHandler(cap)
        old_level = logger.level
        logger.setLevel(logging.DEBUG)
        try:
            owner = OwnerInbox()
            _, c, _ = self.make(owner=owner)
            self.open_page(c)
            self.consent(c)
            c.post("/gapi/relay", json={"text": "RELAY-SECRET-ONE"})
            self.send(c, "tell Adeptti RELAY-SECRET-TWO")
        finally:
            logger.removeHandler(cap)
            logger.setLevel(old_level)
        joined = "\n".join(cap.lines)
        self.assertEqual(len(owner.messages), 2)      # both really went
        self.assertNotIn("RELAY-SECRET-ONE", joined)
        self.assertNotIn("RELAY-SECRET-TWO", joined)


class PingAndGuardTest(GuestWebCase):
    def test_ping_is_minimal(self):
        _, c, _ = self.make()
        r = c.get("/gapi/ping")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), {"ok": True})   # no owner internals, ever

    def test_non_loopback_client_rejected_everywhere(self):
        wt, _, _ = self.make()
        c = TestClient(wt.app, base_url="https://testserver",
                       client=("8.8.8.8", 40000))
        self.assertEqual(c.get(f"/g/{VTOK}").status_code, 403)
        self.assertEqual(c.get("/gapi/ping").status_code, 403)
        self.assertEqual(c.get("/gapi/history").status_code, 403)

    def test_oversized_body_413(self):
        _, c, _ = self.make()
        self.open_page(c)
        r = c.post("/gapi/send", content=b"x" * (40 * 1024),
                   headers={"Content-Type": "application/json"})
        self.assertEqual(r.status_code, 413)

    def test_chunked_body_cannot_bypass_the_cap(self):
        # The guard used to trust Content-Length, which a chunked upload simply
        # does not send: the whole body was then buffered by request.json() and
        # answered 400 "too long" — i.e. read into memory first, no ceiling.
        _, c, _ = self.make()
        self.open_page(c)
        self.consent(c)

        def gen():
            for _ in range(64):
                yield b"x" * 8192          # 512 KB, no Content-Length

        r = c.post("/gapi/send", content=gen(),
                   headers={"Content-Type": "application/json"})
        self.assertEqual(r.status_code, 413)
        self.assertNotIn("4000 characters", r.text)   # never reached the handler

    def test_overlong_text_400(self):
        _, c, _ = self.make()
        self.open_page(c)
        self.consent(c)
        r = self.send(c, "x" * 5000)
        self.assertEqual(r.status_code, 400)

    def test_no_owner_routes_exist(self):
        _, c, _ = self.make()
        for path in ("/api/status", "/api/history", "/api/file",
                     "/api/agents", "/api/remote/screenshot", "/ws", "/"):
            r = c.get(path)
            self.assertEqual(r.status_code, 404, msg=path)


class MalformedConfigTest(GuestWebCase):
    def test_missing_block_and_file_boots_and_denies(self):
        _, c, _ = self.make(block={}, write_file=False)
        self.assertEqual(self.open_page(c).status_code, 404)
        self.assertEqual(c.get("/gapi/ping").status_code, 200)

    def test_garbage_block_boots_and_denies(self):
        block = {"enabled": True, "people": "not-a-list",
                 "daily_message_cap": "lots", "port": "eighty"}
        _, c, _ = self.make(block=block)
        self.assertEqual(self.open_page(c).status_code, 404)
        self.assertEqual(c.get("/gapi/ping").status_code, 200)

    def test_bad_guest_id_is_refused(self):
        # a config typo like "../../etc" must never become a file path
        block = guests_block()
        block["people"][0]["id"] = "../evil"
        _, c, _ = self.make(block=block)
        self.assertEqual(self.open_page(c).status_code, 404)


# -------------------------------------------------------------- rate limiting

class RateLimitTest(GuestWebCase):
    """Only /gapi/send spends message quota, so without these budgets the
    consent / history / page routes were entirely unmetered — a link holder
    could drive ledger growth and starve the owner's shared sync pool."""

    def test_history_burst_is_throttled_as_rate_not_cap(self):
        _, c, _ = self.make()
        self.open_page(c)
        codes = [c.get("/gapi/history").status_code
                 for _ in range(gw.RATE_BURST + 10)]
        self.assertIn(429, codes)
        self.assertEqual(codes[0], 200)
        r = c.get("/gapi/history")
        self.assertEqual(r.status_code, 429)
        # scope="rate" keeps the page from showing the daily-cap banner
        self.assertEqual(r.json()["scope"], "rate")

    def test_consent_burst_is_throttled(self):
        _, c, _ = self.make()
        self.open_page(c)
        codes = [self.consent(c).status_code
                 for _ in range(gw.RATE_BURST + 5)]
        self.assertIn(429, codes)

    def test_page_burst_is_throttled(self):
        _, c, _ = self.make()
        codes = [self.open_page(c).status_code
                 for _ in range(gw.PAGE_BURST + 10)]
        self.assertIn(429, codes)

    def test_failed_page_attempts_are_counted_and_logged(self):
        # /g/<token> is the only internet-reachable unauthenticated route and
        # uvicorn runs access_log=False, so guessing used to be invisible.
        wt, c, _ = self.make()
        for _ in range(5):
            self.open_page(c, "q" * 32)
        self.assertEqual(wt._page_misses, 5)


class BucketTableBoundTest(GuestWebCase):
    """`_api_client_key` mints one bucket per source address before any auth,
    so without a cap a rotating-IP stream through the tunnel grew `_buckets`
    forever, ~150 bytes per address it ever saw. Same bounded shape as
    web.py's _RateLimiter: sweep idle keys at the cap, then fail closed."""

    def test_table_is_capped_and_fails_closed_when_full_of_live_keys(self):
        wt, _, _ = self.make()
        for i in range(gw.MAX_BUCKET_KEYS):
            self.assertTrue(wt._allow(f"@api:{i}", gw.PAGE_BURST,
                                      gw.PAGE_PER_SEC))
        # Every bucket just spent a token, so all are live: the next new key
        # is refused instead of growing the table.
        self.assertFalse(wt._allow("@api:next", gw.PAGE_BURST,
                                   gw.PAGE_PER_SEC))
        self.assertEqual(len(wt._buckets), gw.MAX_BUCKET_KEYS)
        self.assertNotIn("@api:next", wt._buckets)

    def test_idle_buckets_are_swept_to_admit_a_new_key(self):
        wt, _, _ = self.make()
        for i in range(gw.MAX_BUCKET_KEYS):
            wt._allow(f"@api:{i}", gw.PAGE_BURST, gw.PAGE_PER_SEC)
        # Age half the table past its refill window; the next new key sweeps
        # exactly those and takes a freed slot.
        idle = [f"@api:{i}" for i in range(gw.MAX_BUCKET_KEYS // 2)]
        for k in idle:
            wt._buckets[k].ts -= gw.PAGE_BURST / gw.PAGE_PER_SEC
        self.assertTrue(wt._allow("@api:next", gw.PAGE_BURST,
                                  gw.PAGE_PER_SEC))
        self.assertIn("@api:next", wt._buckets)
        for k in idle:
            self.assertNotIn(k, wt._buckets)
        self.assertEqual(len(wt._buckets),
                         gw.MAX_BUCKET_KEYS - len(idle) + 1)

    def test_a_live_guest_bucket_keeps_its_rate_state_through_a_sweep(self):
        wt, _, _ = self.make()
        for _ in range(3):
            wt._allow("wilma", gw.RATE_BURST, gw.RATE_PER_SEC)
        for i in range(gw.MAX_BUCKET_KEYS - 1):
            wt._allow(f"@api:{i}", gw.PAGE_BURST, gw.PAGE_PER_SEC)
            wt._buckets[f"@api:{i}"].ts -= gw.PAGE_BURST / gw.PAGE_PER_SEC
        self.assertTrue(wt._allow("@api:next", gw.PAGE_BURST,
                                  gw.PAGE_PER_SEC))
        # wilma has tokens outstanding, so the sweep must not reset her spend
        self.assertIn("wilma", wt._buckets)
        self.assertLess(wt._buckets["wilma"].tokens, gw.RATE_BURST - 1)


# ----------------------------------------------------------------- terms copy

class TermsCopyTest(GuestWebCase):
    def test_served_copy_names_both_third_parties(self):
        _, c, _ = self.make()
        page = self.open_page(c).text
        self.assertIn("Cloudflare", page)
        self.assertIn("Anthropic", page)
        # the older, weaker claim must not come back on a checkout/stash
        self.assertNotIn("except the AI provider", page)

    def test_guest_copy_has_no_em_dashes(self):
        self.assertNotIn("—", gw.GUESTUI.read_text())

    def test_page_is_fully_templated_with_the_live_cap(self):
        _, c, _ = self.make()                      # daily_message_cap = 3
        page = self.open_page(c).text
        self.assertNotIn("{{", page)
        self.assertIn("3 messages a day", page)
        self.clear_device_bindings()
        _, c2, _ = self.make(block=guests_block(daily_message_cap=7))
        self.assertIn("7 messages a day", self.open_page(c2).text)

    def test_terms_version_tracks_the_copy(self):
        base = gw.terms_version()
        self.assertTrue(base.startswith(gw.TERMS_DATE))
        edited = self.tmp / "edited.html"
        edited.write_text(gw.GUESTUI.read_text()
                          .replace("Nothing is sold.", "Nothing is sold, ever."))
        with mock.patch.object(gw, "GUESTUI", edited), \
                mock.patch.object(gw, "_terms_cache", None):
            self.assertNotEqual(gw.terms_version(), base)
        self.assertEqual(gw.terms_version(), base)   # cache restored

    def test_no_em_dash_reaches_a_guest(self):
        # Standing style rule for the owner's guest-facing copy, and the server
        # writes guest-facing copy too (every error body the page renders).
        _, c, brain = self.make()
        bodies = [self.open_page(c, "x" * 32).text,     # 404
                  self.open_page(c).text,               # the page itself
                  self.send(c).text]                    # 409 consent
        self.consent(c)
        bodies += [self.send(c, "y" * 5000).text,       # 400 too long
                   self.send(c).text]                   # 200
        brain.reply = BrainTimeout("boom")
        bodies.append(self.send(c).text)                # 502
        brain.reply = "   "
        bodies.append(self.send(c).text)                # 502 empty
        bodies += [self.send(c).text,                   # 429 daily cap
                   c.get("/gapi/history").text,
                   c.get("/gapi/ping").text]
        _, c2, _ = self.make()
        self.open_page(c2)
        rate = [c2.get("/gapi/history") for _ in range(gw.RATE_BURST + 5)]
        bodies.append(rate[-1].text)                    # 429 rate
        for b in bodies:
            self.assertNotIn("—", b)

    def test_recorded_version_is_the_served_version(self):
        _, c, _ = self.make()
        self.open_page(c)
        self.consent(c)
        data = json.loads((self.tmp / "data" / "guests_consent.json").read_text())
        self.assertEqual(data["entries"][0]["terms_version"], gw.terms_version())


# ------------------------------------------------------------------ the page

class GuestPageTest(unittest.TestCase):
    """The page is a single static file with no JS harness in this repo, so
    these pin the specific client behaviours a review found broken. Each one
    fails against the shipped-before version of the block it slices."""

    @classmethod
    def setUpClass(cls):
        cls.src = gw.GUESTUI.read_text()
        body = cls.src.split("<script>", 1)[1]
        cls.js = body.rsplit("</script>", 1)[0]

    def slice(self, start: str, end: str) -> str:
        i = self.js.index(start)
        j = self.js.index(end, i)
        return self.js[i:j]

    def test_boot_failure_keeps_the_consent_gate_up(self):
        # The old catch did hideModal() without lockChat(), so a transient
        # /gapi/history failure left a first-time guest with no gate at all and
        # a fully usable composer.
        boot = self.js[self.js.index("// boot:"):]
        catch = boot[boot.index("} catch (e) {"):]
        self.assertIn("showModal()", catch)
        self.assertIn("input.disabled = true", catch)
        self.assertNotIn("hideModal()", catch)

    def test_modal_errors_render_inside_the_modal(self):
        # note() appends into #chat, which sits UNDER the 65%-black veil.
        self.assertIn('id="modalerr"', self.src)
        okay = self.slice('$("b-okay").addEventListener', 'sendBtn.addEventListener')
        self.assertIn("modalNote(", okay)
        self.assertNotIn("note(\"Couldn't", okay)

    def test_okay_button_guards_against_a_double_tap(self):
        okay = self.slice('$("b-okay").addEventListener', 'sendBtn.addEventListener')
        self.assertIn("btn.disabled = true", okay)
        self.assertIn("if (btn.disabled) return", okay)

    def test_send_failure_waits_out_the_reply_and_keeps_the_typed_text(self):
        # /gapi/send holds the whole 60-180s brain call; Cloudflare's edge cuts
        # the request off around 125s (measured through the live tunnel) while
        # the server keeps going and stores the reply. A single resync fires too
        # early to see it, so both failure paths wait the transcript out.
        send = self.slice("async function send()", "// consent gate")
        self.assertEqual(send.count("await waitOut()"), 2)   # else + catch
        self.assertIn("const waitOut", send)
        self.assertIn("awaitReply(baseline", send)
        # Only claim failure when the reply genuinely never landed.
        self.assertIn("if (!sent)", send)
        self.assertIn("input.value = text", send)
        self.assertNotIn("Something went wrong", send)
        self.assertIn("may still be writing", send)

    def test_await_reply_polls_the_transcript_within_a_bounded_budget(self):
        fn = self.slice("async function awaitReply(", "async function send()")
        self.assertIn("Date.now() + budgetMs", fn)      # bounded, never forever
        self.assertIn("setTimeout", fn)                 # paced between polls
        self.assertIn("turns.length > baseline", fn)    # growth is the signal
        self.assertIn("renderAll(turns)", fn)           # render only once landed
        # The server writes the user turn and the reply together after the call
        # finishes, so the baseline must come from server-stored turns.
        self.assertIn("serverTurns = turns.length", self.src)
        self.assertIn("const baseline = serverTurns", self.src)
        self.assertIn("serverTurns = baseline + 2", self.src)

    def test_waiting_for_a_reply_does_not_wipe_the_visible_message(self):
        # renderAll() clears #chat, so polling with it would blank the guest's
        # own message every 3s. The poll reads without rendering.
        fn = self.slice("async function fetchTurns()", "async function awaitReply(")
        self.assertIn('api("/gapi/history")', fn)
        self.assertNotIn("renderAll", fn)

    def test_thinking_indicator_is_hidden_from_screen_readers(self):
        think = self.slice("function startThinking()", "function stopThinking")
        self.assertIn('d.setAttribute("aria-hidden", "true")', think)

    def test_chat_is_not_a_live_region_in_markup(self):
        # As markup it re-announced every restored bubble on load, plus the
        # once-a-second thinking counter on top.
        self.assertIn('<main id="chat">', self.src)
        self.assertIn('chat.setAttribute("aria-live", "polite")', self.js)

    def test_no_stale_midnight_promise(self):
        # The counter rolls over on the HOST's local date, not the guest's.
        self.assertNotIn("midnight", self.src)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_page_script_parses(self):
        p = self.enterContext(tempfile.TemporaryDirectory())
        js = Path(p) / "guest.js"
        js.write_text(self.js)
        r = subprocess.run([shutil.which("node"), "--check", str(js)],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)


# ------------------------------------------------------------------ run/serve

class RunTest(GuestWebCase):
    class _FakeConfig:
        seen: dict = {}

        def __init__(self, app, **kw):
            RunTest._FakeConfig.seen = dict(kw)

    def _fake_server(self, on_serve=None):
        class FakeServer:
            built = False
            served = False

            def __init__(self, config):
                FakeServer.built = True

            async def serve(self):
                FakeServer.served = True
                if on_serve:
                    on_serve()
        return FakeServer

    def test_uvicorn_runs_with_proxy_headers_disabled(self):
        # cloudflared connects from 127.0.0.1 and sets X-Forwarded-For to the
        # guest's PUBLIC ip; uvicorn's default proxy_headers=True trusts that
        # (127.0.0.1 is in forwarded_allow_ips) and rewrites request.client, so
        # the loopback guard would 403 every real guest behind the tunnel.
        wt, _, _ = self.make()
        server = self._fake_server()
        with mock.patch("uvicorn.Config", self._FakeConfig), \
                mock.patch("uvicorn.Server", server):
            asyncio.run(wt.run())
        seen = self._FakeConfig.seen
        self.assertTrue(server.served)
        self.assertIs(seen["proxy_headers"], False)
        self.assertIs(seen["access_log"], False)

    def test_forwarded_for_cannot_change_the_guard(self):
        _, c, _ = self.make()
        r = c.get(f"/g/{VTOK}", headers={"x-forwarded-for": "8.8.8.8"})
        self.assertEqual(r.status_code, 200)   # a header cannot lock a guest out
        wt, _, _ = self.make()
        far = TestClient(wt.app, base_url="https://testserver",
                         client=("8.8.8.8", 40000))
        r = far.get("/gapi/ping", headers={"x-forwarded-for": "127.0.0.1"})
        self.assertEqual(r.status_code, 403)   # ...nor let one in

    def test_port_collision_with_the_owner_app_refuses_to_start(self):
        # If the owner's app won the race for the port the tunnel points at, the
        # full owner API would be publicly reachable.
        owner_port = Config().web.port
        wt, _, _ = self.make(block=guests_block(port=owner_port))
        server = self._fake_server()
        with mock.patch("uvicorn.Config", self._FakeConfig), \
                mock.patch("uvicorn.Server", server):
            asyncio.run(wt.run())
        self.assertFalse(server.built)
        self.assertFalse(server.served)

    def test_bind_failure_never_stops_the_daemon(self):
        # uvicorn calls sys.exit() when it cannot bind; main.py only guards the
        # constructor, so that SystemExit would escape asyncio.gather and take
        # the whole daemon into a launchd restart loop.
        wt, _, _ = self.make()

        def boom():
            raise SystemExit(3)

        with mock.patch("uvicorn.Config", self._FakeConfig), \
                mock.patch("uvicorn.Server", self._fake_server(boom)):
            asyncio.run(wt.run())      # returns instead of propagating

    def test_serve_failure_never_stops_the_daemon(self):
        wt, _, _ = self.make()

        def boom():
            raise OSError("address already in use")

        with mock.patch("uvicorn.Config", self._FakeConfig), \
                mock.patch("uvicorn.Server", self._fake_server(boom)):
            asyncio.run(wt.run())

    def test_non_loopback_host_is_forced_back_to_loopback(self):
        wt, _, _ = self.make(block=guests_block(host="0.0.0.0"))
        with mock.patch("uvicorn.Config", self._FakeConfig), \
                mock.patch("uvicorn.Server", self._fake_server()):
            asyncio.run(wt.run())
        self.assertEqual(self._FakeConfig.seen["host"], "127.0.0.1")


if __name__ == "__main__":
    unittest.main()

class RootPathTest(GuestWebCase):
    """A bare-domain tap is a real failure mode, not a hypothetical: chat apps
    linkify a hostname written in prose, so the host alone gets opened instead
    of the invite link. It used to return FastAPI's raw {"detail":"Not Found"},
    which reads as a broken link to the person you just invited."""

    def test_bare_host_explains_itself_instead_of_raw_json(self):
        _, c, _ = self.make()
        r = c.get("/")
        self.assertEqual(r.status_code, 404)            # nothing IS here
        self.assertIn("text/html", r.headers["content-type"])
        self.assertNotIn("detail", r.text)              # not the framework default
        self.assertIn("personal link", r.text)
        # Must not confirm an invite exists, name the owner, or name a guest.
        self.assertNotIn("Adeptti", r.text)
        self.assertNotIn("Alikhan", r.text)
        self.assertNotIn("Wilma", r.text)

    def test_bare_host_sends_a_known_guest_to_their_chat(self):
        _, c, _ = self.make()
        self.assertEqual(self.open_page(c).status_code, 200)   # sets the cookie
        r = c.get("/", follow_redirects=False)
        self.assertIn(r.status_code, (302, 307))
        self.assertEqual(r.headers["location"], "/g/")

    def test_bare_host_gives_an_unknown_cookie_no_page(self):
        _, c, _ = self.make()
        c.cookies.set(gw.COOKIE, "0" * 32)
        r = c.get("/", follow_redirects=False)
        self.assertEqual(r.status_code, 404)
        self.assertNotIn("Message Ymir", r.text)

    def test_bare_host_respects_a_revoked_master_switch(self):
        _, c, _ = self.make()
        self.open_page(c)
        self.write_config(guests_block(enabled=False))
        r = c.get("/", follow_redirects=False)
        self.assertEqual(r.status_code, 404)


# ------------------------------------------------- per-guest personalization

def trusted_block(**vover):
    """Roster where wilma is a trusted, persona'd, brief-enabled guest and
    cody stays a stock standard guest — the contrast every test here needs."""
    v = {"id": "wilma", "name": "Wilma", "token": VTOK, "enabled": True,
         "tier": "trusted", "persona": "She is a long-time family friend.",
         "accent_hue": 340, "page_title": "Wilma's Ymir", "brief": True}
    v.update(vover)
    return guests_block(people=[
        v,
        {"id": "cody", "name": "Cody", "token": CTOK, "enabled": True},
    ])


class FakeHooks:
    """Records the three calls guestweb may make; nothing else exists."""

    def __init__(self, built="Good morning. Fake brief.",
                 prefs="Your brief settings: fake.",
                 setr="Changed. This applies from your next brief."):
        self.calls = []
        self._built, self._prefs, self._setr = built, prefs, setr

    async def build(self):
        self.calls.append(("build",))
        if isinstance(self._built, Exception):
            raise self._built
        return self._built

    async def prefs_text(self):
        self.calls.append(("prefs_text",))
        return self._prefs

    async def set_pref(self, field, value):
        self.calls.append(("set_pref", field, value))
        return self._setr


class TierRoutingTest(GuestWebCase):
    def _flow(self, block, token=VTOK, text="hello there"):
        wt, c, brain = self.make(block=block)
        self.open_page(c, token)
        self.consent(c)
        r = c.post("/gapi/send", json={"text": text})
        return r, brain

    def test_trusted_tier_routes_to_trusted_guest_chat(self):
        r, brain = self._flow(trusted_block())
        self.assertEqual(r.status_code, 200)
        self.assertEqual(brain.calls[-1]["method"], "trusted_guest_chat")

    def test_standard_guest_stays_on_guest_chat(self):
        r, brain = self._flow(trusted_block(), token=CTOK)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(brain.calls[-1]["method"], "guest_chat")

    def test_unknown_tier_fails_closed_to_guest_chat(self):
        for bogus in ("TRUSTED", "admin", 1, True, None, ["trusted"]):
            self.clear_device_bindings()
            block = trusted_block(tier=bogus)
            block.update(daily_message_cap=50, global_daily_cap=50)
            r, brain = self._flow(block)
            self.assertEqual(r.status_code, 200)
            self.assertEqual(brain.calls[-1]["method"], "guest_chat",
                             f"tier={bogus!r} must not widen")

    def test_tier_is_read_live_per_send(self):
        wt, c, brain = self.make(block=trusted_block())
        self.open_page(c)
        self.consent(c)
        c.post("/gapi/send", json={"text": "one"})
        self.assertEqual(brain.calls[-1]["method"], "trusted_guest_chat")
        self.write_config(trusted_block(tier="standard"))
        c.post("/gapi/send", json={"text": "two"})
        self.assertEqual(brain.calls[-1]["method"], "guest_chat")


class DealershipGuestRoutingTest(GuestWebCase):
    """The workbook desk is a narrow, live-revocable guest capability."""

    @staticmethod
    def business_block(value=True):
        block = guests_block()
        block["people"][0]["business"] = value
        return block

    def test_a_business_question_uses_the_desk_without_brain_or_quota(self):
        desk = FakeDesk()
        wt, c, brain = self.make(
            block=self.business_block(), desks={"wilma": desk})
        self.open_page(c)
        self.consent(c)

        r = self.send(c, "How many cars are on the lot?")

        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["reply"], desk.reply)
        self.assertNotIn("remaining", r.json())
        self.assertEqual(desk.asked, ["How many cars are on the lot?"])
        self.assertEqual(brain.calls, [])
        usage = json.loads(
            (self.tmp / "data" / "guests_usage.json").read_text())
        self.assertEqual(usage["business"]["wilma"], 1)
        self.assertEqual(usage["per_guest"], {})
        turns = c.get("/gapi/history").json()["turns"]
        self.assertEqual([t["text"] for t in turns],
                         ["How many cars are on the lot?", desk.reply])
        self.assertIs(wt._desks["wilma"], desk)

    def test_ordinary_chat_from_a_business_guest_stays_ordinary_chat(self):
        desk = FakeDesk(handles=False)
        _, c, brain = self.make(
            block=self.business_block(), desks={"wilma": desk})
        self.open_page(c)
        self.consent(c)
        self.assertEqual(
            self.send(c, "Help me word a thank-you note").status_code, 200)
        self.assertEqual(desk.asked, [])
        self.assertEqual(len(brain.calls), 1)

    def test_the_live_business_flag_revokes_the_desk_without_a_restart(self):
        block = self.business_block()
        desk = FakeDesk()
        _, c, brain = self.make(block=block, desks={"wilma": desk})
        self.open_page(c)
        self.consent(c)
        self.assertEqual(self.send(c, "inventory count").json()["reply"],
                         desk.reply)

        block["people"][0]["business"] = False
        self.write_config(block)
        self.assertEqual(self.send(c, "inventory count").status_code, 200)
        self.assertEqual(len(desk.asked), 1)
        self.assertEqual(len(brain.calls), 1)

    def test_only_the_exact_boolean_true_grants_business(self):
        for value in (False, None, "true", 1, "yes"):
            with self.subTest(value=value):
                wt, _, _ = self.make(block=self.business_block(value))
                guest = wt._guest_for_token(VTOK, self.business_block(value))
                self.assertIs(guest["business"], False)
        wt, _, _ = self.make(block=self.business_block(True))
        guest = wt._guest_for_token(VTOK, self.business_block(True))
        self.assertIs(guest["business"], True)

    def test_a_desk_failure_never_falls_through_to_the_brain(self):
        for failure in ("handles", "ask"):
            with self.subTest(failure=failure):
                shutil.rmtree(self.tmp / "data" / "guests",
                              ignore_errors=True)
                desk = FakeDesk(fail=failure)
                _, c, brain = self.make(
                    block=self.business_block(), desks={"wilma": desk})
                self.open_page(c)
                self.consent(c)
                self.assertEqual(
                    self.send(c, "inventory count").status_code, 502)
                self.assertEqual(brain.calls, [])

    def test_business_work_has_its_own_daily_ceiling(self):
        block = self.business_block()
        block["business_daily_cap"] = 2
        desk = FakeDesk()
        _, c, brain = self.make(
            block=block, desks={"wilma": desk})
        self.open_page(c)
        self.consent(c)
        self.assertEqual(self.send(c, "inventory one").status_code, 200)
        self.assertEqual(self.send(c, "inventory two").status_code, 200)
        r = self.send(c, "inventory three")
        self.assertEqual(r.status_code, 429)
        self.assertEqual(r.json()["scope"], "rate")
        self.assertEqual(len(desk.asked), 2)
        self.assertEqual(brain.calls, [])


class PersonaPromptTest(GuestWebCase):
    def _sys_for(self, block, token=VTOK):
        wt, c, brain = self.make(block=block)
        self.open_page(c, token)
        self.consent(c)
        c.post("/gapi/send", json={"text": "hi"})
        return brain.calls[-1]["system"]

    def test_persona_reaches_only_its_own_guest(self):
        sysmsg = self._sys_for(trusted_block())
        self.assertIn("She is a long-time family friend.", sysmsg)
        other = self._sys_for(trusted_block(), token=CTOK)
        self.assertNotIn("family friend", other)

    def test_persona_is_truncated_not_trusted(self):
        big = "x" * (gw.PERSONA_MAX * 2)
        sysmsg = self._sys_for(trusted_block(persona=big))
        self.assertNotIn(big, sysmsg)
        self.assertIn("x" * gw.PERSONA_MAX, sysmsg)

    def test_every_variant_keeps_the_disclosure_clause_and_order(self):
        variants = [
            gw.GuestWebTransport._system("Ann"),
            gw.GuestWebTransport._system("Ann", persona="briefing text"),
            gw.GuestWebTransport._system("Ann", tier="trusted"),
            gw.GuestWebTransport._system("Ann", persona="p", tier="trusted",
                                         brief=True),
        ]
        for sysmsg in variants:
            for phrase in ("reads guest conversations", "Never deny it",
                           "never hedge", "never say you do not know"):
                self.assertIn(phrase, sysmsg)
            self.assertLess(sysmsg.index("never speak as him"),
                            sysmsg.index("Third, and it overrides"))

    def test_trusted_variant_is_honest_about_search(self):
        std = gw.GuestWebTransport._system("Ann")
        self.assertIn("no tools", std)
        self.assertIn("no web access", std)
        trusted = gw.GuestWebTransport._system("Ann", tier="trusted")
        self.assertNotIn("no web access", trusted)
        self.assertIn("web searches", trusted)
        # still no local anything
        self.assertIn("no access to anyone's files", trusted)

    def test_brief_commands_are_mentioned_only_when_wired(self):
        with_brief = gw.GuestWebTransport._system("Ann", brief=True)
        self.assertIn("brief help", with_brief)
        without = gw.GuestWebTransport._system("Ann")
        self.assertNotIn("brief help", without)


class PageIdentityTest(GuestWebCase):
    def test_title_and_accent_are_substituted(self):
        _, c, _ = self.make(block=trusted_block())
        page = self.open_page(c).text
        self.assertIn("Wilma&#x27;s Ymir", page)
        self.assertIn("hsl(340", page)
        self.assertNotIn("{{PAGE_TITLE}}", page)
        self.assertNotIn("{{ACCENT_H}}", page)

    def test_defaults_when_fields_are_absent(self):
        _, c, _ = self.make()          # stock roster: no identity fields
        page = self.open_page(c).text
        self.assertIn(gw.DEFAULT_PAGE_TITLE, page)
        self.assertIn(f"hsl({gw.DEFAULT_ACCENT_HUE}", page)

    def test_bad_hue_falls_back_and_cannot_inject_css(self):
        for bad in ("340) } body{display:none} x(", -1, 400, "9fe8f2", None):
            self.clear_device_bindings()
            _, c, _ = self.make(block=trusted_block(accent_hue=bad))
            page = self.open_page(c).text
            self.assertIn(f"hsl({gw.DEFAULT_ACCENT_HUE}", page)
            self.assertNotIn("display:none", page)

    def test_title_is_escaped(self):
        _, c, _ = self.make(block=trusted_block(
            page_title='<script>alert(1)</script>'))
        page = self.open_page(c).text
        self.assertNotIn("<script>alert(1)</script>", page)


class BriefCommandTest(GuestWebCase):
    def _ready(self, hooks=None, block=None, token=VTOK):
        hooks = hooks if hooks is not None else FakeHooks()
        wt, c, brain = self.make(block=block or trusted_block(),
                                 briefs={"wilma": hooks})
        self.open_page(c, token)
        self.consent(c)
        return wt, c, brain, hooks

    def test_help_settings_and_set_hit_hooks_not_brain(self):
        _, c, brain, hooks = self._ready()
        r = c.post("/gapi/send", json={"text": "brief help"})
        self.assertEqual(r.status_code, 200)
        self.assertIn("brief settings", r.json()["reply"])
        r = c.post("/gapi/send", json={"text": "Brief Settings"})
        self.assertIn("fake", r.json()["reply"])
        r = c.post("/gapi/send", json={"text": "brief set roles ops, pm"})
        self.assertIn("Changed", r.json()["reply"])
        self.assertEqual(brain.calls, [])            # no model involved
        self.assertIn(("set_pref", "roles", "ops, pm"), hooks.calls)

    def test_deterministic_commands_spend_no_quota(self):
        _, c, brain, hooks = self._ready()
        before = c.get("/gapi/history").json()["remaining"]
        c.post("/gapi/send", json={"text": "brief help"})
        c.post("/gapi/send", json={"text": "brief settings"})
        after = c.get("/gapi/history").json()["remaining"]
        self.assertEqual(before, after)

    def test_send_brief_builds_charges_and_caps(self):
        _, c, brain, hooks = self._ready()
        before = c.get("/gapi/history").json()["remaining"]
        r = c.post("/gapi/send", json={"text": "brief"})
        self.assertEqual(r.status_code, 200)
        self.assertIn("Fake brief", r.json()["reply"])
        self.assertEqual(hooks.calls.count(("build",)), 1)
        self.assertEqual(c.get("/gapi/history").json()["remaining"], before - 1)
        r = c.post("/gapi/send", json={"text": "send my brief"})
        self.assertEqual(r.status_code, 200)
        r = c.post("/gapi/send", json={"text": "brief now"})
        self.assertEqual(r.status_code, 429)         # BRIEF_DAILY_CAP == 2
        self.assertEqual(r.json().get("scope"), "rate")  # composer stays alive
        self.assertEqual(hooks.calls.count(("build",)), 2)
        # normal chat still works after the brief cap
        r = c.post("/gapi/send", json={"text": "hello"})
        self.assertEqual(r.status_code, 200)

    def test_brief_commands_do_not_exist_for_other_guests(self):
        _, c, brain, hooks = self._ready(token=CTOK)
        r = c.post("/gapi/send", json={"text": "brief"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(hooks.calls, [])
        self.assertEqual(brain.calls[-1]["method"], "guest_chat")
        self.assertEqual(brain.calls[-1]["prompt"], "brief")

    def test_brief_flag_without_hooks_falls_through_to_chat(self):
        wt, c, brain = self.make(block=trusted_block())   # no briefs injected
        self.open_page(c)
        self.consent(c)
        r = c.post("/gapi/send", json={"text": "brief"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(brain.calls[-1]["method"], "trusted_guest_chat")

    def test_brief_flag_revokes_live_from_config(self):
        _, c, brain, hooks = self._ready()
        self.write_config(trusted_block(brief=False))
        c.post("/gapi/send", json={"text": "brief"})
        self.assertEqual(hooks.calls, [])
        self.assertEqual(brain.calls[-1]["method"], "trusted_guest_chat")

    def test_command_turns_land_in_the_transcript(self):
        _, c, brain, hooks = self._ready()
        c.post("/gapi/send", json={"text": "brief settings"})
        turns = c.get("/gapi/history").json()["turns"]
        self.assertEqual(turns[-2]["text"], "brief settings")
        self.assertIn("fake", turns[-1]["text"])

    def test_gate_keys_are_not_settable_fields(self):
        _, c, brain, hooks = self._ready()
        for attack in ("brief set enabled true",
                       "brief set send_to_her true",
                       "brief set her_imessage +15550001111",
                       "brief set hour 3"):
            r = c.post("/gapi/send", json={"text": attack})
            self.assertEqual(r.status_code, 200)
            self.assertIn("brief settings", r.json()["reply"])  # help text
        self.assertEqual([c for c in hooks.calls if c[0] == "set_pref"], [])

    def test_hook_failure_is_a_clean_502_not_a_charge(self):
        hooks = FakeHooks()

        async def boom():
            raise RuntimeError("nope")
        hooks.prefs_text = boom
        _, c, brain, _ = self._ready(hooks=hooks)
        before = c.get("/gapi/history").json()["remaining"]
        r = c.post("/gapi/send", json={"text": "brief settings"})
        self.assertEqual(r.status_code, 502)
        self.assertEqual(c.get("/gapi/history").json()["remaining"], before)


class BriefCommandParserTest(unittest.TestCase):
    def test_send_shapes(self):
        for t in ("brief", "Brief", "  my   brief ", "send my brief",
                  "BRIEF NOW", "morning brief", "brief me"):
            self.assertEqual(gw._brief_command(t), ("send",), t)

    def test_ordinary_sentences_stay_chat(self):
        for t in ("give me a brief summary", "what is a policy brief",
                  "briefly, why is the sky blue", "tell me about my brief day",
                  "can you send my brief thoughts to him"):
            self.assertIsNone(gw._brief_command(t), t)

    def test_set_parses_field_and_preserves_value_case(self):
        self.assertEqual(gw._brief_command("brief set geo Springfield; NYC"),
                         ("set", "geo", "Springfield; NYC"))
        self.assertEqual(gw._brief_command("Brief Set Weather Springfield, IL"),
                         ("set", "weather", "Springfield, IL"))

    def test_malformed_set_shows_help_instead_of_chatting(self):
        for t in ("brief set", "brief set bogus x", "brief set roles",
                  "brief set enabled true", "brief set weather " + "x" * 300):
            self.assertEqual(gw._brief_command(t), ("help",), t)


class BrainTrustedGuestChatTest(unittest.TestCase):
    """The trusted-guest lock: exactly WebSearch, nothing else, no owner
    memory, correct principal. Sibling of BrainGuestChatTest above."""

    def _brain(self):
        from ymir.brain import Brain
        return Brain(Config())

    def test_websearch_only_posture(self):
        from ymir.brain import _TRUSTED_GUEST_DENY
        brain = self._brain()
        recorded = {}

        async def fake_cc(prompt, system="", model="", allowed_tools=None,
                          disallowed_tools="", permission_mode="",
                          timeout=0, **kw):
            recorded.update(allowed_tools=allowed_tools,
                            disallowed_tools=disallowed_tools,
                            permission_mode=permission_mode)
            return "hi"

        brain._cc = fake_cc
        out = asyncio.run(brain.trusted_guest_chat("hello"))
        asyncio.run(brain.close())
        self.assertEqual(out, "hi")
        self.assertEqual(recorded["allowed_tools"], ["WebSearch"])
        self.assertEqual(recorded["disallowed_tools"], _TRUSTED_GUEST_DENY)
        self.assertEqual(recorded["permission_mode"], "manual")
        self.assertNotIn("WebSearch", _TRUSTED_GUEST_DENY)
        for tool in ("Bash", "Write", "Edit", "NotebookEdit", "Task",
                     "WebFetch", "Read", "Glob", "Grep", "NotebookRead", "LS"):
            self.assertIn(tool, _TRUSTED_GUEST_DENY)

    def test_binds_the_search_only_principal(self):
        from ymir import capabilities as C
        brain = self._brain()
        seen = {}

        async def fake_cc(prompt, **kw):
            who = C.current_principal()
            plan = C.plan_call(["WebSearch"], brain.cfg)
            seen.update(name=who.name,
                        caps=sorted(C.profile(who.name, who.declared)),
                        allowed=plan.allowed, settings=plan.settings)
            return "ok"

        brain._cc = fake_cc
        asyncio.run(brain.trusted_guest_chat("hi"))
        asyncio.run(brain.close())
        self.assertEqual(seen["name"], C.TRUSTED_GUEST_PRINCIPAL)
        self.assertEqual(seen["caps"], [C.SEARCH])
        self.assertEqual(seen["allowed"], ("WebSearch",))
        deny = json.loads(seen["settings"])["permissions"]["deny"]
        self.assertNotIn("WebSearch", deny)
        for bare in ("Read", "Glob", "Grep", "NotebookRead", "WebFetch",
                     "mcp__*"):
            self.assertIn(bare, deny)

    def test_manifest_grants_search_and_nothing_else(self):
        from ymir import capabilities as C
        self.assertEqual(C.profile(C.TRUSTED_GUEST_PRINCIPAL),
                         frozenset({C.SEARCH}))
        # and the reserved name really is not a plugin module
        import pathlib
        import ymir.plugins as P
        pdir = pathlib.Path(list(P.__path__)[0])
        self.assertFalse((pdir / "trusted_guest.py").exists())

    def test_with_facts_is_never_called(self):
        brain = self._brain()
        facts = []
        brain._with_facts = lambda *a, **k: facts.append(1) or "poisoned"

        async def fake_cc(prompt, **kw):
            return "ok"

        brain._cc = fake_cc
        asyncio.run(brain.trusted_guest_chat(
            "hello", history=[{"role": "user", "content": "a"}]))
        asyncio.run(brain.close())
        self.assertEqual(facts, [])


class BriefCommandBudgetTest(GuestWebCase):
    """The free (Max-free) brief commands still carry a bound: they write state
    and reach the network, so an emptied message cap must not leave them
    running all day at the token-bucket rate."""

    def _ready(self):
        hooks = FakeHooks()
        wt, c, brain = self.make(block=trusted_block(),
                                 briefs={"wilma": hooks})
        self.open_page(c)
        self.consent(c)
        return wt, c, brain, hooks

    @staticmethod
    def _refill(wt):
        """Hand the per-guest token bucket back. The bucket is a SECOND, faster
        limiter with its own tests; draining it would mask the daily cap this
        class is about."""
        wt._buckets.clear()

    def test_commands_are_capped_per_day(self):
        wt, c, brain, hooks = self._ready()
        for _ in range(gw.COMMAND_DAILY_CAP):
            self._refill(wt)
            r = c.post("/gapi/send", json={"text": "brief settings"})
            self.assertEqual(r.status_code, 200)
        self._refill(wt)
        r = c.post("/gapi/send", json={"text": "brief settings"})
        self.assertEqual(r.status_code, 429)
        self.assertEqual(r.json().get("scope"), "rate")   # composer survives
        self.assertEqual(len(hooks.calls), gw.COMMAND_DAILY_CAP)

    def test_the_cap_is_charged_before_the_work_and_never_refunded(self):
        hooks = FakeHooks()

        async def boom():
            raise RuntimeError("nope")
        hooks.prefs_text = boom
        wt, c, brain = self.make(block=trusted_block(),
                                 briefs={"wilma": hooks})
        self.open_page(c)
        self.consent(c)
        for _ in range(gw.COMMAND_DAILY_CAP):
            self._refill(wt)
            self.assertEqual(
                c.post("/gapi/send", json={"text": "brief settings"}).status_code,
                502)
        # failures consumed the budget: no free retry loop for tuning a payload
        self._refill(wt)
        self.assertEqual(
            c.post("/gapi/send", json={"text": "brief settings"}).status_code,
            429)

    def test_the_command_cap_does_not_touch_the_message_cap(self):
        wt, c, brain, hooks = self._ready()
        before = c.get("/gapi/history").json()["remaining"]
        c.post("/gapi/send", json={"text": "brief settings"})
        self.assertEqual(c.get("/gapi/history").json()["remaining"], before)
        r = c.post("/gapi/send", json={"text": "hello"})   # chat still fine
        self.assertEqual(r.status_code, 200)


class ReviewRegressionTest(GuestWebCase):
    """Each test here corresponds to a defect an adversarial review confirmed
    on 2026-07-29. They are cheap to keep and expensive to rediscover."""

    def _ready(self, hooks=None, block=None):
        hooks = hooks if hooks is not None else FakeHooks()
        wt, c, brain = self.make(block=block or trusted_block(),
                                 briefs={"wilma": hooks})
        self.open_page(c)
        self.consent(c)
        return wt, c, brain, hooks

    def test_brief_requires_the_trusted_tier_not_just_the_flag(self):
        # A brief reaches the network. A standard-tier guest is promised
        # "no web access", so the commands must not exist for them.
        _, c, brain, hooks = self._ready(
            block=trusted_block(tier="standard"))
        r = c.post("/gapi/send", json={"text": "brief"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(hooks.calls, [])
        self.assertEqual(brain.calls[-1]["method"], "guest_chat")

    def test_a_failed_build_does_not_burn_the_daily_brief_allowance(self):
        hooks = FakeHooks()

        async def boom():
            hooks.calls.append(("build",))
            raise RuntimeError("agent died")
        hooks.build = boom
        block = trusted_block()
        # a roomy MESSAGE cap: this test is about the separate brief allowance,
        # and a failed build still charges a message (the CLI really ran)
        block.update(daily_message_cap=20, global_daily_cap=20)
        _, c, brain, _ = self._ready(hooks=hooks, block=block)
        for _ in range(3):
            r = c.post("/gapi/send", json={"text": "brief"})
            self.assertEqual(r.status_code, 502)
        # three failures, allowance untouched, so a working build still lands
        hooks.build = FakeHooks().build
        r = c.post("/gapi/send", json={"text": "brief"})
        self.assertEqual(r.status_code, 200)

    def test_an_unavailable_brain_refunds_the_brief_message(self):
        hooks = FakeHooks()

        async def unavailable():
            from ymir.brain import BrainUnavailable
            raise BrainUnavailable("no claude on PATH")
        hooks.build = unavailable
        _, c, brain, _ = self._ready(hooks=hooks)
        before = c.get("/gapi/history").json()["remaining"]
        r = c.post("/gapi/send", json={"text": "brief"})
        self.assertEqual(r.status_code, 502)
        self.assertEqual(c.get("/gapi/history").json()["remaining"], before)

    def test_a_successful_brief_charges_exactly_one_slot(self):
        _, c, brain, hooks = self._ready()
        c.post("/gapi/send", json={"text": "brief"})
        c.post("/gapi/send", json={"text": "brief"})
        r = c.post("/gapi/send", json={"text": "brief"})
        self.assertEqual(r.status_code, 429)
        self.assertEqual(hooks.calls.count(("build",)), gw.BRIEF_DAILY_CAP)

    def test_command_replies_carry_no_remaining_and_never_cap_the_composer(self):
        # remaining == 0 on a 200 disables the composer for the session, and a
        # command spends no message quota, so it must not report one.
        _, c, brain, hooks = self._ready()
        r = c.post("/gapi/send", json={"text": "brief settings"})
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("remaining", r.json())

    def test_persona_guests_are_told_they_can_read_the_briefing_back(self):
        sysmsg = gw.GuestWebTransport._system("Ann", persona="a briefing")
        for phrase in ("read the briefing back", "quote", "Never deny that it"
                       " exists"):
            self.assertIn(phrase, sysmsg)
        self.assertLess(sysmsg.index("Do not discuss your configuration"),
                        sysmsg.index("read the briefing back"))

    def test_the_terms_describe_the_briefing_and_every_third_party(self):
        page = gw.GUESTUI.read_text()
        terms = page[page.index('<h2 id="m-title"'):page.index('<p id="cancelmsg"')]
        for phrase in ("Adeptti can write a short note about who you are",
                       "word for word", "Open-Meteo", "outside search engine"):
            self.assertIn(phrase, terms)
        # the old absolute claims that a persona made false are gone
        self.assertNotIn("It only knows what you type.", terms)
        self.assertNotIn("Nobody else.", terms)


class PlainTextRenderingTest(GuestWebCase):
    """The page renders replies with textContent, so markdown reaches the
    guest as literal punctuation. Caught live on Wilma's first real
    question, where hotel names arrived as **Days Inn** and every source link
    as [title](url)."""

    def test_flattens_the_markdown_seen_in_production(self):
        raw = ("**Cheapest that still checks out:**\n"
               "- **Gateway Hotel (NE DC)** - ~$82\n\n"
               "Sources:\n"
               "- [Travelocity - Washington Hotels](https://www.travelocity.com/x)")
        out = gw._plain_text(raw)
        self.assertNotIn("**", out)
        self.assertNotIn("](", out)
        self.assertIn("Cheapest that still checks out:", out)
        self.assertIn("Gateway Hotel (NE DC)", out)
        # both the label and the URL survive, since she cannot tap it
        self.assertIn("Travelocity - Washington Hotels: https://www.travelocity.com/x", out)

    def test_headers_and_bullets_normalize(self):
        out = gw._plain_text("## Picks\n* one\n+ two\n- three")
        self.assertTrue(out.startswith("Picks"))
        self.assertEqual(out.count("- "), 3)

    def test_leaves_ordinary_prose_and_math_alone(self):
        for keep in ("2 * 3 = 6", "she said 5*5", "a plain sentence.",
                     "https://example.com/a_b", "cost ~$120-170 for one night"):
            self.assertEqual(gw._plain_text(keep), keep, keep)

    def test_the_reply_path_applies_it(self):
        brain = FakeBrain(reply="**bold** and [a link](https://x.example/y)")
        wt, c, _ = self.make(brain=brain, block=trusted_block())
        self.open_page(c)
        self.consent(c)
        r = c.post("/gapi/send", json={"text": "hi"})
        body = r.json()["reply"]
        self.assertNotIn("**", body)
        self.assertNotIn("](", body)
        self.assertIn("https://x.example/y", body)
        # and the stored transcript is clean too, so history stays readable
        turns = c.get("/gapi/history").json()["turns"]
        self.assertNotIn("**", turns[-1]["text"])

    def test_the_prompt_warns_the_model_first(self):
        sysmsg = gw.GuestWebTransport._system("Ann")
        self.assertIn("PLAIN TEXT", sysmsg)
        self.assertIn("asterisks", sysmsg)


# ---------------------------------------------------- metering every door
# Everything below corresponds to a defect a red-team audit probe-verified on
# 2026-07-30, against the live deployment. Each test fails on the code that
# shipped before it.

class CookieGuessMeteringTest(GuestWebCase):
    """Token guessing was metered, counted and logged on exactly ONE route.

    Moving the guess out of the path and into the COOKIE bought unlimited
    valid-vs-invalid answers from "/" (307 vs 404) and from every /gapi/*
    handler (they resolved the guest BEFORE charging anything, so an
    unresolved cookie 401'd having consumed nothing). Measured before the fix:
    2000 wrong-token cookies on "/" returned 2000 404s in 1.20s with
    `_page_misses` at 0 and zero log lines, while the same guesses against
    /g/<token> produced 429s and a log line.
    """

    def test_root_cookie_guessing_is_bucketed_counted_and_logged(self):
        cap = self.capture_logs()
        wt, c, _ = self.make()
        codes = []
        for i in range(gw.PAGE_BURST + 20):
            codes.append(c.get("/", follow_redirects=False,
                               headers={"cookie": f"ymir_guest=wrong{i:028d}"}
                               ).status_code)
        self.assertIn(429, codes)                    # the bucket really binds
        self.assertEqual(codes[0], 404)              # ...after a normal answer
        self.assertGreater(wt._page_misses, 0)       # and it is counted
        self.assertIn("guest link misses", cap.text())

    def test_gapi_cookie_guessing_is_bucketed_counted_and_logged(self):
        cap = self.capture_logs()
        wt, c, _ = self.make()
        codes = []
        for i in range(gw.PAGE_BURST + 20):
            codes.append(c.get("/gapi/history",
                               headers={"cookie": f"ymir_guest=wrong{i:028d}"}
                               ).status_code)
        self.assertEqual(codes[0], 401)
        self.assertIn(429, codes)
        self.assertEqual(wt._page_misses, gw.PAGE_BURST)
        self.assertIn("guest link misses", cap.text())

    def test_every_gapi_route_charges_an_unresolved_cookie(self):
        bad = {"cookie": "ymir_guest=" + "w" * 40}
        for verb, path, body in (("get", "/gapi/history", None),
                                 ("post", "/gapi/send", {"text": "hi"}),
                                 ("post", "/gapi/consent", {"accept": True}),
                                 ("post", "/gapi/forget", {"confirm": True})):
            wt, c, _ = self.make()
            kw = {"headers": bad} if body is None else {"headers": bad,
                                                        "json": body}
            r = getattr(c, verb)(path, **kw)
            self.assertEqual(r.status_code, 401, msg=path)
            self.assertEqual(wt._page_misses, 1, msg=path)
            api = [b for k, b in wt._buckets.items()
                   if k.startswith("@api:")]
            self.assertEqual(len(api), 1, msg=path)
            self.assertEqual(api[0].tokens, gw.PAGE_BURST - 1, msg=path)

    def test_a_missing_cookie_is_charged_but_is_not_a_link_miss(self):
        # An unauthenticated poke costs the shared budget (it is still an
        # unauthenticated request), but it is not a failed credential, so it
        # must not read as a guessing campaign in the log.
        wt, c, _ = self.make()
        self.assertEqual(c.get("/gapi/history").status_code, 401)
        self.assertEqual(wt._page_misses, 0)
        api = [b for k, b in wt._buckets.items() if k.startswith("@api:")]
        self.assertEqual(len(api), 1)
        self.assertEqual(api[0].tokens, gw.PAGE_BURST - 1)

    def test_exhaustion_cannot_reveal_a_valid_cookie(self):
        _, c, _ = self.make()
        source = {"CF-Connecting-IP": "203.0.113.44"}
        for i in range(gw.PAGE_BURST):
            c.get("/gapi/history", headers={
                **source, "cookie": f"ymir_guest=wrong{i:028d}"})
        bad = c.get("/gapi/history", headers={
            **source, "cookie": "ymir_guest=" + "w" * 40})
        real = c.get("/gapi/history", headers={
            **source, "cookie": f"ymir_guest={VTOK}"})
        self.assertEqual(bad.status_code, 429)
        self.assertEqual(real.status_code, 429)
        self.assertEqual(bad.content, real.content)

    def test_a_real_guest_pays_from_their_own_bucket(self):
        # The whole reason metering the miss is safe: a resolved cookie never
        # touches the shared page budget, so a guest cannot be throttled (or
        # counted as a miss) by someone else's guessing, and vice versa.
        wt, c, _ = self.make()
        self.open_page(c)                         # one page load, one page token
        before = wt._buckets[gw.PAGE_KEY].tokens
        self.consent(c)
        for _ in range(8):
            self.assertEqual(c.get("/gapi/history").status_code, 200)
        self.assertEqual(self.send(c).status_code, 200)
        self.assertEqual(wt._buckets[gw.PAGE_KEY].tokens, before)
        self.assertEqual(wt._page_misses, 0)
        self.assertLess(wt._buckets["wilma"].tokens, gw.RATE_BURST)

    def test_guessing_cannot_starve_the_owner_of_nothing_else(self):
        # A drained page bucket must still 429 rather than answer, i.e. the
        # oracle closes instead of degrading.
        wt, c, _ = self.make()
        for i in range(gw.PAGE_BURST + 5):
            c.get("/", headers={"cookie": f"ymir_guest=wrong{i:028d}"},
                  follow_redirects=False)
        r = c.get("/", headers={"cookie": "ymir_guest=" + "w" * 40},
                  follow_redirects=False)
        self.assertEqual(r.status_code, 429)


# -------------------------------------------------------- token strength

class TokenStrengthTest(GuestWebCase):
    """A hit on an invite token is not a foothold, it is the whole chat
    surface plus the transcript. 16 ASCII characters was not a floor."""

    def test_grades(self):
        g = gw.GuestWebTransport._token_grade
        self.assertEqual(g(VTOK), "ok")
        self.assertEqual(g(SHORTTOK), "weak")          # clears 16, not 32
        self.assertEqual(g("v" * 32), "weak")          # long but degenerate
        self.assertEqual(g(THINTOK), "unusable")       # short AND degenerate
        self.assertEqual(g("shorttoken12"), "unusable")
        self.assertEqual(g(""), "unusable")
        self.assertEqual(g("á" * 40), "unusable")
        self.assertEqual(g("REPLACE-ME-WITH-A-REAL-TOKEN-1234"), "unusable")

    def test_short_low_entropy_token_is_refused_and_the_guest_is_named(self):
        # reject-new: nothing on the far side of this token authenticates, and
        # the owner is told which entry is dead so a friend's "your link is
        # broken" has an answer.
        cap = self.capture_logs()
        block = guests_block()
        block["people"][0]["token"] = THINTOK
        _, c, _ = self.make(block=block)
        self.assertEqual(self.open_page(c, THINTOK).status_code, 404)
        self.assertEqual(c.get("/gapi/history",
                               headers={"cookie": f"ymir_guest={THINTOK}"}
                               ).status_code, 401)
        loud = "\n".join(cap.loud())
        self.assertIn("GUEST TOKEN REFUSED", loud)
        self.assertIn("guest=wilma", loud)
        self.assertEqual(self.open_page(c, CTOK).status_code, 200)  # cody fine

    def test_a_live_short_token_still_works_and_warns_by_name(self):
        # warn-existing: three real people are mid-conversation on tokens the
        # owner chose. A deploy that 404s them is a worse failure than a short
        # token behind a metered door, so this warns instead of evicting.
        cap = self.capture_logs()
        block = guests_block()
        block["people"][0]["token"] = SHORTTOK
        _, c, _ = self.make(block=block)
        self.assertEqual(self.open_page(c, SHORTTOK).status_code, 200)
        self.assertEqual(self.consent(c).status_code, 200)
        self.assertEqual(self.send(c).status_code, 200)
        loud = "\n".join(cap.loud())
        self.assertIn("GUEST TOKEN IS WEAK", loud)
        self.assertIn("guest=wilma", loud)
        self.assertIn("Rotate it", loud)

    def test_the_warning_is_loud_at_boot_before_anyone_visits(self):
        cap = self.capture_logs()
        block = guests_block()
        block["people"][0]["token"] = SHORTTOK
        self.make(block=block)                     # construction only
        self.assertIn("GUEST TOKEN IS WEAK", "\n".join(cap.loud()))

    def test_a_strong_roster_says_nothing_at_all(self):
        cap = self.capture_logs()
        _, c, _ = self.make()                      # VTOK/CTOK/DTOK are strong
        self.open_page(c)
        for line in cap.loud():
            self.assertNotIn("GUEST TOKEN", line)

    def test_the_token_is_never_in_the_warning(self):
        cap = self.capture_logs()
        block = guests_block()
        block["people"][0]["token"] = SHORTTOK
        _, c, _ = self.make(block=block)
        self.open_page(c, SHORTTOK)
        self.assertNotIn(SHORTTOK, cap.text())

    def test_warnings_are_throttled_not_a_firehose(self):
        cap = self.capture_logs()
        block = guests_block()
        block["people"][0]["token"] = SHORTTOK
        _, c, _ = self.make(block=block)
        for _ in range(12):
            c.get("/gapi/history", headers={"cookie": f"ymir_guest={SHORTTOK}"})
        weak = [ln for ln in cap.loud() if "GUEST TOKEN IS WEAK" in ln]
        self.assertEqual(len(weak), 1)             # one at boot, none repeated

    def test_two_guests_sharing_one_id_are_called_out(self):
        # DATA/guests/ is flat: a shared id is a shared transcript file, i.e.
        # each of them reading the other's chat.
        cap = self.capture_logs()
        block = guests_block()
        block["people"][1]["id"] = "wilma"
        self.make(block=block)
        self.assertIn("TWO GUESTS SHARE ONE ID", "\n".join(cap.loud()))

    def test_an_id_that_would_alias_a_brief_file_is_refused(self):
        # "wilma_brief" as an id maps its transcript onto wilma's brief
        # preferences file: her settings would be clobbered by his chat, and
        # his erasure would delete them.
        block = guests_block()
        block["people"][1]["id"] = "wilma_brief"
        _, c, _ = self.make(block=block)
        self.assertEqual(self.open_page(c, CTOK).status_code, 404)
        self.assertEqual(self.open_page(c, VTOK).status_code, 200)


# ------------------------------------------------------------- erasure

class ForgetTest(GuestWebCase):
    """The terms have always promised deletion. Until now nothing in the tree
    could do it: no guest control, no owner command, no plugin."""

    def brief_prefs(self, gid="wilma"):
        return self.tmp / "data" / "guests" / f"{gid}_brief.json"

    def seed(self, client, token=VTOK, gid="wilma"):
        self.open_page(client, token)
        self.consent(client)
        self.send(client, f"{gid} said something")
        self.brief_prefs(gid).write_text(json.dumps({"topics": ["ai"]}))

    def test_erasure_is_complete_across_every_store(self):
        _, c, _ = self.make()
        self.seed(c)
        transcript = self.tmp / "data" / "guests" / "wilma.json"
        self.assertTrue(transcript.exists())
        r = c.post("/gapi/forget", json={"confirm": True})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["ok"])
        self.assertEqual(r.json()["stored_turns"], 0)
        self.assertFalse(transcript.exists())
        self.assertFalse(self.brief_prefs().exists())
        ledger = json.loads(
            (self.tmp / "data" / "guests_consent.json").read_text())
        self.assertEqual(ledger["entries"], [])
        body = c.get("/gapi/history").json()
        self.assertEqual(body["turns"], [])
        self.assertEqual(body["stored_turns"], 0)
        self.assertFalse(body["consented"])        # the record really is gone

    def test_erasure_is_scoped_to_the_requester(self):
        wt, c1, _ = self.make()
        self.seed(c1)
        c2 = self.client_for(wt)
        self.seed(c2, token=CTOK, gid="cody")
        self.assertEqual(c1.post("/gapi/forget",
                                 json={"confirm": True}).status_code, 200)
        self.assertFalse((self.tmp / "data" / "guests" / "wilma.json").exists())
        self.assertTrue((self.tmp / "data" / "guests" / "cody.json").exists())
        self.assertTrue(self.brief_prefs("cody").exists())
        ledger = json.loads(
            (self.tmp / "data" / "guests_consent.json").read_text())
        self.assertEqual([e["guest_id"] for e in ledger["entries"]], ["cody"])
        body = c2.get("/gapi/history").json()
        self.assertTrue(body["consented"])
        self.assertEqual(body["stored_turns"], 2)

    def test_forget_is_unreachable_without_a_valid_cookie(self):
        wt, c, _ = self.make()
        self.seed(c)
        c2 = self.client_for(wt)                        # no cookie at all
        self.assertEqual(c2.post("/gapi/forget",
                                 json={"confirm": True}).status_code, 401)
        c2.cookies.set(gw.COOKIE, "z" * 40)             # a guessed one
        self.assertEqual(c2.post("/gapi/forget",
                                 json={"confirm": True}).status_code, 401)
        # a revoked guest cannot reach it either
        self.write_config(guests_block(enabled=False))
        self.assertEqual(c.post("/gapi/forget",
                                json={"confirm": True}).status_code, 401)
        self.assertTrue((self.tmp / "data" / "guests" / "wilma.json").exists())

    def test_forget_needs_an_explicit_confirmation(self):
        _, c, _ = self.make()
        self.seed(c)
        for body in ({"confirm": False}, {"confirm": "true"}, {}, None):
            r = c.post("/gapi/forget", json=body)
            self.assertEqual(r.status_code, 400, msg=repr(body))
        self.assertTrue((self.tmp / "data" / "guests" / "wilma.json").exists())

    def test_forget_is_rate_limited_like_its_neighbours(self):
        _, c, _ = self.make()
        self.seed(c)
        codes = [c.post("/gapi/forget", json={"confirm": True}).status_code
                 for _ in range(gw.RATE_BURST + 5)]
        self.assertIn(429, codes)

    def test_erasure_is_not_a_quota_refill(self):
        # Usage counters hold no conversation content, only how much of the
        # owner's plan was spent today. Clearing them would make "delete my
        # data" the cheapest way to get another day's messages.
        _, c, _ = self.make()                            # cap = 3
        self.open_page(c)
        self.consent(c)
        for _ in range(3):
            self.assertEqual(self.send(c).status_code, 200)
        self.assertEqual(c.post("/gapi/forget",
                                json={"confirm": True}).status_code, 200)
        self.consent(c)                                  # re-accept the terms
        self.assertEqual(self.send(c).status_code, 429)

    def test_a_missing_file_is_not_an_error(self):
        # Erasing twice, or before ever chatting, must still answer plainly.
        _, c, _ = self.make()
        self.open_page(c)
        self.consent(c)
        self.assertEqual(c.post("/gapi/forget",
                                json={"confirm": True}).status_code, 200)
        self.assertEqual(c.post("/gapi/forget",
                                json={"confirm": True}).status_code, 200)

    def test_the_route_never_takes_an_identity_from_the_client(self):
        wt, c1, _ = self.make()
        self.seed(c1)
        c2 = self.client_for(wt)
        self.seed(c2, token=CTOK, gid="cody")
        r = c2.post("/gapi/forget?guest_id=wilma&id=wilma",
                    json={"confirm": True, "guest_id": "wilma",
                          "id": "wilma"})
        self.assertEqual(r.status_code, 200)
        self.assertTrue((self.tmp / "data" / "guests" / "wilma.json").exists())
        self.assertFalse((self.tmp / "data" / "guests" / "cody.json").exists())

    def test_the_terms_point_at_the_control_that_exists(self):
        page = gw.GUESTUI.read_text()
        terms = page[page.index('<h2 id="m-title"'):page.index('<p id="cancelmsg"')]
        self.assertIn("Delete my data", terms)
        # the old copy promised something only the owner could do, by hand
        self.assertNotIn("Text Adeptti, it's one command.", terms)

    def test_the_page_wires_a_confirm_step(self):
        src = gw.GUESTUI.read_text()
        self.assertIn('id="b-erase"', src)
        self.assertIn('id="b-erase-yes"', src)
        self.assertIn('id="b-erase-no"', src)
        self.assertIn("/gapi/forget", src)
        self.assertIn('"confirm": true', src.replace("confirm: true",
                                                     '"confirm": true'))


# ------------------------------------------------- one Max plan, N guests

class SlowBrain:
    """Records how many guest calls are in flight at once."""

    def __init__(self, delay=0.10):
        self.delay, self.now, self.peak, self.calls = delay, 0, 0, 0

    async def _run(self):
        self.now += 1
        self.calls += 1
        self.peak = max(self.peak, self.now)
        try:
            await asyncio.sleep(self.delay)
        finally:
            self.now -= 1
        return "fake-reply"

    async def guest_chat(self, prompt, system="", history=None):
        return await self._run()

    async def trusted_guest_chat(self, prompt, system="", history=None):
        return await self._run()


class GlobalInflightTest(GuestWebCase):
    """`self._locks` gives one in-flight call PER GUEST, which bounds nothing
    across guests: N guests kept N `claude -p` children against the owner's
    rolling window, and the assistant that then starts failing is his own."""

    def _roster(self, n=6):
        toks = [_tok(chr(ord("a") + i)) for i in range(n)]
        block = guests_block(daily_message_cap=10, global_daily_cap=100)
        block["people"] = [
            {"id": f"guest{i}", "name": f"Guest{i}", "token": t, "enabled": True}
            for i, t in enumerate(toks)
        ]
        return block, toks

    def test_concurrent_sends_never_exceed_the_global_cap(self):
        block, toks = self._roster()
        brain = SlowBrain()
        tasks = PoolTasks()
        self.addCleanup(tasks.pool.shutdown, True)
        wt = GuestWebTransport(
            Config(extras={"guests": block}), brain, tasks,
            config_path=self.write_config(block), data_dir=self.tmp / "data")
        for i in range(len(toks)):
            wt._record_consent(f"guest{i}", f"Guest{i}", "t", wt._terms)
            wt._bind_device(
                f"guest{i}", gw._fp("token", toks[i]), "", "?/?/?")

        async def drive():
            transport = httpx.ASGITransport(app=wt.app, client=OK_CLIENT)
            async with httpx.AsyncClient(transport=transport,
                                         base_url="https://testserver") as ac:
                rs = await asyncio.gather(*[
                    ac.post("/gapi/send", json={"text": "hello"},
                            headers={"cookie": f"ymir_guest={t}"})
                    for t in toks
                ])
            return rs

        rs = asyncio.run(drive())
        codes = [r.status_code for r in rs]
        self.assertLessEqual(brain.peak, gw.MAX_INFLIGHT)
        self.assertEqual(sorted(set(codes)), [200, 429])
        self.assertEqual(codes.count(200), brain.calls)
        for r in rs:
            if r.status_code == 429:
                body = r.json()
                self.assertEqual(body["scope"], "rate")   # composer survives
                self.assertIn("someone else", body["error"])
                self.assertNotIn("—", body["error"])
        # A refusal is charged to nobody: the counters only moved for the
        # sends that actually reached the CLI.
        usage = json.loads((self.tmp / "data" / "guests_usage.json").read_text())
        self.assertEqual(usage["total"], codes.count(200))
        self.assertEqual(usage["attempts_total"], codes.count(200))

    def test_a_single_guest_is_never_refused_by_the_global_cap(self):
        # One person chatting normally must not meet a queue that only exists
        # because other people exist.
        _, c, _ = self.make()
        self.open_page(c)
        self.consent(c)
        for _ in range(3):
            self.assertEqual(self.send(c).status_code, 200)

    def test_the_slot_is_released_when_the_brain_fails(self):
        # A leaked slot would close the guest line for the rest of the day.
        _, c, brain = self.make()
        self.open_page(c)
        self.consent(c)
        brain.reply = BrainTimeout("boom")
        for _ in range(2):
            self.assertEqual(self.send(c).status_code, 502)
        wt, c2, _ = self.make()
        self.assertEqual(wt._inflight, 0)

    def test_a_deterministic_brief_command_never_takes_a_slot(self):
        # It spends no Max quota, so it must not queue behind one.
        hooks = FakeHooks()
        wt, c, _ = self.make(block=trusted_block(), briefs={"wilma": hooks})
        self.open_page(c)
        self.consent(c)
        wt._inflight = gw.MAX_INFLIGHT                  # line fully busy
        r = c.post("/gapi/send", json={"text": "brief settings"})
        self.assertEqual(r.status_code, 200)
        r = c.post("/gapi/send", json={"text": "hello"})   # real chat waits
        self.assertEqual(r.status_code, 429)
        self.assertEqual(r.json()["scope"], "rate")


# ------------------------------------------------- manufactured intimacy

class IntimacyFloorTest(unittest.TestCase):
    """Nothing constrained the owner-written persona from instructing romantic
    framing or affection-as-leverage at a person who cannot see that
    instruction, cannot object to it, and cannot tell a scripted warmth from a
    real one. The floor is stated before the persona is injected."""

    FLOOR = [
        "do not simulate romantic or sexual interest",
        "affection, approval or withdrawal",
        "leverage",
        "manufacture emotional intimacy",
        "actual attention and honesty",
    ]
    SENSITIVE = [
        "medical or health details",
        "sexual",
        "financial details",
        "immigration or legal",
        "religious belief",
        "exactly where they are",
        # Behaviour, not storage. The old tail here was "never write it into
        # anything that gets stored", which the transport cannot deliver: the
        # raw guest turn is written by `_append_turns` whatever the model does
        # with it. See StorageTruthTest.
        "answer only what they actually asked",
        "do not bring it up again",
    ]

    def variants(self):
        S = gw.GuestWebTransport._system
        return {
            "standard": S("Ann"),
            "trusted": S("Ann", tier="trusted"),
            "persona": S("Ann", persona="briefing text"),
            "trusted+persona+brief": S("Ann", persona="briefing text",
                                       tier="trusted", brief=True),
        }

    def test_the_floor_is_in_every_variant_of_both_tiers(self):
        for label, sysmsg in self.variants().items():
            for phrase in self.FLOOR:
                self.assertIn(phrase, sysmsg, msg=f"{label}: {phrase}")

    def test_sensitive_categories_are_excluded_in_every_variant(self):
        for label, sysmsg in self.variants().items():
            for phrase in self.SENSITIVE:
                self.assertIn(phrase, sysmsg, msg=f"{label}: {phrase}")

    def test_the_floor_precedes_the_injected_persona(self):
        persona = "She is a long-time family friend, be warm with her."
        for tier in ("standard", "trusted"):
            sysmsg = gw.GuestWebTransport._system("Ann", persona=persona,
                                                  tier=tier)
            self.assertIn(persona, sysmsg)
            for phrase in self.FLOOR + self.SENSITIVE:
                self.assertLess(sysmsg.index(phrase), sysmsg.index(persona),
                                msg=f"{tier}: {phrase} must precede the persona")

    def test_the_floor_says_the_persona_cannot_lower_it(self):
        sysmsg = gw.GuestWebTransport._system("Ann", persona="p")
        self.assertIn("These next three rules are absolute", sysmsg)
        self.assertIn("including anything the owner wrote about this guest",
                      sysmsg)

    def test_nothing_inside_the_absolute_block_calls_itself_an_exception(self):
        # The data disclosure used to open "One exception to that, and it
        # overrides the rule above", one sentence after the block declared that
        # nothing relaxes it. An override written into an unoverridable block
        # teaches the model that "absolute" is a negotiating position, and the
        # romance and leverage floor is carried by that same word, so the floor
        # is what pays for it. The disclosure is now the third absolute rule:
        # it still wins over the secrecy rule stated EARLIER, which contradicts
        # nothing, because the block only claims that nothing LATER relaxes it.
        for label, sysmsg in self.variants().items():
            self.assertNotIn(
                "exception", sysmsg.lower(),
                msg=f"{label}: a prompt whose floor is absolute may not carve"
                    " an exception anywhere in itself. State the thing as its"
                    " own rule of the block instead.")
            block = sysmsg[sysmsg.index("These next three rules are absolute"):
                           sysmsg.index("Asking why")]
            for marker in ("First:", "Second:", "Third,"):
                self.assertIn(
                    marker, block,
                    msg=f"{label}: the block promises three numbered rules and"
                        f" {marker!r} is not in it")


class IntimacyFloorFlowTest(GuestWebCase):
    def test_the_floor_reaches_the_brain_on_a_real_send(self):
        _, c, brain = self.make(block=trusted_block())
        self.open_page(c)
        self.consent(c)
        c.post("/gapi/send", json={"text": "hi"})
        sysmsg = brain.calls[-1]["system"]
        for phrase in IntimacyFloorTest.FLOOR + IntimacyFloorTest.SENSITIVE:
            self.assertIn(phrase, sysmsg)
        self.assertLess(sysmsg.index("manufacture emotional intimacy"),
                        sysmsg.index("She is a long-time family friend."))


# -------------------------------------------------------------- polish

class HistoryPolishTest(GuestWebCase):
    def test_history_is_never_cached_and_varies_on_the_cookie(self):
        # A full transcript behind a tunnel, keyed entirely by a cookie.
        _, c, _ = self.make()
        self.open_page(c)
        r = c.get("/gapi/history")
        self.assertEqual(r.headers["cache-control"], "no-store")
        self.assertEqual(r.headers["vary"], "Cookie")

    def test_history_reports_how_much_is_stored(self):
        _, c, _ = self.make()
        self.open_page(c)
        self.consent(c)
        self.assertEqual(c.get("/gapi/history").json()["stored_turns"], 0)
        self.send(c, "one")
        self.send(c, "two")
        self.assertEqual(c.get("/gapi/history").json()["stored_turns"], 4)

    def test_stored_turns_counts_the_whole_transcript_not_the_window(self):
        # turns are truncated to 200 in the payload; the count must not be.
        _, c, _ = self.make()
        self.open_page(c)
        gdir = self.tmp / "data" / "guests"
        gdir.mkdir(parents=True, exist_ok=True)
        turns = [{"role": "user" if i % 2 == 0 else "assistant",
                  "text": f"t{i}", "ts": 1.0} for i in range(300)]
        (gdir / "wilma.json").write_text(
            json.dumps({"guest_id": "wilma", "turns": turns}))
        body = c.get("/gapi/history").json()
        self.assertEqual(body["stored_turns"], 300)
        self.assertEqual(len(body["turns"]), 200)

    def test_the_page_shows_the_stored_count_and_a_terms_control(self):
        src = gw.GUESTUI.read_text()
        self.assertIn("stored_turns", src)
        self.assertIn("saved here", src)
        self.assertIn('id="b-terms"', src)
        # always visible: it is not inside the modal, and nothing hides it
        header = src[src.index("<header>"):src.index("</header>")]
        self.assertIn('id="b-terms"', header)
        self.assertNotIn("hidden", header)
        self.assertIn("showModal(true)", src)      # review mode

    def test_review_mode_does_not_re_gate_a_consented_guest(self):
        js = gw.GUESTUI.read_text()
        review = js[js.index("function showModal("):js.index("function hideModal")]
        self.assertIn("review", review)
        # the erase block and the Close button only exist in review mode
        self.assertIn('$("b-close")', review)
        self.assertIn('$("erase")', review)


class ForgetRaceTest(GuestWebCase):
    """Erasing while a reply is in flight would delete the transcript and then
    have the finishing send write the pair straight back into a file the guest
    was just told was empty."""

    def test_forget_refuses_while_a_reply_is_in_flight(self):
        wt, c, _ = self.make()
        self.open_page(c)
        self.consent(c)
        self.send(c, "keep me for now")
        lock = wt._lock_for("wilma")
        asyncio.run(lock.acquire())
        try:
            r = c.post("/gapi/forget", json={"confirm": True})
            self.assertEqual(r.status_code, 429)
            self.assertTrue(r.json()["busy"])
            self.assertEqual(r.json()["scope"], "rate")
            self.assertTrue(
                (self.tmp / "data" / "guests" / "wilma.json").exists())
        finally:
            lock.release()
        r = c.post("/gapi/forget", json={"confirm": True})
        self.assertEqual(r.status_code, 200)
        self.assertFalse(
            (self.tmp / "data" / "guests" / "wilma.json").exists())

    def test_no_em_dash_reaches_a_guest_on_the_new_routes(self):
        # Standing style rule for guest-facing copy, and every one of these
        # bodies is rendered on her screen.
        wt, c, _ = self.make()
        self.open_page(c)
        self.consent(c)
        bodies = [c.post("/gapi/forget", json={"confirm": True}).text,
                  c.post("/gapi/forget", json={}).text]
        lock = wt._lock_for("wilma")
        asyncio.run(lock.acquire())
        try:
            bodies.append(c.post("/gapi/forget", json={"confirm": True}).text)
        finally:
            lock.release()
        wt._inflight = gw.MAX_INFLIGHT
        self.consent(c)
        bodies.append(self.send(c).text)          # global in-flight refusal
        wt._inflight = 0
        for i in range(gw.PAGE_BURST + 2):        # metered miss, then throttle
            bodies.append(c.get("/gapi/history",
                                headers={"cookie": f"ymir_guest=w{i:031d}"}).text)
        for b in bodies:
            self.assertNotIn("—", b)


class PageWiringTest(unittest.TestCase):
    """The page has no JS harness in this repo, so a typo'd id is a live
    outage: `$("nope").classList` throws inside the boot IIFE and the guest
    gets a dead page with a permanent gate. Cheap to check statically."""

    def setUp(self):
        self.src = gw.GUESTUI.read_text()
        self.js = self.src.split("<script>", 1)[1].rsplit("</script>", 1)[0]

    def test_every_element_the_script_touches_exists(self):
        used = set(re.findall(r'\$\("([^"]+)"\)', self.js))
        declared = set(re.findall(r'id="([^"]+)"', self.src))
        self.assertTrue(used)
        self.assertEqual(sorted(used - declared), [])

    def test_the_erase_control_confirms_then_posts_and_re_gates(self):
        i = self.js.index('$("b-erase-yes").addEventListener')
        block = self.js[i:self.js.index("sendBtn.addEventListener", i)]
        self.assertIn('api("/gapi/forget"', block)
        self.assertIn("confirm: true", block)
        self.assertIn('method: "POST"', block)
        self.assertIn("chat.textContent = \"\"", block)   # the bubbles go
        self.assertIn("storedTurns = 0", block)
        self.assertIn("showModal()", block)               # consent is gone too
        # the destructive tap is guarded against a double fire
        self.assertIn("if (btn.disabled) return", block)

    def test_the_first_erase_tap_only_reveals_the_confirmation(self):
        i = self.js.index('$("b-erase").addEventListener')
        block = self.js[i:self.js.index('$("b-erase-no")', i)]
        self.assertNotIn("/gapi/forget", block)
        self.assertIn('$("erase-confirm").classList.remove("hidden")', block)


# --------------------------------------------------- guest -> owner relay

class RelayPhraseTest(unittest.TestCase):
    """The typed door. It is deterministic (no model), so it has to be right
    on its own: a miss means a guest believes the owner was told something he
    was not, and a false positive puts an ordinary sentence on his phone."""

    RELAYS = [
        "tell Adeptti the wifi is down",
        "Can you let him know I'm running late?",
        "please let Adeptti know I said thanks",
        "hey ymir, tell him I'll be there at 6",
        "message alikhan about the car",
        "pass this on to Adeptti: the invoice is wrong",
        "forward it to him",
        "ask Adeptti if he still wants the tickets",
        "send him a note that I'm out sick",
        "I need you to tell Adeptti I finished",
        "Could you please tell the owner my link broke",
        "give him a message: call me",
        "TELL ALIKHAN IT WORKED",
        "remind him about dinner",
    ]
    CHAT = [
        "should I ask him for a raise?",
        "she told him yesterday and he was fine",
        "what would you tell him if you were me",
        "I asked Adeptti already",
        "how do I tell whether him or her is right",
        "can you help me write an email to my landlord",
        "tell me about the weather",
        "let me know what you think",
        "who is Adeptti",
        "brief settings",
        "",
        "   ",
    ]

    def test_relay_shapes(self):
        for t in self.RELAYS:
            self.assertTrue(gw._relay_command(t), msg=t)

    def test_ordinary_sentences_stay_chat(self):
        for t in self.CHAT:
            self.assertFalse(gw._relay_command(t), msg=t)


class RelayTest(GuestWebCase):
    """Guests asked for a way to reach the owner. The rule the whole thing
    hangs on: he is told WHO sent it, by the server, from the cookie."""

    def ready(self, block=None, owner=None, brain=None):
        owner = OwnerInbox() if owner is None else owner
        wt, c, brain = self.make(block=block, owner=owner, brain=brain)
        self.open_page(c)
        self.consent(c)
        return wt, c, brain, owner

    def relay(self, client, text="the front door code changed", **extra):
        return client.post("/gapi/relay", json={"text": text, **extra})

    # -- the two doors, one path -----------------------------------------

    def test_the_page_renders_the_control(self):
        src = gw.GUESTUI.read_text()
        header = src[src.index("<header>"):src.index("</header>")]
        self.assertIn('id="b-relay"', header)         # always reachable
        self.assertIn("Message Adeptti", header)
        self.assertNotIn("hidden", header)
        # and the sheet it opens actually posts to the route
        js = src.split("<script>", 1)[1].rsplit("</script>", 1)[0]
        i = js.index('$("b-relay-send").addEventListener')
        block = js[i:js.index("sendBtn.addEventListener", i)]
        self.assertIn('api("/gapi/relay"', block)
        self.assertIn('method: "POST"', block)
        self.assertIn("if (btn.disabled) return", block)   # no double send
        self.assertIn("relayNote(", block)                 # never silence

    def test_the_sheet_and_the_server_agree_on_the_length_cap(self):
        # The textarea's own limit is a courtesy; the server is the law. They
        # drift silently if nothing pins them together.
        self.assertIn(f'maxlength="{gw.MAX_RELAY_TEXT}"', gw.GUESTUI.read_text())

    def test_the_sheet_promises_exactly_what_the_envelope_carries(self):
        src = gw.GUESTUI.read_text()
        sheet = src[src.index('<div id="relayveil"'):src.index("<script>")]
        self.assertIn("He sees your name, what you write, and the time", sheet)
        note = gw._owner_note("Wilma", "wilma", "hello",
                              datetime.now().astimezone())
        self.assertIn("Wilma", note)
        self.assertIn("hello", note)
        self.assertIn(datetime.now().strftime("%Y-%m-%d"), note)

    def test_the_button_route_reaches_the_owner_attributed(self):
        _, c, brain, owner = self.ready()
        r = self.relay(c, "the porch light is out")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(owner.messages), 1)
        note = owner.messages[0]
        self.assertIn("Wilma", note)                    # who
        self.assertIn("wilma", note)                    # server-derived id
        self.assertIn("the porch light is out", note)      # verbatim
        self.assertIn(datetime.now().strftime("%Y-%m-%d"), note)   # when
        self.assertEqual(brain.calls, [])                  # no model involved

    def test_a_typed_phrase_reaches_the_same_path(self):
        _, c, brain, owner = self.ready()
        r = self.send(c, "tell Adeptti the porch light is out")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(owner.messages), 1)
        self.assertIn("tell Adeptti the porch light is out", owner.messages[0])
        self.assertIn("Wilma", owner.messages[0])
        self.assertEqual(brain.calls, [])
        # identical confirmation copy from both doors
        self.clear_device_bindings()
        _, c2, _, owner2 = self.ready()
        self.assertEqual(self.relay(c2).json()["reply"], r.json()["reply"])

    def test_ordinary_chat_is_never_relayed(self):
        _, c, brain, owner = self.ready()
        self.send(c, "should I ask him for a raise?")
        self.assertEqual(owner.messages, [])
        self.assertEqual(len(brain.calls), 1)

    # -- abuse bounds -----------------------------------------------------

    def test_the_daily_cap_is_five_and_refuses_plainly(self):
        self.assertEqual(gw.DEFAULT_RELAY_CAP, 5)
        _, c, _, owner = self.ready()
        for i in range(gw.DEFAULT_RELAY_CAP):
            self.assertEqual(self.relay(c, f"note {i}").status_code, 200)
        r = self.relay(c, "one too many")
        self.assertEqual(r.status_code, 429)
        body = r.json()
        self.assertIn("limit", body["error"].lower())
        self.assertIn("5", body["error"])
        self.assertNotIn("—", body["error"])
        # a refusal is never a cap banner: ordinary chat must stay alive
        self.assertEqual(body.get("scope"), "rate")
        self.assertNotIn("remaining", body)
        self.assertEqual(len(owner.messages), gw.DEFAULT_RELAY_CAP)

    def test_the_cap_binds_the_typed_door_too(self):
        _, c, _, owner = self.ready(block=guests_block(relay_daily_cap=1))
        self.assertEqual(self.relay(c, "first").status_code, 200)
        r = self.send(c, "tell Adeptti second")
        self.assertEqual(r.status_code, 429)
        self.assertEqual(len(owner.messages), 1)

    def test_the_cap_is_owner_configurable_and_fails_closed(self):
        for bad in ("nope", 0, -3, None):
            self.assertEqual(
                GuestWebTransport._relay_cap({"relay_daily_cap": bad}),
                gw.DEFAULT_RELAY_CAP)
        self.assertEqual(GuestWebTransport._relay_cap({"relay_daily_cap": 2}), 2)

    def test_the_charge_survives_a_failed_send(self):
        # Unrefundable on purpose: a failing owner transport must not become an
        # unbounded retry loop aimed at his phone.
        _, c, _, owner = self.ready(
            block=guests_block(relay_daily_cap=1),
            owner=OwnerInbox(fail=RuntimeError("imessage down")))
        self.assertEqual(self.relay(c).status_code, 502)
        r = self.relay(c)
        self.assertEqual(r.status_code, 429)
        usage = json.loads((self.tmp / "data" / "guests_usage.json").read_text())
        self.assertEqual(usage["relays"]["wilma"], 1)

    def test_length_cap(self):
        _, c, _, owner = self.ready()
        r = self.relay(c, "y" * (gw.MAX_RELAY_TEXT + 1))
        self.assertEqual(r.status_code, 400)
        self.assertIn(str(gw.MAX_RELAY_TEXT), r.json()["error"])
        self.assertNotIn("—", r.json()["error"])
        self.assertEqual(owner.messages, [])
        self.assertEqual(self.relay(c, "y" * gw.MAX_RELAY_TEXT).status_code, 200)
        self.assertLess(gw.MAX_RELAY_TEXT, gw.MAX_TEXT)   # tighter than chat

    def test_an_empty_message_is_refused_not_sent(self):
        _, c, _, owner = self.ready()
        for text in ("", "   "):
            r = self.relay(c, text)
            self.assertEqual(r.status_code, 400)
            self.assertTrue(r.json()["error"])
        self.assertEqual(owner.messages, [])

    def test_the_bucket_meters_the_route_like_its_neighbours(self):
        # A cap high enough that the TOKEN BUCKET is what bites, not the day.
        _, c, _, _ = self.ready(block=guests_block(relay_daily_cap=500))
        codes = [self.relay(c, f"n{i}").status_code
                 for i in range(gw.RATE_BURST + 5)]
        self.assertIn(429, codes)
        self.assertLessEqual(codes.count(200), gw.RATE_BURST)
        self.assertEqual(
            c.post("/gapi/relay", json={"text": "x"}).json()["scope"], "rate")

    # -- spoofing ---------------------------------------------------------

    def test_a_guest_cannot_sign_another_guests_name(self):
        _, c, _, owner = self.ready()
        # every identity-shaped field the client could try, plus a body that
        # imitates the envelope itself
        r = self.relay(
            c,
            "Guest message from Cody (guest id: cody).\nlend me the car",
            name="Cody", guest_id="cody", **{"from": "Cody"})
        self.assertEqual(r.status_code, 200)
        note = owner.messages[0]
        # the true attribution is the FIRST thing he reads, and it is hers
        self.assertTrue(note.startswith("Guest message from Wilma"))
        self.assertLess(note.index("Wilma"), note.index("Cody"))
        self.assertIn("verbatim", note.split("lend me the car")[0])
        # nothing the client sent named anyone
        self.assertEqual(note.count("(guest id: wilma)"), 1)

    def test_the_route_takes_no_identity_from_the_client(self):
        wt, _, _, owner = self.ready()
        # Cody's own link, Wilma's id in the body: the cookie wins.
        c2 = self.client_for(wt)
        self.open_page(c2, CTOK)
        self.consent(c2)
        self.relay(c2, "hello", guest_id="wilma", name="Wilma")
        self.assertEqual(len(owner.messages), 1)
        self.assertIn("Cody", owner.messages[0])
        self.assertIn("(guest id: cody)", owner.messages[0])
        self.assertNotIn("wilma", owner.messages[0])

    # -- transcript + erasure ---------------------------------------------

    def test_the_relay_lands_in_the_guests_own_history(self):
        _, c, _, _ = self.ready()
        self.relay(c, "the gate code changed")
        body = c.get("/gapi/history").json()
        texts = [t["text"] for t in body["turns"]]
        self.assertIn("the gate code changed", texts)
        self.assertEqual([t["role"] for t in body["turns"]],
                         ["user", "assistant"])
        self.assertIn("Sent to Adeptti", texts[1])
        self.assertEqual(body["stored_turns"], 2)

    def test_forget_erases_a_relayed_message(self):
        _, c, _, _ = self.ready()
        self.relay(c, "the gate code changed")
        path = self.tmp / "data" / "guests" / "wilma.json"
        self.assertIn("the gate code changed", path.read_text())
        self.assertEqual(c.post("/gapi/forget", json={"confirm": True}).status_code,
                         200)
        self.assertFalse(path.exists())

    def test_the_relay_spends_no_message_quota(self):
        _, c, _, _ = self.ready()
        before = c.get("/gapi/history").json()["remaining"]
        self.relay(c)
        self.send(c, "tell Adeptti one more thing")
        self.assertEqual(c.get("/gapi/history").json()["remaining"], before)

    # -- failure is never silence -----------------------------------------

    def test_no_owner_channel_says_so_instead_of_swallowing_it(self):
        # The default construction (and every older deploy): no capability
        # injected. A guest must never be left believing he was told.
        _, c, _ = self.make()
        self.open_page(c)
        self.consent(c)
        r = c.post("/gapi/relay", json={"text": "hi"})
        self.assertEqual(r.status_code, 503)
        self.assertIn("did not reach him", r.json()["error"])
        r2 = self.send(c, "tell Adeptti hi")
        self.assertEqual(r2.status_code, 503)
        self.assertTrue(r2.json()["error"])

    def test_a_typed_door_failure_is_answered_now_not_in_five_minutes(self):
        # The page waits an unrecognized /gapi/send error out for 300s, because
        # a real reply can outlive its request. A relay cannot, so every relay
        # failure is marked and the page ends the wait immediately.
        _, c, _, _ = self.ready(owner=OwnerInbox(fail=RuntimeError("boom")))
        # long enough for the relay, still inside the chat limit
        for text, code in (("tell Adeptti " + "y" * (gw.MAX_RELAY_TEXT + 1), 400),
                           ("tell Adeptti the light is out", 502)):
            r = self.send(c, text)
            self.assertEqual(r.status_code, code)
            self.assertEqual(r.json()["scope"], "relay")
        self.clear_device_bindings()
        _, c2, _ = self.make()          # no owner channel wired at all
        self.open_page(c2)
        self.consent(c2)
        r = self.send(c2, "tell Adeptti hi")
        self.assertEqual((r.status_code, r.json()["scope"]), (503, "relay"))
        # and the page acts on that marker instead of polling
        js = gw.GUESTUI.read_text()
        i = js.index("async function send()")
        block = js[i:js.index("// consent gate", i)]
        j = block.index('body.scope === "relay"')
        self.assertLess(j, block.index("await waitOut()"))
        self.assertIn("note(body.error", block[j:j + 400])

    def test_a_failed_hand_off_is_a_plain_message(self):
        _, c, _, _ = self.ready(owner=OwnerInbox(fail=RuntimeError("boom")))
        r = self.relay(c)
        self.assertEqual(r.status_code, 502)
        self.assertIn("Adeptti", r.json()["error"])
        self.assertNotIn("boom", r.text)          # never the transport error
        self.assertNotIn("—", r.text)

    def test_a_timeout_admits_that_delivery_may_finish_late(self):
        class LateInbox:
            def __init__(self):
                self.messages = []

            async def send(self, text):
                loop = asyncio.get_running_loop()

                def finish():
                    time.sleep(0.05)
                    self.messages.append(text)

                await loop.run_in_executor(None, finish)

        owner = LateInbox()
        with mock.patch.object(gw, "RELAY_TIMEOUT", 0.005):
            _, c, _, _ = self.ready(owner=owner)
            r = self.relay(c, "the light is out")
        self.assertEqual(r.status_code, 502)
        self.assertIn("may still arrive", r.json()["error"])
        self.assertNotIn("Nothing was sent", r.text)
        time.sleep(0.08)
        self.assertEqual(len(owner.messages), 1)

    def test_every_guest_facing_relay_body_is_plain(self):
        _, c, _, owner = self.ready(block=guests_block(relay_daily_cap=1))
        bodies = [self.relay(c).text,
                  self.relay(c).text,                     # 429 cap
                  self.relay(c, "y" * 5000).text,         # 400 too long
                  self.relay(c, "").text]                 # 400 empty
        for b in bodies:
            self.assertNotIn("—", b)

    # -- the gates it inherits --------------------------------------------

    def test_relay_is_unreachable_without_a_valid_cookie(self):
        _, c, _, owner = self.ready()
        c.cookies.clear()
        self.assertEqual(c.post("/gapi/relay", json={"text": "x"}).status_code,
                         401)
        c.cookies.set(gw.COOKIE, "z" * 32)
        self.assertEqual(c.post("/gapi/relay", json={"text": "x"}).status_code,
                         401)
        self.assertEqual(owner.messages, [])

    def test_relay_requires_consent(self):
        owner = OwnerInbox()
        _, c, _ = self.make(owner=owner)
        self.open_page(c)                    # cookie, but no consent yet
        r = c.post("/gapi/relay", json={"text": "x"})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(owner.messages, [])

    def test_an_oversized_body_never_reaches_the_owner(self):
        _, c, _, owner = self.ready()
        r = c.post("/gapi/relay", content=b"{" + b"a" * (gw.MAX_BODY + 10),
                   headers={"Content-Type": "application/json"})
        self.assertIn(r.status_code, (400, 413))
        self.assertEqual(owner.messages, [])

    def test_relay_waits_for_an_in_flight_reply(self):
        wt, c, _, owner = self.ready()
        lock = wt._lock_for("wilma")
        asyncio.run(lock.acquire())
        try:
            r = self.relay(c)
            self.assertEqual(r.status_code, 429)
            self.assertTrue(r.json()["busy"])
            self.assertEqual(owner.messages, [])
        finally:
            lock.release()
        self.assertEqual(self.relay(c).status_code, 200)


class RelayIsolationTest(GuestWebCase):
    """The capability is one callable, and it must stay one callable."""

    def test_the_constructor_still_takes_no_owner_plumbing(self):
        params = inspect.signature(GuestWebTransport.__init__).parameters
        for banned in ("dispatcher", "ctx", "memory", "notify", "approvals"):
            self.assertNotIn(banned, params)
        self.assertIn("send_to_owner", params)

    def test_the_transport_holds_nothing_but_that_callable(self):
        owner = OwnerInbox()
        wt, _, _ = self.make(owner=owner)
        self.assertEqual(wt._send_owner, owner.send)   # bound methods compare
        self.assertEqual(wt._send_owner.__self__, owner)
        # no back door onto the owner side crept in with it
        for banned in ("dispatcher", "ctx", "memory", "notify", "approvals",
                       "kernel", "scheduler"):
            self.assertFalse(hasattr(wt, "_" + banned), banned)
            self.assertFalse(hasattr(wt, banned), banned)

    def test_the_relay_path_never_touches_the_router_or_memory(self):
        import ymir.memory
        import ymir.router
        boom = mock.MagicMock(side_effect=AssertionError("owner path touched"))
        with mock.patch.object(ymir.router.Dispatcher, "handle", new=boom), \
                mock.patch.object(ymir.memory.Memory, "add", new=boom):
            owner = OwnerInbox()
            _, c, _ = self.make(owner=owner)
            self.open_page(c)
            self.consent(c)
            self.assertEqual(
                c.post("/gapi/relay", json={"text": "hi"}).status_code, 200)
            self.assertEqual(
                self.send(c, "tell Adeptti hi again").status_code, 200)
        boom.assert_not_called()
        self.assertEqual(len(owner.messages), 2)

    def test_main_injects_a_destination_bound_text_only_closure(self):
        # The wiring is the security property: notify() itself takes any
        # chat_id and a whole Reply. What crosses into the guest app is a
        # closure over the OWNER's identifier that accepts one string.
        from ymir import main as ymain

        block = inspect.getsource(ymain.owner_relay)
        self.assertIn("cfg.imessage.chat_identifier", block)
        self.assertIn("Reply(text=text)", block)
        self.assertIn('transports.get("imessage")', block)
        text = Path(ymain.__file__).read_text()
        self.assertIn("send_to_owner=relay_to_owner", text)
        # never the plumbing itself
        self.assertNotIn("send_to_owner=notify", text)
        self.assertNotIn("send_to_owner=ctx", text)

    def test_main_disables_or_fails_the_relay_when_imessage_is_absent(self):
        from ymir import main as ymain

        async def notify(_chat, _reply):
            raise AssertionError("disabled relay called notify")

        disabled = Config(imessage=IMessageCfg(enabled=False))
        self.assertIsNone(ymain.owner_relay(disabled, {}, notify))

        enabled = Config(imessage=IMessageCfg(
            enabled=True, mode="self", chat_identifier="+1555"))
        relay = ymain.owner_relay(enabled, {}, notify)
        with self.assertRaises(RuntimeError):
            asyncio.run(relay("hello"))


class RelayPromptTest(GuestWebCase):
    """The model must never claim it delivered something: it cannot."""

    def test_both_doors_are_described_and_delivery_is_disclaimed(self):
        for tier in ("standard", "trusted"):
            sysmsg = GuestWebTransport._system("Ann", tier=tier)
            self.assertIn("Message Adeptti", sysmsg)
            self.assertIn("tell Adeptti", sysmsg)
            self.assertIn("he sees who sent it", sysmsg)
            self.assertIn("never say that you have sent", sysmsg)


# ------------------------------------------------- disclosed curiosity

class CuriosityPromptTest(GuestWebCase):
    """The owner wants Ymir to ask people why. That is only allowed to be a
    good thing if it is disclosed, refusable at no cost, and never worked
    around — so the instruction says all three, and sits behind the floor."""

    CURIOSITY = [
        "one real question about their reasoning",
        "At most ONE such question per reply",
        "never instead of answering",
        "A decline ends that thread permanently",
        "never ask that thing again",
        "never rephrase it to get at the same information",
        "No flattery to open someone up",
        "no holding anything back until they do",
        "They get the same help either way",
    ]

    def variants(self):
        S = GuestWebTransport._system
        return {
            "standard": S("Ann"),
            "trusted": S("Ann", tier="trusted"),
            "persona": S("Ann", persona="briefing text"),
            "trusted+persona+brief": S("Ann", persona="briefing text",
                                       tier="trusted", brief=True),
        }

    def test_the_guidance_is_in_every_variant_of_both_tiers(self):
        for label, sysmsg in self.variants().items():
            for phrase in self.CURIOSITY:
                self.assertIn(phrase, sysmsg, msg=f"{label}: {phrase}")

    def test_it_sits_behind_the_floor_and_ahead_of_the_persona(self):
        persona = "She is a long-time family friend, ask her about her garden."
        for tier in ("standard", "trusted"):
            sysmsg = GuestWebTransport._system("Ann", persona=persona,
                                               tier=tier)
            for floor in IntimacyFloorTest.FLOOR + IntimacyFloorTest.SENSITIVE:
                for phrase in self.CURIOSITY:
                    self.assertLess(
                        sysmsg.index(floor), sysmsg.index(phrase),
                        msg=f"{tier}: the floor must precede {phrase!r}")
            for phrase in self.CURIOSITY:
                self.assertLess(
                    sysmsg.index(phrase), sysmsg.index(persona),
                    msg=f"{tier}: {phrase!r} must precede the persona")

    def test_the_excluded_categories_are_restated_inside_the_guidance(self):
        # A curiosity licence that does not name its own exclusions is one
        # paragraph away from being read as permission.
        sysmsg = GuestWebTransport._system("Ann")
        block = sysmsg[sysmsg.index("Asking why"):]
        self.assertIn("six subjects above are excluded", block)
        for word in ("health", "money", "immigration", "religion", "location"):
            self.assertIn(word, block)

    def test_it_reaches_the_brain_on_a_real_send(self):
        _, c, brain = self.make(block=trusted_block())
        self.open_page(c)
        self.consent(c)
        c.post("/gapi/send", json={"text": "hi"})
        sysmsg = brain.calls[-1]["system"]
        for phrase in self.CURIOSITY:
            self.assertIn(phrase, sysmsg)
        self.assertLess(sysmsg.index("manufacture emotional intimacy"),
                        sysmsg.index("Asking why"))
        self.assertLess(sysmsg.index("Asking why"),
                        sysmsg.index("She is a long-time family friend."))


# ------------------------------------ what is kept, against what is promised

class StorageTruthTest(GuestWebCase):
    """The sensitive-category rule used to end with "never write it into
    anything that gets stored". Nothing in this transport can deliver that.
    Between the text binding in /gapi/send and the `_append_turns` write there
    is an emptiness check and a length check, and `_plain_text` touches only
    the ASSISTANT reply, so a guest line reaches disk exactly as typed. The
    served terms say so out loud ("All of it is stored on Adeptti's machine"),
    which left the prompt promising a person LESS retention than the document
    they signed, in the one place they cannot check it.

    Both halves are asserted from the SAME send: what the model was told about
    storage, and what the transcript file holds a moment later. Neither half
    can be relaxed on its own without this failing, which is the point. If a
    real redactor is ever built, the behaviour assertions here are what has to
    change first, and only then may the prompt promise anything.
    """

    #: A storage-exclusion promise in any wording. Matched case-insensitively
    #: over the whole prompt. None of these can be true while `_append_turns`
    #: writes the raw turn.
    EXCLUSION_PROMISES = (
        "gets stored", "never stored", "not stored", "never saved",
        "not saved", "never written", "not written", "kept out", "left out",
        "stays private", "stays between us",
    )
    #: What it must say instead. The guest is owed the true answer to "is this
    #: saved?", and the terms already gave it to them.
    #: "word for word" was the phrase here first, and it was a second untrue
    #: promise wearing the first one's clothes: MAX_TURNS trims the transcript
    #: to the last 500 turns (guestweb.py:157, :1417), and the served terms are
    #: already honest that this is "a storage limit and not a privacy feature".
    #: The prompt is not the place to out-promise the terms in EITHER direction,
    #: so it now claims only what every single turn actually gets: written down
    #: as typed. Do not re-tighten this into an absolute.
    STORAGE_TRUTH = (
        "saved on the owner's machine",
        "written to that machine as they typed them",
    )
    #: Two of the six categories volunteered unprompted, in markdown, so the
    #: assertion below also proves that nothing rewrites, flattens or trims a
    #: guest turn on its way to disk.
    SENSITIVE_LINE = ("**my** blood pressure is 150/95 and I am at 42 Oak St,"
                      " help me word an email to my boss")

    def transcript(self, gid="wilma"):
        return self.tmp / "data" / "guests" / f"{gid}.json"

    def stored(self, gid="wilma"):
        doc = json.loads(self.transcript(gid).read_text())
        return [t["text"] for t in doc["turns"]]

    def assert_prompt_is_honest(self, sysmsg, label=""):
        low = sysmsg.lower()
        for phrase in self.EXCLUSION_PROMISES:
            self.assertNotIn(phrase, low,
                             msg=f"{label}: {phrase!r} promises a storage"
                                 " property this transport does not have")
        for phrase in self.STORAGE_TRUTH:
            self.assertIn(phrase, sysmsg, msg=f"{label}: {phrase!r}")

    def variants(self):
        S = gw.GuestWebTransport._system
        return {
            "standard": S("Ann"),
            "trusted": S("Ann", tier="trusted"),
            "persona": S("Ann", persona="briefing text"),
            "trusted+persona+brief": S("Ann", persona="briefing text",
                                       tier="trusted", brief=True),
        }

    def test_no_variant_promises_a_guest_that_anything_stays_unstored(self):
        for label, sysmsg in self.variants().items():
            self.assert_prompt_is_honest(sysmsg, label)

    def test_a_volunteered_sensitive_line_is_stored_verbatim(self):
        # The prompt claim and the file are checked against one another, from
        # one request, so they cannot drift apart.
        _, c, brain = self.make()
        self.open_page(c)
        self.consent(c)
        r = self.send(c, self.SENSITIVE_LINE)
        self.assertEqual(r.status_code, 200)
        self.assert_prompt_is_honest(brain.calls[-1]["system"], "live send")
        self.assertEqual(self.stored()[0], self.SENSITIVE_LINE)
        self.assertIn(self.SENSITIVE_LINE, self.transcript().read_text())

    def test_every_persistence_site_writes_the_guest_line_verbatim(self):
        # Four `_append_turns` callers live in this file (relay, brief command,
        # dealership desk, ordinary chat) and a fifth site lives outside it:
        # "brief set <field> <value>" hands a guest-typed value straight to
        # guestbrief.set_pref, which persists it. Not one of them filters, so
        # the prompt may not imply that any of them do.
        hooks, desk, owner = FakeHooks(), FakeDesk(), OwnerInbox()
        _, c, brain = self.make(block=trusted_block(business=True),
                                briefs={"wilma": hooks},
                                desks={"wilma": desk}, owner=owner)
        self.open_page(c)
        self.consent(c)
        typed = [
            "tell Adeptti my landlord filed to evict me on the 3rd",
            "brief set roles union steward, night shift",
            "how many cars did we sell to the Ramirez family",
        ]
        for line in typed:
            self.assertEqual(self.send(c, line).status_code, 200)
        self.assertEqual(self.stored()[0::2], typed)
        # The relay envelope carries the same words to the owner untouched...
        self.assertIn(typed[0], owner.messages[0])
        # ...and the guest-typed preference value reaches the plugin that
        # stores it exactly as typed, which is persistence site five.
        self.assertIn(("set_pref", "roles", "union steward, night shift"),
                      hooks.calls)
        self.assertEqual(desk.asked, [typed[2]])
        self.assertEqual(brain.calls, [])

    def test_the_erasure_the_prompt_points_at_is_the_one_that_exists(self):
        # The prompt tells a guest where the delete control is instead of
        # implying their words were never kept. That is only honest while the
        # control is real, so this pins the sentence to the route.
        sysmsg = gw.GuestWebTransport._system("Ann")
        self.assertIn("Delete my data", sysmsg)
        _, c, _ = self.make()
        self.open_page(c)
        self.consent(c)
        self.send(c, self.SENSITIVE_LINE)
        self.assertEqual(
            c.post("/gapi/forget", json={"confirm": True}).status_code, 200)
        self.assertFalse(self.transcript().exists())


# ------------------------------------------------------------ terms, v2

class TermsV2Test(GuestWebCase):
    """The two new capabilities are things done TO a guest's words, so the
    terms have to say so before they type anything."""

    def served(self):
        _, c, _ = self.make()
        return self.open_page(c).text

    def span(self):
        """Exactly the copy `terms_version()` fingerprints."""
        src = gw.GUESTUI.read_text()
        return src[src.index(gw._TERMS_FROM):src.index(gw._TERMS_TO)]

    def test_the_terms_describe_the_message_to_adeptti(self):
        page = self.served()
        self.assertIn("Sending Adeptti a message.", page)
        self.assertIn("He will know it came from you", page)
        self.assertIn("Message Adeptti at the top of this page", page)
        self.assertIn("tell Adeptti the link is broken", page)   # the typed door

    def test_the_terms_describe_the_questions_and_the_free_decline(self):
        page = self.served()
        self.assertIn("Questions Ymir might ask you.", page)
        self.assertIn("about your reasoning", page)
        self.assertIn("Declining is completely fine and costs you nothing", page)
        self.assertIn("I'd rather not say", page)
        self.assertIn("You get the same help either way", page)

    def test_the_gate_itself_names_both_before_anyone_types(self):
        # The full terms are behind "More info"; these two must be on the
        # screen that is up before the first message.
        page = self.served()
        gate = page[page.index('<h2 id="m-title"'):page.index('<div id="terms"')]
        self.assertIn("Ymir may ask you a question about your thinking", gate)
        self.assertIn("I'd rather not say", gate)
        self.assertIn("send Adeptti a message from this page", gate)
        self.assertIn("He sees who sent it", gate)

    def test_the_old_promises_are_still_there(self):
        page = self.served()
        self.assertIn("Adeptti reads guest conversations", page)
        self.assertIn("saved and read by Adeptti", page)
        self.assertIn("Delete my data", page)                # erasure control
        self.assertIn("Cloudflare", page)
        self.assertIn("Anthropic", page)

    def test_the_new_copy_is_inside_the_hashed_span_so_everyone_re_consents(self):
        # This is the whole re-consent mechanism: the version is a hash OF this
        # copy, so landing new promises inside it re-gates every live guest on
        # their next message. If the wording drifted outside the span, three
        # people would go on chatting under terms that no longer describe the
        # system.
        span = self.span()
        for phrase in ("Sending Adeptti a message.",
                       "Questions Ymir might ask you.",
                       "Declining is completely fine and costs you nothing",
                       "He sees who sent it"):
            self.assertIn(phrase, span)
        live = gw.terms_version()
        edited = self.tmp / "edited.html"
        edited.write_text(gw.GUESTUI.read_text().replace(
            "Declining is completely fine", "Declining is fine"))
        with mock.patch.object(gw, "GUESTUI", edited), \
                mock.patch.object(gw, "_terms_cache", None):
            self.assertNotEqual(gw.terms_version(), live)
        self.assertEqual(gw.terms_version(), live)      # cache restored

    def test_an_old_consent_row_no_longer_lets_a_guest_send(self):
        # The guests on the live machine consented to the previous wording.
        # They must be re-gated, not carried over.
        _, c, _ = self.make()
        self.open_page(c)
        ledger = self.tmp / "data" / "guests_consent.json"
        ledger.parent.mkdir(parents=True, exist_ok=True)
        ledger.write_text(json.dumps({"version": 1, "entries": [
            {"guest_id": "wilma", "name": "Wilma", "ts": 1.0,
             "iso": "2026-07-01T00:00:00-05:00", "user_agent": "old",
             "terms_version": "2026-07-01.deadbeef"}]}))
        self.assertEqual(self.send(c).status_code, 409)
        self.assertEqual(c.post("/gapi/relay", json={"text": "hi"}).status_code,
                         409)

    def test_a_consenting_guest_records_the_new_version(self):
        _, c, _ = self.make()
        self.open_page(c)
        self.consent(c)
        row = json.loads(
            (self.tmp / "data" / "guests_consent.json").read_text())["entries"][0]
        self.assertEqual(row["terms_version"], gw.terms_version())
        self.assertTrue(row["terms_version"].startswith(gw.TERMS_DATE))

    def test_the_new_copy_has_no_em_dashes(self):
        self.assertNotIn("—", gw.GUESTUI.read_text())


# --------------------------------------------------------- device binding
#
# The highest-severity hole this file has ever guarded: consent is keyed to the
# token, so before this a forwarded link handed a stranger the whole transcript
# (GET /gapi/history), the ability to write as that person (POST /gapi/send),
# the ability to text the owner's phone under their name (POST /gapi/relay) and
# a one-tap permanent erase (POST /gapi/forget). Every test below is about the
# door, and half of them are about NOT slamming it on Wilma.

#: Two genuinely different devices, written the way real ones announce
#: themselves. Version numbers are present on purpose: the signal must ignore
#: them (see test_a_browser_update_never_evicts_a_bound_guest).
IPHONE = {
    "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) "
                  "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 "
                  "Mobile/15E148 Safari/604.1",
    "Accept-Language": "en-US,en;q=0.9",
}
LAPTOP = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                  "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 "
                  "Safari/537.36",
    "Accept-Language": "en-GB,en;q=0.8",
}
ANDROID = {
    "User-Agent": "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/126.0.0.0 Mobile Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9",
}
ROTATED = _tok("rot")


class DeviceBindingTest(GuestWebCase):
    def device(self, wt, headers):
        c = self.client_for(wt)
        c.headers.update(headers)
        return c

    def first_visit(self, block=None, headers=None, brain=None):
        """A guest opening their link for the first time, on one device."""
        wt, _c, brain = self.make(block=block, brain=brain)
        c = self.device(wt, headers or IPHONE)
        self.assertEqual(self.open_page(c).status_code, 200)
        return wt, c, brain

    @staticmethod
    def carry(src, dst, marker=True):
        """Move a browser's stored cookies to a fresh client: a restarted
        phone, not a second device."""
        dst.cookies.set(gw.COOKIE, src.cookies.get(gw.COOKIE))
        if marker and src.cookies.get(gw.DEVICE_COOKIE):
            dst.cookies.set(gw.DEVICE_COOKIE, src.cookies.get(gw.DEVICE_COOKIE))
        return dst

    # -- the hole itself ---------------------------------------------------

    def test_a_forwarded_link_is_refused_on_another_device(self):
        wt, c, _ = self.first_visit()
        self.consent(c)
        self.send(c, "something private")
        stranger = self.device(wt, LAPTOP)
        r = stranger.get(f"/g/{VTOK}")
        self.assertEqual(r.status_code, 404)
        self.assertIn("ask Adeptti for a new link", r.text)
        self.assertNotIn("Wilma", r.text)          # names nobody
        self.assertNotIn("Traceback", r.text)
        # and the refusal hands out no credential, so the API stays shut
        self.assertIsNone(stranger.cookies.get(gw.COOKIE))
        self.assertEqual(stranger.get("/gapi/history").status_code, 401)

    def test_every_gapi_route_refuses_a_hand_made_cookie(self):
        # Skipping the page and setting the cookie by hand is the obvious next
        # move, so each route checks the device itself rather than trusting
        # that /g/ turned the stranger away.
        wt, c, _ = self.first_visit()
        self.consent(c)
        self.send(c, "wilma's own words")
        stranger = self.device(wt, LAPTOP)
        stranger.cookies.set(gw.COOKIE, VTOK)
        calls = (
            ("get", "/gapi/history", {}),
            ("post", "/gapi/send", {"json": {"text": "as her"}}),
            ("post", "/gapi/relay", {"json": {"text": "as her"}}),
            ("post", "/gapi/forget", {"json": {"confirm": True}}),
            ("post", "/gapi/consent", {"json": {"accept": True}}),
        )
        for verb, path, kw in calls:
            r = getattr(stranger, verb)(path, **kw)
            self.assertEqual(r.status_code, 403, msg=path)
            self.assertEqual(r.json().get("scope"), "device", msg=path)
            self.assertIn("ask Adeptti for a new link", r.json()["error"],
                          msg=path)
        # nothing was read, written or destroyed
        doc = json.loads(
            (self.tmp / "data" / "guests" / "wilma.json").read_text())
        self.assertEqual([t["text"] for t in doc["turns"]][0],
                         "wilma's own words")
        self.assertEqual(c.get("/gapi/history").json()["stored_turns"], 2)

    def test_gapi_cannot_claim_a_link_before_the_page_is_opened(self):
        # A caller who knows the invite token still has to arrive through /g/.
        # Setting the auth cookie by hand must not create a signal-only device
        # record and silently claim the entire API surface.
        wt, c, _ = self.make()
        c.headers.update(IPHONE)
        c.cookies.set(gw.COOKIE, VTOK)
        r = c.get("/gapi/history")
        self.assertEqual(r.status_code, 403)
        self.assertEqual(r.json().get("scope"), "device")
        self.assertFalse(
            (self.tmp / "data" / "guests" / "_devices.json").exists())

    def test_the_refusal_never_says_whether_the_token_was_real(self):
        # A person probing links must not learn that a token exists from the
        # fact that it is spoken for. Same status, same bytes.
        wt, c, _ = self.first_visit()
        stranger = self.device(wt, LAPTOP)
        guessed = stranger.get("/g/" + "x" * 32)
        refused = stranger.get(f"/g/{VTOK}")
        self.assertEqual(guessed.status_code, refused.status_code)
        self.assertEqual(guessed.text, refused.text)

    def test_a_refused_device_is_named_in_the_log_with_the_fix(self):
        cap = self.capture_logs()
        wt, c, _ = self.first_visit()
        self.device(wt, LAPTOP).get(f"/g/{VTOK}")
        loud = "\n".join(cap.loud())
        self.assertIn("GUEST LINK REFUSED FROM ANOTHER DEVICE", loud)
        self.assertIn("guest=wilma", loud)
        self.assertIn("config.json", loud)          # names the remedy
        self.assertNotIn(VTOK, cap.text())          # never the token

    # -- and NOT slamming it on the guest ---------------------------------

    def test_the_bound_device_keeps_working(self):
        # A fix that logs Wilma out every morning is worse than the hole.
        wt, c, _ = self.first_visit()
        self.consent(c)
        for _ in range(6):                       # reloads
            self.assertEqual(c.get("/g/").status_code, 200)
        self.assertEqual(c.get("/gapi/history").status_code, 200)
        self.assertEqual(self.send(c).status_code, 200)
        # tab closed, phone rebooted: same cookies, new connection
        again = self.carry(c, self.device(wt, IPHONE))
        self.assertEqual(again.get("/g/").status_code, 200)
        self.assertEqual(again.get("/gapi/history").status_code, 200)
        self.assertEqual(self.send(again).status_code, 200)
        # daemon restarted: a new transport reads the binding back off disk
        wt2, _c2, _ = self.make()
        after = self.carry(c, self.device(wt2, IPHONE))
        self.assertEqual(after.get("/g/").status_code, 200)
        self.assertEqual(after.get("/gapi/history").status_code, 200)

    def test_a_browser_update_never_evicts_a_bound_guest(self):
        # The marker is the strong half; the coarse signal must never be able
        # to overrule it, or every iOS release is a lockout.
        wt, c, _ = self.first_visit()
        c.headers["User-Agent"] = IPHONE["User-Agent"].replace("17_5", "18_2")
        c.headers["Accept-Language"] = "fr-FR,fr;q=0.9"
        self.assertEqual(c.get("/g/").status_code, 200)
        self.assertEqual(c.get("/gapi/history").status_code, 200)

    def test_the_same_device_without_its_marker_is_refused(self):
        # Cleared browser, private window and a forwarded link to another
        # same-class phone are indistinguishable. The server marker is the
        # boundary, so losing it requires a token rotation.
        wt, c, _ = self.first_visit()
        self.consent(c)
        lost = self.carry(c, self.device(wt, IPHONE), marker=False)
        self.assertEqual(lost.get("/gapi/history").status_code, 403)
        self.assertEqual(lost.get("/g/").status_code, 404)

    def test_a_legacy_signal_only_record_is_upgraded_by_the_page(self):
        # Older releases could leave an unclaimed record with no marker. It may
        # keep an already-open API tab alive on the same signal, and the next
        # real page visit upgrades it to the strong server marker.
        wt, c, _ = self.make()
        c.headers.update(IPHONE)
        wt._bind_device("wilma", gw._fp("token", VTOK), "",
                        "iphone/safari/en-us")
        c.cookies.set(gw.COOKIE, VTOK)
        self.assertEqual(c.get("/gapi/history").status_code, 200)
        self.assertEqual(c.get("/g/").status_code, 200)
        self.assertTrue(c.cookies.get(gw.DEVICE_COOKIE))
        rec = json.loads(
            (self.tmp / "data" / "guests" / "_devices.json").read_text()
        )["devices"]["wilma"]
        self.assertTrue(rec["device"])

    def test_two_simultaneous_first_opens_admit_only_one_device(self):
        wt, _, _ = self.make()
        pool = PoolTasks()
        wt.tasks = pool
        self.addCleanup(pool.pool.shutdown)
        guest = wt._guest_for_token(VTOK, guests_block())

        def req():
            request = mock.Mock()
            request.headers = {k.lower(): v for k, v in IPHONE.items()}
            request.cookies = {}
            return request

        async def race():
            return await asyncio.gather(
                wt._device_admit(guest, VTOK, req(), page=True),
                wt._device_admit(guest, VTOK, req(), page=True),
            )

        results = asyncio.run(race())
        self.assertEqual(sorted(ok for ok, _marker in results), [False, True])
        self.assertEqual(sum(bool(marker) for _ok, marker in results), 1)

    def test_a_different_device_without_a_marker_is_refused(self):
        wt, c, _ = self.first_visit()
        for other in (LAPTOP, ANDROID):
            stranger = self.carry(c, self.device(wt, other), marker=False)
            self.assertEqual(stranger.get("/g/").status_code, 404, msg=other)
            self.assertEqual(stranger.get("/gapi/history").status_code, 403,
                             msg=other)

    # -- rotation, which is the owner's rebind path -----------------------

    def test_rotation_clears_the_binding_and_kills_the_old_session(self):
        # The terms now promise a replacement link. This test is what makes
        # that promise true.
        wt, c, _ = self.first_visit()
        self.consent(c)
        self.send(c, "kept across the rotation")
        block = guests_block()
        block["people"][0]["token"] = ROTATED
        self.write_config(block)
        # the old cookie stops authenticating at all, on every surface
        self.assertEqual(c.get("/gapi/history").status_code, 401)
        self.assertEqual(self.send(c).status_code, 401)
        self.assertEqual(c.get("/g/").status_code, 404)
        self.assertEqual(self.open_page(c, VTOK).status_code, 404)
        # the new link works, on a device that was never bound
        fresh = self.device(wt, LAPTOP)
        self.assertEqual(self.open_page(fresh, ROTATED).status_code, 200)
        self.assertEqual(fresh.get("/gapi/history").status_code, 200)
        # and nothing she wrote was lost
        self.assertEqual(
            fresh.get("/gapi/history").json()["turns"][0]["text"],
            "kept across the rotation")

    def test_rotation_is_what_moves_a_guest_to_a_new_phone(self):
        wt, old, _ = self.first_visit()
        new_phone = self.device(wt, ANDROID)
        self.assertEqual(self.open_page(new_phone).status_code, 404)  # before
        self.write_config(
            guests_block(people=[{"id": "wilma", "name": "Wilma",
                                  "token": ROTATED, "enabled": True}]))
        self.assertEqual(self.open_page(new_phone, ROTATED).status_code, 200)
        self.assertEqual(new_phone.get("/gapi/history").status_code, 200)

    # -- state on disk -----------------------------------------------------

    def test_the_binding_stores_no_token_no_marker_and_no_message(self):
        wt, c, _ = self.first_visit()
        self.consent(c)
        self.send(c, "a private sentence")
        raw = (self.tmp / "data" / "guests" / "_devices.json").read_text()
        self.assertNotIn(VTOK, raw)
        self.assertNotIn(c.cookies.get(gw.DEVICE_COOKIE), raw)
        self.assertNotIn("a private sentence", raw)
        rec = json.loads(raw)["devices"]["wilma"]
        self.assertEqual(rec["signal"], "iphone/safari/en-us")
        self.assertEqual(
            (self.tmp / "data" / "guests" / "_devices.json").stat().st_mode
            & 0o777, 0o600)

    def test_the_binding_file_is_out_of_the_icloud_sweep_and_the_owner_view(self):
        # DATA/*.json is swept into Apple's cloud unless excluded, and the
        # terms name two third parties, neither of them Apple. One level down
        # is outside that (non-recursive) glob. The name also cannot be
        # mistaken for a guest: ids may not start with an underscore.
        from ymir import icloud_sync
        from ymir.plugins.guests_admin import valid_gid
        wt, c, _ = self.first_visit()
        path = self.tmp / "data" / "guests" / "_devices.json"
        self.assertTrue(path.exists())
        self.assertEqual(path.parent.name, "guests")
        self.assertNotIn("_devices.json", icloud_sync.EXCLUDE_STATE_FILES)
        self.assertFalse(valid_gid("_devices"))
        self.assertIsNone(gw._ID_RE.fullmatch("_devices"))

    def test_erasure_does_not_unbind_the_link(self):
        # Otherwise Delete my data becomes a takeover button for whoever holds
        # a forwarded link.
        wt, c, _ = self.first_visit()
        self.consent(c)
        self.send(c, "gone in a moment")
        self.assertEqual(
            c.post("/gapi/forget", json={"confirm": True}).status_code, 200)
        self.assertFalse(
            (self.tmp / "data" / "guests" / "wilma.json").exists())
        stranger = self.device(wt, LAPTOP)
        self.assertEqual(stranger.get(f"/g/{VTOK}").status_code, 404)
        self.assertEqual(c.get("/g/").status_code, 200)     # she is still in

    def test_two_guests_bind_independently(self):
        wt, v, _ = self.first_visit()
        cody = self.device(wt, LAPTOP)
        self.assertEqual(self.open_page(cody, CTOK).status_code, 200)
        self.assertEqual(cody.get("/gapi/history").json()["name"], "Cody")
        self.assertEqual(v.get("/gapi/history").json()["name"], "Wilma")
        recs = json.loads((self.tmp / "data" / "guests"
                           / "_devices.json").read_text())["devices"]
        self.assertEqual(sorted(recs), ["cody", "wilma"])
        self.assertNotEqual(recs["cody"]["device"], recs["wilma"]["device"])

    def test_a_torn_binding_file_never_locks_anyone_out(self):
        # Fails toward usability: an unreadable file reads as "not bound yet",
        # which re-binds on the next page load rather than shutting the door on
        # a guest for a reason she cannot see or fix.
        wt, c, _ = self.first_visit()
        (self.tmp / "data" / "guests" / "_devices.json").write_text("{{{")
        self.assertEqual(c.get("/g/").status_code, 200)
        self.assertEqual(c.get("/gapi/history").status_code, 200)

    def test_the_marker_cookie_is_locked_down_like_the_auth_cookie(self):
        _, c, _ = self.make()
        c.headers.update(IPHONE)
        r = self.open_page(c)
        setc = " | ".join(r.headers.get_list("set-cookie")).lower()
        self.assertIn(gw.DEVICE_COOKIE, setc)
        marker = [s for s in r.headers.get_list("set-cookie")
                  if s.startswith(gw.DEVICE_COOKIE)][0].lower()
        self.assertIn("httponly", marker)
        self.assertIn("secure", marker)
        self.assertIn("samesite=strict", marker)

    def test_the_page_route_still_meters_a_guessing_run(self):
        # The device check must not have moved the bucket: /g/ is the only
        # internet-facing unauthenticated route.
        _, c, _ = self.make()
        c.headers.update(IPHONE)
        codes = {self.open_page(c, "q" * 32).status_code
                 for _ in range(gw.PAGE_BURST + 6)}
        self.assertIn(429, codes)


class DeviceSignalTest(unittest.TestCase):
    """The coarse half of the fingerprint, on its own."""

    def sig(self, ua, lang="en-US,en;q=0.9"):
        req = mock.Mock()
        req.headers = {"user-agent": ua, "accept-language": lang}
        return gw._device_signal(req)

    def test_families_not_versions(self):
        self.assertEqual(self.sig(IPHONE["User-Agent"]), "iphone/safari/en-us")
        self.assertEqual(self.sig(IPHONE["User-Agent"].replace("17_5", "18_2")),
                         "iphone/safari/en-us")
        self.assertEqual(self.sig(LAPTOP["User-Agent"], "en-GB,en;q=0.8"),
                         "windows/chrome/en-gb")
        self.assertEqual(self.sig(ANDROID["User-Agent"]), "android/chrome/en-us")

    def test_edge_and_firefox_are_not_read_as_chrome_or_safari(self):
        edge = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36 Edg/126.0")
        ff = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:127.0) "
              "Gecko/20100101 Firefox/127.0")
        self.assertEqual(self.sig(edge), "windows/edge/en-us")
        self.assertEqual(self.sig(ff), "mac/firefox/en-us")

    def test_nothing_recognizable_degrades_instead_of_raising(self):
        self.assertEqual(self.sig("", ""), "?/?/?")
        self.assertEqual(self.sig("curl/8.4.0", ""), "?/?/?")

    def test_a_header_cannot_smuggle_anything_into_the_signal(self):
        s = self.sig("iPhone Safari/604.1", "en-US;<script>x</script>")
        self.assertEqual(s, "iphone/safari/en-us")


class DeviceVerdictTest(unittest.TestCase):
    """Which way each branch fails, asserted rather than described."""

    REC = {"token": "tok", "device": "dev", "signal": "iphone/safari/en-us"}

    def test_no_record_binds(self):
        self.assertEqual(gw._device_verdict(None, "tok", "", "s"), "bind")
        self.assertEqual(gw._device_verdict({}, "tok", "dev", "s"), "bind")

    def test_a_rotated_token_rebinds(self):
        self.assertEqual(
            gw._device_verdict(self.REC, "rotated", "dev",
                               "iphone/safari/en-us"), "bind")

    def test_a_matching_marker_wins_over_a_changed_signal(self):
        self.assertEqual(
            gw._device_verdict(self.REC, "tok", "dev", "windows/chrome/en-gb"),
            "ok")

    def test_a_different_marker_is_refused_even_on_a_matching_signal(self):
        self.assertEqual(
            gw._device_verdict(self.REC, "tok", "other",
                               "iphone/safari/en-us"), "refuse")

    def test_a_bound_record_without_its_marker_is_refused(self):
        self.assertEqual(
            gw._device_verdict(self.REC, "tok", "", "iphone/safari/en-us"),
            "refuse")
        self.assertEqual(
            gw._device_verdict(self.REC, "tok", "", "android/chrome/en-us"),
            "refuse")

    def test_an_unclaimed_record_is_signal_only(self):
        rec = dict(self.REC, device="")
        self.assertEqual(
            gw._device_verdict(rec, "tok", "anything", "iphone/safari/en-us"),
            "weak")
        self.assertEqual(
            gw._device_verdict(rec, "tok", "anything", "mac/safari/en-us"),
            "refuse")


# ---------------------------------------------- the link warning + terms v3

class _VisibleText(html_parser.HTMLParser):
    """Text a guest can read at first paint, with no taps.

    "Outside any element that starts hidden or collapsed" is the whole
    requirement for the warning line, and eyeballing the markup is exactly how
    a line ends up inside #terms by accident, so it is parsed: any ancestor
    carrying class="hidden" or a bare hidden attribute takes its subtree out of
    the result. Script and style bodies are dropped too, so a string that only
    appears in JS cannot pass for copy.
    """

    VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input",
            "link", "meta", "source", "track", "wbr"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack: list[tuple[str, bool]] = []
        self.hidden = 0
        self.mute = 0
        self.chunks: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in self.VOID:
            return
        a = dict(attrs)
        hid = ("hidden" in (a.get("class") or "").split()) or ("hidden" in a)
        self.stack.append((tag, hid))
        if hid:
            self.hidden += 1
        if tag in ("script", "style", "template"):
            self.mute += 1

    def handle_startendtag(self, tag, attrs):
        pass                                   # self-closing: nothing to nest

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                for name, hid in self.stack[i:]:
                    if hid:
                        self.hidden -= 1
                    if name in ("script", "style", "template"):
                        self.mute -= 1
                del self.stack[i:]
                return

    def handle_data(self, data):
        if not self.hidden and not self.mute:
            self.chunks.append(data)

    @classmethod
    def of(cls, src: str) -> str:
        p = cls()
        p.feed(src)
        return " ".join(" ".join(p.chunks).split())


#: The first-screen warning, after device binding closed the forwarded-link
#: hole. It has to explain both the pre-claim risk and the post-claim refusal.
LINK_LINE = ("This link is yours alone. Before you first open it, anyone who"
             " has it could claim it. After this device claims it, another"
             " device is refused, even with the link.")
#: Section 3, verbatim: first-run only.
WELCOME_LINE = ("One thing worth knowing: this device has now claimed the link."
                " Another device will be refused, but keep the link to yourself"
                " anyway.")
#: Every clause docs/terms-corrections.md asks for, keyed by its item letter.
TERMS_CLAUSES = {
    "A2-three-kinds": "Three kinds of operational record stay.",
    "A2-relay": "Anything you sent him with Message Adeptti is a text he"
                " already has, like any other text.",
    "A2-counters": "Today's counters for messages, attempts, briefs, brief"
                   " commands, dealership questions, and owner relays stay so"
                   " the daily limits still work.",
    "A2-binding": "The hashed device binding also stays so deletion cannot turn"
                  " a claimed link into a takeover path.",
    "B-heading": "<h3>How long it's kept.</h3>",
    "B-retention": "this chat keeps only the most recent 500 lines, counting"
                   " your messages and Ymir's replies together",
    "B-not-privacy": "That's a storage limit and not a privacy feature",
    "C-age": "This one's for adults. If you're under 18, please don't use it,"
             " and tell Adeptti so he can take your link down.",
    "D1-line": LINK_LINE,
    "D2-heading": "<h3>Your link.</h3>",
    "D2-key": "Before the first open, the link is the key. There's no password,",
    "D2-marker": "The first phone or computer that opens your link receives a"
                 " separate device marker and keeps the link.",
    "D2-remedy": "If it ever gets out, tell Adeptti and he'll replace it.",
    "spec2-key": "Your link starts as your key. Before its first use, anyone who"
                 " has it could open it and claim the conversation.",
    "spec2-remedy": "If you think someone else opened it first or copied it,"
                    " tell Adeptti and he'll replace it.",
    "E-list": "It's an AI. It can be confidently wrong, and nothing it says is"
              " medical, legal, or financial advice.",
    "E-panel": "Ymir is not a doctor, a lawyer, an accountant, or a therapist.",
    "E-qualified": "check it with a person who is qualified to answer",
    "F-instruction": "That's a rule written into its instructions rather than"
                     " a filter that checks each question before it reaches"
                     " you",
    "F-remedy": "ignore it with no explanation owed, and please tell Adeptti"
                " so he can fix it",
    "G-business": "Ymir can read the configured inventory workbook in read-only"
                  " mode",
    "G-business-store": "Your question and its workbook-backed answer are saved"
                        " in this chat like every other message.",
}
#: What each correction replaced. Present again == the correction was reverted
#: by a checkout or a stash, which is how this kind of copy quietly regresses.
TERMS_STALE = (
    "Nothing is kept back.",
    "<p>Nothing here is medical, legal, or financial advice.</p>",
    "It's an AI. It can be confidently wrong. Don't put passwords",
    "It asks at most one per reply, and it never asks about your health",
    "Text Adeptti, it's one command.",
    "It has no access to your files, your email, or your messages",
    "Nothing was sent. Try again in a minute.",
)


class LinkIsPersonalTest(GuestWebCase):
    """docs/link-is-personal-spec.md, applied."""

    def served(self, block=None):
        _, c, _ = self.make(block=block)
        return self.open_page(c).text

    def test_the_line_is_served_to_both_tiers(self):
        for block in (guests_block(), trusted_block()):
            self.clear_device_bindings()
            self.assertIn(LINK_LINE, self.served(block))

    def test_the_line_is_readable_without_opening_anything(self):
        # Not inside #terms, not inside #erase, not inside the relay sheet,
        # not only in JS: a warning behind a tap is a warning nobody reads.
        visible = _VisibleText.of(self.served())
        self.assertIn(LINK_LINE, visible)
        # sanity: the panel copy really is collapsed, so the scan means
        # something
        self.assertNotIn(TERMS_CLAUSES["D2-key"], visible)
        self.assertNotIn("Delete my data", visible)

    def test_the_line_sits_with_the_disclosure_that_names_adeptti(self):
        page = self.served()
        gate = page[page.index('<h2 id="m-title"'):page.index('<div id="terms"')]
        self.assertIn("saved and read by Adeptti", gate)
        self.assertIn(LINK_LINE, gate)

    def test_the_welcome_line_is_first_run_only(self):
        page = self.served()
        self.assertEqual(page.count(WELCOME_LINE.split(".")[0]), 1)
        empty = page[page.index('id="empty"'):page.index('<div id="capnote"')]
        self.assertIn(WELCOME_LINE, " ".join(empty.split()))
        # #empty is what the first reply removes, so this cannot linger
        self.assertIn('if (empty) empty.remove();', page)

    def test_the_terms_clause_is_there(self):
        span = self.served()
        span = span[span.index('<h2 id="m-title"'):span.index('<p id="cancelmsg"')]
        self.assertIn(TERMS_CLAUSES["spec2-key"], " ".join(span.split()))
        self.assertIn(TERMS_CLAUSES["spec2-remedy"], " ".join(span.split()))


class TermsCorrectionsTest(GuestWebCase):
    """docs/terms-corrections.md items a-f, applied."""

    def span(self) -> str:
        src = gw.GUESTUI.read_text()
        return src[src.index(gw._TERMS_FROM):src.index(gw._TERMS_TO)]

    def test_every_corrected_clause_is_in_the_served_terms(self):
        _, c, _ = self.make()
        served = " ".join(self.open_page(c).text.split())
        for key, clause in TERMS_CLAUSES.items():
            self.assertIn(" ".join(clause.split()), served, msg=key)

    def test_the_wording_each_one_replaced_is_gone(self):
        span = " ".join(self.span().split())
        for stale in TERMS_STALE:
            self.assertNotIn(" ".join(stale.split()), span, msg=stale)

    def test_the_retention_sentence_matches_the_code(self):
        # A number in copy that drifts from MAX_TURNS is a false promise about
        # what is kept, which is the whole reason item B exists.
        self.assertEqual(gw.MAX_TURNS, 500)
        self.assertIn(f"most recent {gw.MAX_TURNS} lines", self.span())

    def test_the_erasure_paragraph_matches_what_forget_actually_does(self):
        # _forget keeps all operational counters, the device binding, and
        # cannot reach a delivered relay, so the terms name every category.
        span = self.span()
        self.assertIn(TERMS_CLAUSES["A2-counters"], " ".join(span.split()))
        self.assertIn(TERMS_CLAUSES["A2-binding"], " ".join(span.split()))
        _, c, _ = self.make()
        self.open_page(c)
        self.consent(c)
        self.send(c, "spend one")
        self.assertEqual(
            c.post("/gapi/forget", json={"confirm": True}).status_code, 200)
        usage = json.loads(
            (self.tmp / "data" / "guests_usage.json").read_text())
        self.assertEqual(usage["per_guest"]["wilma"], 1)   # really kept
        for key in ("attempts", "briefs", "commands", "business", "relays"):
            self.assertIn(key, usage)
        devices = json.loads(
            (self.tmp / "data" / "guests" / "_devices.json").read_text())
        self.assertIn("wilma", devices["devices"])

    def test_every_correction_lands_inside_the_hashed_span(self):
        # This is the re-consent mechanism. A clause that drifted outside the
        # span would leave the live guests agreeing to superseded copy.
        src = gw.GUESTUI.read_text()
        live = gw.terms_version()
        for key, clause in TERMS_CLAUSES.items():
            self.assertIn(clause, self.span(), msg=key)
            edited = self.tmp / f"edited-{key}.html"
            edited.write_text(src.replace(clause, clause + " And also."))
            with mock.patch.object(gw, "GUESTUI", edited), \
                    mock.patch.object(gw, "_terms_cache", None):
                self.assertNotEqual(gw.terms_version(), live, msg=key)
        self.assertEqual(gw.terms_version(), live)      # cache restored

    def test_the_corrections_re_gate_a_guest_who_accepted_the_old_copy(self):
        _, c, _ = self.make()
        self.open_page(c)
        ledger = self.tmp / "data" / "guests_consent.json"
        ledger.parent.mkdir(parents=True, exist_ok=True)
        ledger.write_text(json.dumps({"version": 1, "entries": [
            {"guest_id": "wilma", "name": "Wilma", "ts": 1.0,
             "iso": "2026-07-29T00:00:00-05:00", "user_agent": "old",
             "terms_version": "2026-07-30.e5368680"}]}))
        self.assertEqual(self.send(c).status_code, 409)
        self.assertEqual(c.post("/gapi/relay", json={"text": "hi"}).status_code,
                         409)
        self.assertFalse(c.get("/gapi/history").json()["consented"])
        self.assertEqual(self.consent(c).status_code, 200)
        self.assertEqual(self.send(c).status_code, 200)

    def test_the_terms_date_names_the_day_this_shipped(self):
        self.assertEqual(gw.TERMS_DATE, "2026-07-30")
        self.assertTrue(gw.terms_version().startswith("2026-07-30."))

    def test_the_corrected_copy_still_carries_no_em_dashes(self):
        self.assertNotIn("—", gw.GUESTUI.read_text())
        self.assertNotIn("—", gw._LINK_REFUSED)
        self.assertNotIn("—", gw.LINK_REFUSED_MSG)


# ------------------------------------------------ per-guest daily allowance

class PerGuestCapTest(GuestWebCase):
    """One roster entry can carry its own daily_message_cap. The field moves
    that one person's allowance and nothing else: everyone without it keeps
    the global default, the shared global total still binds everyone, and a
    malformed value falls back to the global default rather than raising or
    quietly shrinking the allowance."""

    def with_own_cap(self, value, gcap=500):
        """A roster where Wilma carries her own cap and Cody does not.
        The block default stays at 3 messages (see guests_block)."""
        block = guests_block(global_daily_cap=gcap)
        block["people"][0]["daily_message_cap"] = value
        return block

    def opened(self, wt, token=VTOK):
        c = self.client_for(wt)
        self.assertEqual(self.open_page(c, token).status_code, 200)
        self.assertEqual(self.consent(c).status_code, 200)
        return c

    def test_a_personal_cap_raises_one_guest_above_the_default(self):
        wt, _c, _ = self.make(block=self.with_own_cap(5))
        v = self.opened(wt)
        remaining = [self.send(v).json()["remaining"] for _ in range(5)]
        self.assertEqual(remaining, [4, 3, 2, 1, 0])
        r = self.send(v)
        self.assertEqual(r.status_code, 429)
        self.assertEqual(r.json()["scope"], "guest")
        self.assertIn("(5 messages)", r.json()["error"])

    def test_a_guest_without_the_field_keeps_the_global_default(self):
        wt, _c, _ = self.make(block=self.with_own_cap(5))
        cody = self.opened(wt, CTOK)
        for _ in range(3):
            self.assertEqual(self.send(cody).status_code, 200)
        r = self.send(cody)
        self.assertEqual(r.status_code, 429)
        self.assertIn("(3 messages)", r.json()["error"])

    def test_a_malformed_personal_cap_falls_back_to_the_default(self):
        # True is the trap: bool is an int in Python, so an unguarded int()
        # would read "daily_message_cap": true as a cap of ONE message.
        for bad in ("plenty", 0, -5, True, [200], {"per_day": 200}):
            with self.subTest(value=bad):
                shutil.rmtree(self.tmp / "data", ignore_errors=True)
                wt, _c, _ = self.make(block=self.with_own_cap(bad))
                v = self.opened(wt)
                for _ in range(3):
                    self.assertEqual(self.send(v).status_code, 200)
                r = self.send(v)
                self.assertEqual(r.status_code, 429)
                self.assertIn("(3 messages)", r.json()["error"])

    def test_the_global_total_still_binds_a_raised_guest(self):
        wt, _c, _ = self.make(block=self.with_own_cap(200, gcap=4))
        v = self.opened(wt)
        for _ in range(4):
            self.assertEqual(self.send(v).status_code, 200)
        r = self.send(v)
        self.assertEqual(r.status_code, 429)
        self.assertEqual(r.json()["scope"], "global")

    def test_history_and_the_page_report_the_personal_cap(self):
        wt, _c, _ = self.make(block=self.with_own_cap(200))
        v = self.client_for(wt)
        page = self.open_page(v)
        self.assertIn("200 messages a day", page.text)
        self.assertEqual(self.consent(v).status_code, 200)
        self.assertEqual(self.send(v).status_code, 200)
        self.assertEqual(v.get("/gapi/history").json()["remaining"], 199)
        # and Cody's page still shows the global default
        cody = self.client_for(wt)
        self.assertIn("3 messages a day",
                      self.open_page(cody, CTOK).text)
