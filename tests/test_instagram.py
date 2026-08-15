"""Offline tests for the instagram plugin (no network, no Keychain).

Graph API HTTP and the Keychain read are monkeypatched. Verifies id resolution,
insight summarizing, graceful error handling, and the two config-driven
properties this plugin gained when the owner's account identity moved out of
source: the handle is read from config, and an unconfigured install registers no
job and makes no outbound request.

Every handle below is invented.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_instagram -v
"""

from __future__ import annotations

import asyncio
import unittest

from ymir.events import Message
from ymir.plugins import instagram as ig
from ymir.plugins.base import Context
from ymir.plugins.igrowth import _focus

HANDLE = "@testcreator"


class FakeTasks:
    async def run_sync(self, fn, *args, **kwargs):
        return fn(*args, **kwargs)


class FakeScheduler:
    def __init__(self):
        self.jobs = {}

    def register(self, name, run, every_hours=None, at_hour=None):
        self.jobs[name] = {"run": run, "every_hours": every_hours, "at_hour": at_hour}


def make_ctx(extras=None):
    async def notify(chat_id, reply):
        return None

    return Context(
        config=None, brain=None, memory=None, tasks=FakeTasks(),
        notify=notify, scheduler=FakeScheduler(), extras=extras or {},
    )


class _KeychainBase(unittest.TestCase):
    """No test may reach the real Keychain or the real Graph API."""

    def setUp(self):
        self._orig_secret = ig._keychain_secret
        self._orig_get = ig._graph_get
        self._orig_abs = ig._graph_get_abs
        self.token = ""
        ig._keychain_secret = lambda *a, **k: self.token

        def _no_network(*a, **k):
            raise AssertionError("outbound Graph call in an offline test")

        ig._graph_get = _no_network
        ig._graph_get_abs = _no_network

    def tearDown(self):
        ig._keychain_secret = self._orig_secret
        ig._graph_get = self._orig_get
        ig._graph_get_abs = self._orig_abs


class ResolveIdTest(unittest.TestCase):
    def test_configured_id_wins(self):
        gid, err = ig._resolve_ig_id("tok", "17841400000000000")
        self.assertEqual(gid, "17841400000000000")
        self.assertEqual(err, "")

    def test_discovers_via_me(self):
        # Path A: GET /me?fields=user_id,username
        orig = ig._graph_get
        ig._graph_get = lambda path, params, token: {"user_id": "999", "username": "testcreator"}
        try:
            gid, err = ig._resolve_ig_id("tok", "")
            self.assertEqual(gid, "999")
            self.assertEqual(err, "")
        finally:
            ig._graph_get = orig

    def test_api_error_surfaced(self):
        orig = ig._graph_get
        ig._graph_get = lambda *a, **k: {"error": {"message": "bad token"}}
        try:
            gid, err = ig._resolve_ig_id("tok", "")
            self.assertEqual(gid, "")
            self.assertIn("bad token", err)
        finally:
            ig._graph_get = orig


class SummarizeTest(unittest.TestCase):
    def _overview(self):
        return {
            "profile": {"username": "testcreator", "followers_count": 12000, "media_count": 88},
            "posts": [
                {"id": "1", "media_product_type": "REELS", "media_type": "VIDEO",
                 "caption": "night drive", "like_count": 800,
                 "_insights": {"reach": 50000, "views": 60000, "saved": 400, "shares": 120}},
                {"id": "2", "media_type": "IMAGE", "caption": "static",
                 "like_count": 200, "_insights": {"reach": 5000, "saved": 20, "shares": 5}},
            ],
        }

    def test_summary_has_handle_and_top_posts(self):
        s = ig._summarize(self._overview())
        # the handle in the summary comes from the API response, never source
        self.assertIn("@testcreator", s)
        self.assertIn("12,000 followers", s)
        self.assertIn("reach", s)

    def test_reels_takeaway(self):
        s = ig._summarize(self._overview())
        # reel reach (50k) >> image reach (5k) → should nudge toward reels
        self.assertIn("Reels", s)

    def test_no_posts_ok(self):
        s = ig._summarize({"profile": {"username": "x", "followers_count": 0, "media_count": 0}, "posts": []})
        self.assertIn("@x", s)


class HandleIsConfiguredTest(_KeychainBase):
    """The account named in the setup walkthrough comes from config.json."""

    def test_no_handle_configured_means_no_handle_in_the_text(self):
        text = ig._setup_text("")
        self.assertIn("switch your Instagram account to a Creator account", text)
        self.assertNotIn("@", text.split("security add-generic-password")[0])

    def test_a_configured_handle_is_used_verbatim(self):
        self.assertIn(f"switch {HANDLE} to a Creator account", ig._setup_text(HANDLE))

    def test_handle_reader_ignores_junk(self):
        self.assertEqual(ig._handle({}), "")
        self.assertEqual(ig._handle({"handle": "   "}), "")
        self.assertEqual(ig._handle({"handle": 42}), "")
        self.assertEqual(ig._handle({"handle": f"  {HANDLE} "}), HANDLE)

    def test_the_module_source_names_no_account(self):
        import pathlib
        src = pathlib.Path(ig.__file__).read_text()
        self.assertNotIn("ilovemcars", src)
        # the only "@" literals left are in f-string summary output
        self.assertNotIn("@i", src)


class UnconfiguredTest(_KeychainBase):
    """No token means: no scheduled job, and not one outbound request."""

    def test_handle_returns_the_walkthrough_without_calling_the_api(self):
        ctx = make_ctx({"instagram": {"handle": HANDLE}})
        msg = Message(chat_id="c", text="instagram", source="imessage")
        reply = asyncio.run(ig.InstagramPlugin().handle(msg, {}, ctx))
        self.assertIn("isn't connected yet", reply.text)
        self.assertIn(HANDLE, reply.text)

    def test_no_token_registers_no_refresh_job(self):
        ctx = make_ctx()
        asyncio.run(ig.InstagramPlugin().startup(ctx))
        self.assertEqual(ctx.scheduler.jobs, {})

    def test_a_token_registers_the_daily_refresh_job(self):
        self.token = "long-lived-token"
        ctx = make_ctx()
        asyncio.run(ig.InstagramPlugin().startup(ctx))
        self.assertIn("instagram_token_refresh", ctx.scheduler.jobs)
        self.assertEqual(
            ctx.scheduler.jobs["instagram_token_refresh"]["every_hours"], 24)

    def test_no_scheduler_registers_nothing(self):
        self.token = "long-lived-token"
        ctx = make_ctx()
        ctx.scheduler = None
        asyncio.run(ig.InstagramPlugin().startup(ctx))  # must not raise

    def test_a_keychain_failure_never_blocks_boot(self):
        def boom(*a, **k):
            raise OSError("keychain locked")
        ig._keychain_secret = boom
        ctx = make_ctx()
        asyncio.run(ig.InstagramPlugin().startup(ctx))
        self.assertEqual(ctx.scheduler.jobs, {})

    def test_refresh_without_a_token_makes_no_request(self):
        self.assertEqual(ig._refresh_if_due(), "no token")


class IGrowthFocusTest(unittest.TestCase):
    def test_focus_routing(self):
        self.assertEqual(_focus("where are good shoot spots?"), "locations")
        self.assertEqual(_focus("what song should I use"), "songs")
        self.assertEqual(_focus("give me reel ideas"), "plan")


if __name__ == "__main__":
    unittest.main()
