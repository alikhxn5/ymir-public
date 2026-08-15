"""Regression tests for the SoundCloud likes watcher.

Covers two live bugs:

1. The "text loop": a track whose port always failed (sc2music: "already
   downloaded") was never added to `seen`, so every 10-minute poll
   re-detected it, re-failed, and re-texted — forever. Fix: retries are
   silent and capped; after MAX_TRIES the track is parked (added to seen,
   error persisted) with a SINGLE notification.

2. The "missing binary" spam (post machine-migration): sc2music absent meant
   every new like failed 3x and was given up, with error lines every poll.
   Fix: binary availability is reconciled per poll/startup — when missing,
   porting pauses (no attempts, no burned retries), one log warning + at most
   one owner text (debounced in an atomic DATA/ state file); when the binary
   recovers, parked tracks get exactly one automatic retry.

Deterministic, no network/subprocess: module fns are monkeypatched, state
files and the fake binary live in tmp.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_soundcloud_watch -v
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from ymir.plugins import soundcloud_watch as sw
from ymir.plugins.soundcloud_watch import MAX_TRIES, SoundCloudWatchPlugin


class FakeTasks:
    async def run_sync(self, fn, *a):
        return fn(*a)


class FakeScheduler:
    def __init__(self):
        self.jobs = []

    def register(self, name, fn, **kw):
        self.jobs.append((name, fn, kw))


class FakeIMessage:
    chat_identifier = "me"


class FakeConfig:
    imessage = FakeIMessage()


class FakeCtx:
    def __init__(self, notify, extras=None):
        self.extras = extras if extras is not None else {
            # A clearly fictional handle. No test may depend on the owner's
            # real one: a fixture is a public file, and the watcher's behaviour
            # has nothing to do with whose account it polls.
            "soundcloud": {"user": "example-artist", "poll_minutes": 10}
        }
        self.tasks = FakeTasks()
        self.notify = notify
        self.scheduler = FakeScheduler()
        self.config = FakeConfig()


class SoundCloudWatchTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        d = Path(self._tmp.name)
        # redirect state files so tests never touch the real DATA dir
        sw.STATE = d / "seen.json"
        sw.FAILED = d / "failed.json"
        sw.BINSTATE = d / "binstate.json"
        # baseline seen with an unrelated url so _sync isn't in first-run mode
        sw.STATE.write_text(json.dumps(["https://soundcloud.com/x/baseline"]))
        # a fake sc2music binary the plugin's existence check can see
        self.bin = d / "sc2music"
        self.bin.write_text("#!/bin/sh\n")
        self.sent = []

        async def notify(chat, reply):
            self.sent.append(reply.text)

        self.ctx = FakeCtx(notify)
        self.ctx.extras["soundcloud"]["sc2music"] = str(self.bin)
        self.plugin = SoundCloudWatchPlugin()
        self._orig_fetch = sw._fetch_feed
        self._orig_port = sw._port_track

    def tearDown(self):
        sw._fetch_feed = self._orig_fetch
        sw._port_track = self._orig_port
        self._tmp.cleanup()

    def _set_likes(self, likes):
        sw._fetch_feed = lambda user, kind, depth: list(likes)

    def _set_port(self, fn):
        sw._port_track = fn

    def _sync(self):
        asyncio.run(self.plugin._sync(self.ctx, notify_chat="me"))

    def _startup(self):
        asyncio.run(self.plugin.startup(self.ctx))

    # ---- the loop bug ----

    def test_persistent_failure_gives_up_and_notifies_once(self):
        self._set_likes([{"url": "https://sc/track1", "title": "Carry My Wings"}])
        self._set_port(lambda url, playlist, sc2: (False, "already downloaded ✗"))

        for _ in range(6):          # six polls
            self._sync()

        # exactly ONE notification total (the park), never one per poll
        self.assertEqual(len(self.sent), 1,
                         f"a permanent failure must notify once, not per poll: {self.sent}")
        self.assertIn("Carry My Wings", self.sent[0])
        # track is now in seen → permanently skipped, loop broken
        self.assertIn("https://sc/track1", self.plugin._seen())

    def test_transient_failure_is_silent(self):
        self._set_likes([{"url": "https://sc/t2", "title": "T2"}])
        self._set_port(lambda url, playlist, sc2: (False, "network blip"))
        self._sync()               # one failure, below the cap
        self.assertEqual(self.sent, [], "a single transient failure must not text")
        self.assertNotIn("https://sc/t2", self.plugin._seen())

    def test_failure_then_success_ports_cleanly(self):
        calls = {"n": 0}

        def port(url, playlist, sc2):
            calls["n"] += 1
            return (calls["n"] >= 2, "ok" if calls["n"] >= 2 else "blip")

        self._set_likes([{"url": "https://sc/t3", "title": "T3"}])
        self._set_port(port)
        self._sync()               # fails (silent)
        self._sync()               # succeeds
        self.assertIn("https://sc/t3", self.plugin._seen())
        self.assertTrue(any("Ported" in m and "T3" in m for m in self.sent))
        self.assertFalse(any("Couldn't port" in m for m in self.sent),
                         "a track that eventually succeeds must not report a give-up")

    def test_success_notifies_and_marks_seen(self):
        self._set_likes([{"url": "https://sc/t4", "title": "T4"}])
        self._set_port(lambda url, playlist, sc2: (True, "done"))
        self._sync()
        self.assertIn("https://sc/t4", self.plugin._seen())
        self.assertEqual(len(self.sent), 1)
        self.assertIn("Ported", self.sent[0])

    def test_given_up_track_never_retried(self):
        ports = {"n": 0}

        def port(url, playlist, sc2):
            ports["n"] += 1
            return (False, "always fails")

        self._set_likes([{"url": "https://sc/t5", "title": "T5"}])
        self._set_port(port)
        for _ in range(3):
            self._sync()           # reaches the cap, parks
        attempts_at_park = ports["n"]
        for _ in range(3):
            self._sync()           # further polls must NOT re-attempt it
        self.assertEqual(ports["n"], attempts_at_park,
                         "a parked track must not be re-attempted while the binary is fine")

    # ---- sc2music path configuration ----

    def test_sc2music_path_defaults_to_home(self):
        ctx = FakeCtx(self.ctx.notify, extras={"soundcloud": {"user": "u"}})
        cfg = self.plugin._cfg(ctx)
        self.assertEqual(cfg["sc2music"], Path.home() / "sc2music" / "sc2music")

    def test_sc2music_path_configurable_and_expands_user(self):
        ctx = FakeCtx(self.ctx.notify, extras={
            "soundcloud": {"user": "u", "sc2music": "~/custom/bin/sc2music"}
        })
        cfg = self.plugin._cfg(ctx)
        self.assertEqual(cfg["sc2music"], Path.home() / "custom" / "bin" / "sc2music")

    # ---- missing binary ----

    def test_missing_binary_startup_warns_and_notifies_once(self):
        self.bin.unlink()
        with self.assertLogs("ymir.soundcloud", level="WARNING") as logs:
            self._startup()
        self.assertTrue(any("sc2music not found" in m for m in logs.output))
        self.assertEqual(len(self.sent), 1, "startup must text the owner once")
        self.assertIn("sc2music", self.sent[0])
        # job still registered so the watcher can recover on its own
        self.assertEqual([j[0] for j in self.ctx.scheduler.jobs], ["soundcloud_likes"])

        self._startup()            # daemon restart while still missing
        self.assertEqual(len(self.sent), 1,
                         "the missing-binary text must be debounced across restarts")

    def test_missing_binary_no_per_track_attempts_or_spam(self):
        self.bin.unlink()
        ports = {"n": 0}

        def port(url, playlist, sc2):
            ports["n"] += 1
            return (False, "should never run")

        self._set_likes([{"url": "https://sc/t6", "title": "T6"}])
        self._set_port(port)
        for _ in range(5):
            self._sync()
        self.assertEqual(ports["n"], 0, "no port attempts while the binary is missing")
        self.assertEqual(self.plugin._failed(), {},
                         "an infra failure must not burn per-track retries")
        self.assertNotIn("https://sc/t6", self.plugin._seen())
        self.assertEqual(len(self.sent), 1, "one missing-binary text total, no per-poll spam")

    # ---- parking + retry after recovery ----

    def test_three_failures_park_with_error_persisted(self):
        self._set_likes([{"url": "https://sc/t7", "title": "T7"}])
        self._set_port(lambda url, playlist, sc2: (False, "conversion exploded"))
        for _ in range(MAX_TRIES):
            self._sync()
        failed = self.plugin._failed()
        self.assertIn("https://sc/t7", failed)
        rec = failed["https://sc/t7"]
        self.assertTrue(rec["parked"])
        self.assertEqual(rec["tries"], MAX_TRIES)
        self.assertEqual(rec["error"], "conversion exploded")
        self.assertEqual(rec["title"], "T7")
        self.assertIn("https://sc/t7", self.plugin._seen())
        self.assertEqual(len(self.sent), 1)
        self.assertIn("Couldn't port", self.sent[0])

    def test_parked_track_retried_once_after_recovery_success(self):
        self._set_likes([{"url": "https://sc/t8", "title": "T8"}])
        self._set_port(lambda url, playlist, sc2: (False, "bad day"))
        for _ in range(MAX_TRIES):
            self._sync()           # parked
        self.sent.clear()

        self.bin.unlink()          # binary disappears
        self._sync()               # observes missing (one text)
        self.sent.clear()

        self.bin.write_text("#!/bin/sh\n")   # binary recovers
        self._set_port(lambda url, playlist, sc2: (True, "ok"))
        self._sync()
        self.assertTrue(any("Ported" in m and "T8" in m for m in self.sent),
                        f"recovered binary must retry the parked track: {self.sent}")
        self.assertIn("https://sc/t8", self.plugin._seen())
        self.assertNotIn("https://sc/t8", self.plugin._failed())

    def test_parked_track_reparked_after_single_failed_recovery_retry(self):
        self._set_likes([{"url": "https://sc/t9", "title": "T9"}])
        self._set_port(lambda url, playlist, sc2: (False, "still broken"))
        for _ in range(MAX_TRIES):
            self._sync()           # parked
        self.bin.unlink()
        self._sync()               # missing episode
        self.bin.write_text("#!/bin/sh\n")

        ports = {"n": 0}

        def port(url, playlist, sc2):
            ports["n"] += 1
            return (False, "still broken")

        self._set_port(port)
        for _ in range(3):
            self._sync()           # recovery poll + 2 more
        self.assertEqual(ports["n"], 1,
                         "a parked track gets exactly ONE retry after recovery")
        rec = self.plugin._failed()["https://sc/t9"]
        self.assertTrue(rec["parked"], "failed recovery retry must re-park")
        self.assertIn("https://sc/t9", self.plugin._seen())

    def test_recovery_retry_runs_even_if_track_left_likes_feed(self):
        self._set_likes([{"url": "https://sc/t10", "title": "T10"}])
        self._set_port(lambda url, playlist, sc2: (False, "nope"))
        for _ in range(MAX_TRIES):
            self._sync()           # parked
        self.bin.unlink()
        self._sync()
        self.bin.write_text("#!/bin/sh\n")

        self._set_likes([])        # track no longer within scan_depth
        self._set_port(lambda url, playlist, sc2: (True, "ok"))
        self._sync()
        self.assertIn("https://sc/t10", self.plugin._seen())
        self.assertNotIn("https://sc/t10", self.plugin._failed())

    # ---- state-file compatibility ----

    def test_legacy_failed_format_still_loads(self):
        sw.FAILED.write_text(json.dumps({"https://sc/old": 2}))
        failed = self.plugin._failed()
        self.assertEqual(failed["https://sc/old"]["tries"], 2)
        self.assertFalse(failed["https://sc/old"]["parked"])
        # one more failure crosses the legacy count into a park
        self._set_likes([{"url": "https://sc/old", "title": "Old"}])
        self._set_port(lambda url, playlist, sc2: (False, "still failing"))
        self._sync()
        self.assertTrue(self.plugin._failed()["https://sc/old"]["parked"])
        self.assertIn("https://sc/old", self.plugin._seen())

    def test_seen_file_stays_plain_url_list(self):
        self._set_likes([{"url": "https://sc/t11", "title": "T11"}])
        self._set_port(lambda url, playlist, sc2: (True, "ok"))
        self._sync()
        data = json.loads(sw.STATE.read_text())
        self.assertIsInstance(data, list)
        self.assertTrue(all(isinstance(u, str) for u in data))


if __name__ == "__main__":
    unittest.main()
