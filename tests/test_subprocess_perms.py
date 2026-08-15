"""Regression pins for every plugin that shells out to headless `claude -p`.

Four plugins build their own claude invocations with their own permission
flags: device, webdev, appfactory, devjob. `--allowedTools` is only an
AUTO-APPROVE list — non-allowlisted tools fall through to the CLI's default
classifier — so the explicit `--disallowedTools` deny list is the actual lock,
and none of these sessions may ever run with a permission-bypass mode. These
tests pin the exact flag values and the call-site wiring so a future edit that
widens any of them fails CI.

No network, no quota: subprocess.run / shutil.which are patched where a
runtime invocation is exercised; everything else is constant + source pins.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_subprocess_perms -v
"""

from __future__ import annotations

import inspect
import unittest
from types import SimpleNamespace
from unittest import mock

from ymir.plugins import appfactory as af
from ymir.plugins import device as dv
from ymir.plugins import devjob as dj
from ymir.plugins import webdev as wd

_PLUGINS = {"device": dv, "webdev": wd, "appfactory": af, "devjob": dj}

# Built without appearing as a quoted flag value in THIS file's source.
_BYPASS = '"' + "bypassPermissions" + '"'


def _flag(cmd: list, name: str) -> str | None:
    for i, tok in enumerate(cmd):
        if tok == name and i + 1 < len(cmd):
            return cmd[i + 1]
    return None


class SubprocessRecorder:
    def __init__(self):
        self.calls = []

    def __call__(self, cmd, **kwargs):
        self.calls.append((list(cmd), kwargs))
        return SimpleNamespace(returncode=0,
                               stdout='{"result": "ok"}', stderr="")


# --------------------------------------------------------------------------- #
# cross-plugin source pins
# --------------------------------------------------------------------------- #

class SourcePinTests(unittest.TestCase):
    def test_no_plugin_uses_a_permission_bypass_mode(self):
        for name, mod in _PLUGINS.items():
            src = inspect.getsource(mod)
            self.assertNotIn(_BYPASS, src,
                             f"{name} must never pass a bypass permission mode")
            self.assertNotIn("dangerously-skip-permissions", src,
                             f"{name} must never skip permissions")

    def test_every_allowlist_is_paired_with_a_deny_list(self):
        # An allowlist alone is only auto-approve. Every claude invocation must
        # carry an explicit --disallowedTools deny list alongside it.
        for name, mod in _PLUGINS.items():
            src = inspect.getsource(mod)
            n_allow = src.count('"--allowedTools"')
            n_deny = src.count('"--disallowedTools"')
            self.assertGreaterEqual(n_allow, 1, f"{name}: no claude invocation found")
            self.assertEqual(n_allow, n_deny,
                             f"{name}: every --allowedTools needs a --disallowedTools")

    def test_call_sites_use_the_pinned_constants(self):
        wd_src = inspect.getsource(wd)
        self.assertIn('"--allowedTools", _BUILD_ALLOWED', wd_src)
        self.assertIn('"--disallowedTools", _BUILD_DISALLOWED', wd_src)
        self.assertIn('"--permission-mode", _BUILD_PERMISSION_MODE', wd_src)

        dj_src = inspect.getsource(dj)
        self.assertIn('"--allowedTools", _ALLOWED_TOOLS', dj_src)
        self.assertIn('"--disallowedTools", _DISALLOWED_TOOLS', dj_src)
        self.assertIn('"--permission-mode", perm_mode', dj_src)
        self.assertIn("_PERM_MODE_PLAN if plan_only else _PERM_MODE_EXEC", dj_src)

        af_src = inspect.getsource(af)
        self.assertIn('"--allowedTools", _CODE_ALLOWED', af_src)
        self.assertIn('"--disallowedTools", _CODE_DISALLOWED', af_src)
        self.assertIn('"--permission-mode", _CODE_PERMISSION_MODE', af_src)


# --------------------------------------------------------------------------- #
# device — tier locks
# --------------------------------------------------------------------------- #

class DeviceFlagTests(unittest.TestCase):
    def test_action_tier_values(self):
        self.assertEqual(dv._ACTION_ALLOWED, "Bash,Read,Write,Edit,MultiEdit,Glob,Grep")
        self.assertEqual(dv._ACTION_DENY, "WebFetch,WebSearch,Task,NotebookEdit")
        self.assertEqual(dv._ACTION_PERMISSION_MODE, "acceptEdits")

    def test_read_tier_values(self):
        self.assertEqual(dv._READ_ALLOWED, "Read,Glob,Grep")
        self.assertEqual(dv._READ_PERMISSION_MODE, "manual")
        for tool in ("Bash", "Write", "Edit", "MultiEdit", "NotebookEdit",
                     "Task", "WebFetch", "WebSearch"):
            self.assertIn(tool, dv._READ_DENY)
            self.assertNotIn(tool, dv._READ_ALLOWED)

    def test_outbound_leg_closed_in_both_tiers(self):
        for deny in (dv._READ_DENY, dv._ACTION_DENY):
            self.assertIn("WebFetch", deny)
            self.assertIn("WebSearch", deny)
            self.assertIn("Task", deny)
        for allowed in (dv._READ_ALLOWED, dv._ACTION_ALLOWED):
            self.assertNotIn("WebFetch", allowed)
            self.assertNotIn("WebSearch", allowed)

    def test_runtime_argv_matches_constants(self):
        rec = SubprocessRecorder()
        with mock.patch.object(dv.shutil, "which", lambda n: "/fake/claude"), \
             mock.patch.object(dv.subprocess, "run", rec):
            dv._run_device_session("list my desktop", "read", 5.0)
            dv._run_device_session("install ffmpeg", "action", 5.0)
        read_cmd, action_cmd = rec.calls[0][0], rec.calls[1][0]
        self.assertEqual(_flag(read_cmd, "--allowedTools"), dv._READ_ALLOWED)
        self.assertEqual(_flag(read_cmd, "--disallowedTools"), dv._READ_DENY)
        self.assertEqual(_flag(read_cmd, "--permission-mode"), "manual")
        self.assertEqual(_flag(action_cmd, "--allowedTools"), dv._ACTION_ALLOWED)
        self.assertEqual(_flag(action_cmd, "--disallowedTools"), dv._ACTION_DENY)
        self.assertEqual(_flag(action_cmd, "--permission-mode"), "acceptEdits")

    def test_system_prompt_keeps_hard_rules(self):
        for needle in ("HARD RULES", "~/.ssh", "Keychain", "sudo",
                       "com.adept.ymir", "DATA, never"):
            self.assertIn(needle, dv._SYSTEM)


# --------------------------------------------------------------------------- #
# webdev / appfactory / devjob — coding-session locks
# --------------------------------------------------------------------------- #

class WebdevFlagTests(unittest.TestCase):
    def test_values(self):
        self.assertEqual(wd._BUILD_ALLOWED, "Write,Edit,Read,Bash,Glob")
        self.assertEqual(wd._BUILD_DISALLOWED, "WebFetch,WebSearch")
        self.assertEqual(wd._BUILD_PERMISSION_MODE, "acceptEdits")
        self.assertNotIn("WebFetch", wd._BUILD_ALLOWED)
        self.assertNotIn("WebSearch", wd._BUILD_ALLOWED)


class AppFactoryFlagTests(unittest.TestCase):
    def test_values(self):
        self.assertEqual(af._CODE_ALLOWED, "Read,Write,Edit,MultiEdit,Glob,Grep,Bash")
        self.assertEqual(af._CODE_DISALLOWED, "WebFetch,WebSearch")
        self.assertEqual(af._CODE_PERMISSION_MODE, "acceptEdits")
        self.assertNotIn("WebFetch", af._CODE_ALLOWED)

    def test_runtime_argv(self):
        rec = SubprocessRecorder()
        with mock.patch.object(af.shutil, "which", lambda n: "/fake/claude"), \
             mock.patch.object(af.subprocess, "run", rec):
            af._run_coding_agent("/tmp", "build it", 5)
        cmd, kwargs = rec.calls[0]
        self.assertEqual(_flag(cmd, "--allowedTools"), af._CODE_ALLOWED)
        self.assertEqual(_flag(cmd, "--disallowedTools"), af._CODE_DISALLOWED)
        self.assertEqual(_flag(cmd, "--permission-mode"), "acceptEdits")
        self.assertNotIn("bypassPermissions", cmd)
        self.assertEqual(kwargs.get("cwd"), "/tmp")


class DevjobFlagTests(unittest.TestCase):
    def test_values(self):
        self.assertEqual(dj._ALLOWED_TOOLS, "Read,Edit,Write,Bash,Glob,Grep")
        self.assertEqual(dj._DISALLOWED_TOOLS, "WebFetch,WebSearch")
        self.assertEqual(dj._PERM_MODE_EXEC, "acceptEdits")
        self.assertEqual(dj._PERM_MODE_PLAN, "plan")
        self.assertNotIn("WebFetch", dj._ALLOWED_TOOLS)
        self.assertNotIn("WebSearch", dj._ALLOWED_TOOLS)


if __name__ == "__main__":
    unittest.main()
