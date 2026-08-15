"""selfupdate — the gated self-update path.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_selfupdate -v
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ymir.events import Message, Reply
from ymir.plugins.selfupdate import SelfUpdatePlugin

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "selfupdate.sh"


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True, timeout=30)


class _RepoTest(unittest.TestCase):
    """A miniature clone-of-a-clone so ff-only merges are real."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="selfupdate_test_"))
        self.origin = self.dir / "origin"
        self.origin.mkdir()
        _git(self.origin, "init", "-q", "-b", "main")
        _git(self.origin, "config", "user.email", "t@t.t")
        _git(self.origin, "config", "user.name", "t")
        (self.origin / "f.txt").write_text("one\n")
        _git(self.origin, "add", "-A")
        _git(self.origin, "commit", "-qm", "one")
        self.repo = self.dir / "repo"
        subprocess.run(["git", "clone", "-q", str(self.origin), str(self.repo)],
                       capture_output=True, timeout=60)
        _git(self.repo, "config", "user.email", "t@t.t")
        _git(self.repo, "config", "user.name", "t")
        (self.repo / "scripts").mkdir(exist_ok=True)
        shutil.copy(SCRIPT, self.repo / "scripts" / "selfupdate.sh")
        os.chmod(self.repo / "scripts" / "selfupdate.sh", 0o755)
        (self.repo / "data").mkdir(exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _advance_origin(self, text: str = "two\n") -> str:
        (self.origin / "f.txt").write_text(text)
        _git(self.origin, "add", "-A")
        _git(self.origin, "commit", "-qm", "two")
        return _git(self.origin, "rev-parse", "HEAD").stdout.strip()

    def _run(self, *args: str, **env_extra) -> subprocess.CompletedProcess:
        env = dict(os.environ)
        env["YMIR_SELFUPDATE_TEST"] = "1"
        # The throwaway repo has no .venv and no ymir/ tree, so the REAL verify
        # command can only fail there. Default it to a passing no-op so the
        # success path is testable; the rollback tests inject "false", and
        # DefaultVerifyIsTheRealSuite below pins the un-overridden default.
        env["YMIR_SELFUPDATE_VERIFY"] = "true"
        env.update(env_extra)
        return subprocess.run(
            ["bash", str(self.repo / "scripts" / "selfupdate.sh"), *args],
            capture_output=True, text=True, timeout=120, env=env, cwd=str(self.repo),
        )

    def _state(self) -> dict:
        p = self.repo / "data" / "selfupdate_state.json"
        return json.loads(p.read_text()) if p.exists() else {}


class DirtyTreeAborts(_RepoTest):
    def test_dirty_worktree_aborts_before_touching_anything(self):
        self._advance_origin()
        (self.repo / "f.txt").write_text("local edit\n")
        before = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        r = self._run()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("dirty", (r.stdout + r.stderr).lower())
        self.assertEqual(_git(self.repo, "rev-parse", "HEAD").stdout.strip(), before)
        self.assertEqual((self.repo / "f.txt").read_text(), "local edit\n")


class FastForwardOnly(_RepoTest):
    def test_diverged_history_aborts_without_merging(self):
        self._advance_origin()
        (self.repo / "local.txt").write_text("mine\n")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-qm", "local divergence")
        before = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        r = self._run()
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(_git(self.repo, "rev-parse", "HEAD").stdout.strip(), before)

    def test_clean_fast_forward_advances_and_records_state(self):
        target = self._advance_origin()
        r = self._run()
        self.assertEqual(r.returncode, 0, msg=r.stdout + r.stderr)
        self.assertEqual(_git(self.repo, "rev-parse", "HEAD").stdout.strip(), target)
        st = self._state()
        self.assertEqual(st.get("status"), "pending_verify")
        self.assertEqual(st.get("to"), target)
        self.assertTrue(st.get("from"))


class RollbackOnFailedVerify(_RepoTest):
    def test_failing_verify_rolls_back_and_never_restarts(self):
        self._advance_origin()
        before = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        r = self._run(YMIR_SELFUPDATE_VERIFY="false")   # verify command that fails
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(_git(self.repo, "rev-parse", "HEAD").stdout.strip(), before)
        self.assertNotIn("kickstart", r.stdout)
        self.assertEqual(self._state().get("status"), "rolled_back")

    def test_up_to_date_is_a_no_op(self):
        r = self._run()
        self.assertEqual(r.returncode, 0, msg=r.stdout + r.stderr)
        self.assertIn("already up to date", r.stdout)
        self.assertEqual(self._state(), {})


class DefaultVerifyIsTheRealSuite(_RepoTest):
    """Ordering is the entire safety argument: the new code must compile and
    pass its tests ON DISK before anything touches the service. Pin that the
    un-overridden verify command really is py_compile + the unit suite on the
    venv interpreter, so a future edit can't quietly turn verification off."""

    def test_unoverridden_verify_runs_compile_and_unittest_then_rolls_back(self):
        self._advance_origin()
        before = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        env = dict(os.environ)
        env["YMIR_SELFUPDATE_TEST"] = "1"
        env.pop("YMIR_SELFUPDATE_VERIFY", None)
        r = subprocess.run(
            ["bash", str(self.repo / "scripts" / "selfupdate.sh")],
            capture_output=True, text=True, timeout=120, env=env, cwd=str(self.repo),
        )
        out = r.stdout + r.stderr
        self.assertIn(".venv/bin/python -m py_compile", out)
        # The real suite, run through the isolated runner. selfupdate executes
        # inside the production checkout, so a bare `unittest discover` here
        # would write live data/ and work/ mid-replacement.
        self.assertIn("bash scripts/test.sh", out)
        self.assertNotIn("-m unittest discover", out)
        # no venv in the throwaway repo → verification fails → rollback, and
        # the service is never touched.
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(_git(self.repo, "rev-parse", "HEAD").stdout.strip(), before)
        self.assertEqual(self._state().get("status"), "rolled_back")
        self.assertNotIn("kickstart", out)


class ApprovedShaPinning(_RepoTest):
    """The owner approves a specific commit range. If origin moves between the
    approval and the spawn, the code that would land is not the code that was
    approved — abort rather than apply it."""

    def test_stale_expected_sha_aborts(self):
        self._advance_origin()
        before = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        r = self._run("0" * 40)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("moved since approval", r.stdout + r.stderr)
        self.assertEqual(_git(self.repo, "rev-parse", "HEAD").stdout.strip(), before)

    def test_matching_expected_sha_proceeds(self):
        target = self._advance_origin()
        r = self._run(target)
        self.assertEqual(r.returncode, 0, msg=r.stdout + r.stderr)
        self.assertEqual(_git(self.repo, "rev-parse", "HEAD").stdout.strip(), target)


# --------------------------------------------------------------------------- #
# the plugin — check, gated apply, boot report
# --------------------------------------------------------------------------- #


class _Ctx:
    """Minimal Context stand-in — only what the plugin actually touches."""

    def __init__(self, approve=True):
        self.sent: list[tuple[str, Reply]] = []
        self.jobs: dict = {}
        self.approve = approve
        self.extras = {}
        outer = self

        class _Sched:
            def register(self, name, run, every_hours=None, at_hour=None):
                outer.jobs[name] = (run, every_hours, at_hour)

        class _Appr:
            async def ask(self, chat_id, prompt, notify, timeout=120.0, actor="plugin"):
                return outer.approve

        class _Tasks:
            async def run_sync(self, fn, *a, **kw):
                return fn(*a, **kw)

        class _IM:
            chat_identifier = "chat1"

        class _Cfg:
            imessage = _IM()

        self.scheduler, self.approvals, self.tasks, self.config = (
            _Sched(), _Appr(), _Tasks(), _Cfg())

    async def notify(self, chat_id, reply):
        self.sent.append((chat_id, reply))


class PluginBehavior(unittest.TestCase):
    def _msg(self, text):
        return Message(chat_id="chat1", text=text, source="imessage")

    def test_check_never_applies_anything(self):
        ctx = _Ctx()
        p = SelfUpdatePlugin()
        with mock.patch.object(SelfUpdatePlugin, "_pending",
                               return_value=(["abc1234 a new commit"], "aaa", "bbb")), \
             mock.patch.object(SelfUpdatePlugin, "_spawn") as spawn:
            reply = asyncio.run(p.handle(self._msg("update check"), {}, ctx))
        spawn.assert_not_called()
        self.assertIn("1", reply.text)

    def test_apply_requires_approval_and_denial_spawns_nothing(self):
        ctx = _Ctx(approve=False)
        p = SelfUpdatePlugin()
        with mock.patch.object(SelfUpdatePlugin, "_pending",
                               return_value=(["abc1234 a new commit"], "aaa", "bbb")), \
             mock.patch.object(SelfUpdatePlugin, "_spawn") as spawn:
            reply = asyncio.run(p.handle(self._msg("update now"), {}, ctx))
        spawn.assert_not_called()
        self.assertIn("ancel", reply.text)

    def test_approved_apply_spawns_the_updater(self):
        ctx = _Ctx(approve=True)
        p = SelfUpdatePlugin()
        with mock.patch.object(SelfUpdatePlugin, "_pending",
                               return_value=(["abc1234 a new commit"], "aaa", "bbb")), \
             mock.patch.object(SelfUpdatePlugin, "_spawn") as spawn:
            asyncio.run(p.handle(self._msg("update now"), {}, ctx))
        spawn.assert_called_once()

    def test_apply_shows_a_dry_run_preview_before_asking(self):
        # fail-closed gate: the owner sees exactly what will happen, THEN is
        # asked. planner.confirm owns that ordering — we must go through it.
        ctx = _Ctx(approve=False)
        p = SelfUpdatePlugin()
        with mock.patch.object(SelfUpdatePlugin, "_pending",
                               return_value=(["abc1234 a new commit"], "aaa", "bbb")), \
             mock.patch.object(SelfUpdatePlugin, "_spawn"):
            asyncio.run(p.handle(self._msg("update now"), {}, ctx))
        self.assertTrue(any("DRY RUN" in r.text for _, r in ctx.sent))

    def test_apply_with_nothing_pending_never_asks_and_never_spawns(self):
        ctx = _Ctx(approve=True)
        p = SelfUpdatePlugin()
        with mock.patch.object(SelfUpdatePlugin, "_pending",
                               return_value=([], "aaa", "aaa")), \
             mock.patch.object(SelfUpdatePlugin, "_spawn") as spawn:
            reply = asyncio.run(p.handle(self._msg("update now"), {}, ctx))
        spawn.assert_not_called()
        self.assertEqual(ctx.sent, [])
        self.assertIn("up to date", reply.text.lower())

    def test_startup_registers_a_check_job_and_reports_a_pending_update(self):
        ctx = _Ctx()
        p = SelfUpdatePlugin()
        state = {"status": "updated", "from": "a" * 40, "to": "b" * 40,
                 "detail": "healthy", "ts": 1}
        with mock.patch.object(SelfUpdatePlugin, "_read_state", return_value=state), \
             mock.patch.object(SelfUpdatePlugin, "_clear_state") as clear:
            asyncio.run(p.startup(ctx))
        self.assertIn("update_check", ctx.jobs)
        self.assertTrue(any("updated" in r.text.lower() for _, r in ctx.sent))
        clear.assert_called_once()

    def test_startup_reports_a_rollback(self):
        ctx = _Ctx()
        p = SelfUpdatePlugin()
        state = {"status": "rolled_back", "from": "a" * 40, "to": "b" * 40,
                 "detail": "verification failed", "ts": 1}
        with mock.patch.object(SelfUpdatePlugin, "_read_state", return_value=state), \
             mock.patch.object(SelfUpdatePlugin, "_clear_state") as clear:
            asyncio.run(p.startup(ctx))
        self.assertTrue(any("verification failed" in r.text for _, r in ctx.sent))
        clear.assert_called_once()

    def test_startup_is_silent_when_no_update_happened(self):
        ctx = _Ctx()
        p = SelfUpdatePlugin()
        with mock.patch.object(SelfUpdatePlugin, "_read_state", return_value={}), \
             mock.patch.object(SelfUpdatePlugin, "_clear_state") as clear:
            asyncio.run(p.startup(ctx))
        self.assertEqual(ctx.sent, [])
        clear.assert_not_called()
        self.assertEqual(ctx.jobs["update_check"][2], 9)   # daily, at_hour


class ScheduledCheckNotifiesOnly(unittest.TestCase):
    """The scheduled job must NEVER apply an update: auto-apply would turn a
    compromised git remote into remote code execution on this Mac."""

    def _job(self, ctx, p):
        return ctx.jobs["update_check"][0]

    def test_daily_job_notifies_but_never_spawns(self):
        ctx = _Ctx()
        p = SelfUpdatePlugin()
        with mock.patch.object(SelfUpdatePlugin, "_read_state", return_value={}), \
             mock.patch.object(SelfUpdatePlugin, "_clear_state"):
            asyncio.run(p.startup(ctx))
        with mock.patch.object(SelfUpdatePlugin, "_pending",
                               return_value=(["abc1234 new"], "aaa", "bbb")), \
             mock.patch.object(SelfUpdatePlugin, "_spawn") as spawn, \
             mock.patch.object(SelfUpdatePlugin, "_notified_sha", return_value=""), \
             mock.patch.object(SelfUpdatePlugin, "_mark_notified") as mark:
            asyncio.run(self._job(ctx, p)())
        spawn.assert_not_called()
        self.assertEqual(len(ctx.sent), 1)
        mark.assert_called_once_with("bbb")

    def test_daily_job_does_not_double_notify_for_the_same_head(self):
        ctx = _Ctx()
        p = SelfUpdatePlugin()
        with mock.patch.object(SelfUpdatePlugin, "_read_state", return_value={}), \
             mock.patch.object(SelfUpdatePlugin, "_clear_state"):
            asyncio.run(p.startup(ctx))
        with mock.patch.object(SelfUpdatePlugin, "_pending",
                               return_value=(["abc1234 new"], "aaa", "bbb")), \
             mock.patch.object(SelfUpdatePlugin, "_spawn"), \
             mock.patch.object(SelfUpdatePlugin, "_notified_sha", return_value="bbb"), \
             mock.patch.object(SelfUpdatePlugin, "_mark_notified"):
            asyncio.run(self._job(ctx, p)())
        self.assertEqual(ctx.sent, [])

    def test_daily_job_survives_a_broken_git(self):
        ctx = _Ctx()
        p = SelfUpdatePlugin()
        with mock.patch.object(SelfUpdatePlugin, "_read_state", return_value={}), \
             mock.patch.object(SelfUpdatePlugin, "_clear_state"):
            asyncio.run(p.startup(ctx))
        with mock.patch.object(SelfUpdatePlugin, "_pending",
                               side_effect=RuntimeError("git exploded")):
            asyncio.run(self._job(ctx, p)())   # must not raise into the scheduler
        self.assertEqual(ctx.sent, [])
