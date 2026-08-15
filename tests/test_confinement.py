"""Read confinement + egress rules for the live `claude -p` backend.

Background (docs/blue-team.md, Phase 3 item 3): `brain._cc` used to run every
tool loop with `cwd=$HOME` while allowlisting a BARE `Read`. Empirically that
reads any path on the box — `~/.ssh`, `~/ymir/config.json` (the web token),
`~/Library/Messages/chat.db`. The denylist that would have stopped it
(`plugins/chat.py`) only ever ran on the dead API backend.

The boundary now has three parts, all built by `capabilities.plan_call`:
  * a narrow cwd outside both `$HOME` and the repo;
  * read tools removed from the bare auto-approve list and re-granted SCOPED to
    roots derived from `autonomy.file_read_roots`;
  * `--settings` deny rules over the crown jewels and the SSRF hosts.

These tests pin the policy (what is reachable, what is not) and the argv the
brain actually builds. The CLI-side semantics they rely on were verified against
the installed binary with five `claude -p` probes — see docs/blue-team.md.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_confinement -v
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ymir import capabilities as C, provider_health
from ymir.brain import _AGENT_DENY, Brain
from ymir.config import DATA, ROOT, WORK, Config

HOME = os.path.realpath(os.path.expanduser("~"))


def _cfg(roots=None, egress=None) -> Config:
    extras: dict = {}
    if roots is not None:
        extras["autonomy"] = {"file_read_roots": list(roots)}
    if egress is not None:
        extras["egress"] = {"webfetch_domains": list(egress)}
    return dataclasses.replace(Config(), extras=extras)


class RootPolicyTest(unittest.TestCase):
    def setUp(self):
        C.reset_cache()

    tearDown = setUp

    def test_home_is_never_granted_whole(self):
        # The live config says `["~", <iCloud>]`. "~" contains every crown
        # jewel, so it must expand to content folders — never to $HOME itself.
        conf = C.read_confinement(_cfg(["~"]))
        self.assertNotIn(HOME, conf.roots)
        for root in conf.roots:
            self.assertNotEqual(os.path.realpath(root), HOME)

    def test_home_expansion_keeps_the_content_folders(self):
        conf = C.read_confinement(_cfg(["~"]))
        docs = os.path.join(HOME, "Documents")
        if os.path.isdir(docs):
            self.assertIn(docs, conf.roots)

    def test_crown_jewels_are_never_roots(self):
        conf = C.read_confinement(_cfg(["~", "~/.ssh", "~/.aws"]))
        for root in conf.roots:
            self.assertFalse(root.startswith(os.path.join(HOME, ".ssh")))
            self.assertFalse(root.startswith(os.path.join(HOME, ".aws")))

    def test_roots_outside_home_are_refused(self):
        conf = C.read_confinement(_cfg(["/etc", "/", "/Library"]))
        for bad in ("/etc", "/Library"):
            self.assertNotIn(bad, conf.roots)

    def test_a_coarse_non_home_root_is_refused_not_reinterpreted(self):
        # ROOT holds config.json (web token) and data/ (memory.db), so granting
        # the repo wholesale is refused rather than silently narrowed.
        conf = C.read_confinement(_cfg([str(ROOT)]))
        self.assertNotIn(os.path.realpath(str(ROOT)), conf.roots)

    def test_workflow_roots_survive(self):
        # The three things his plugins legitimately read must still be reachable:
        # the work sandbox, iCloud Drive, and iMessage attachments.
        icloud = os.path.join(HOME, "Library/Mobile Documents/com~apple~CloudDocs")
        conf = C.read_confinement(_cfg(["~", icloud]))
        # WORK, not ROOT/"work": YMIR_DATA_DIR relocates the state tree so the
        # suite cannot write the live checkout (scripts/test.sh), and the
        # confinement roots follow it.
        work = os.path.realpath(str(WORK))
        if os.path.isdir(work):
            self.assertIn(work, conf.roots)
        if os.path.isdir(icloud):
            self.assertIn(os.path.realpath(icloud), conf.roots)
        atts = os.path.join(HOME, "Library/Messages/Attachments")
        if os.path.isdir(atts):
            self.assertIn(atts, conf.roots)

    def test_attachments_are_reachable_but_the_message_db_is_not(self):
        conf = C.read_confinement(_cfg(["~"]))
        db = os.path.join(HOME, "Library/Messages/chat.db")
        self.assertTrue(any(db in rule for rule in conf.deny_rules))
        for root in conf.roots:
            self.assertNotEqual(root, os.path.join(HOME, "Library/Messages"))

    def test_deny_rules_cover_every_read_capable_tool(self):
        conf = C.read_confinement(_cfg(["~"]))
        ssh = os.path.join(HOME, ".ssh")
        for tool in C.SCOPED_READ_TOOLS:
            self.assertTrue(
                any(r.startswith(f"{tool}(") and ssh in r for r in conf.deny_rules),
                f"{tool} has no deny rule for ~/.ssh — a Read deny does not bind Grep",
            )

    def test_ymirs_own_secrets_are_denied(self):
        conf = C.read_confinement(_cfg(["~"]))
        joined = "\n".join(conf.deny_rules)
        self.assertIn(os.path.realpath(str(ROOT / "config.json")), joined)
        self.assertIn(os.path.realpath(str(DATA)), joined)

    def test_cwd_is_neither_home_nor_the_repo(self):
        conf = C.read_confinement(_cfg(["~"]))
        cwd = os.path.realpath(conf.cwd)
        self.assertNotEqual(cwd, HOME)
        self.assertFalse(cwd.startswith(os.path.realpath(str(ROOT)) + os.sep))

    def test_confinement_never_raises(self):
        class Broken:
            @property
            def extras(self):
                raise RuntimeError("boom")

        conf = C.read_confinement(Broken())
        self.assertTrue(conf.cwd)
        self.assertNotIn(HOME, conf.roots)


class CallPlanTest(unittest.TestCase):
    def setUp(self):
        C.reset_cache()

    tearDown = setUp

    def _plan(self, tools, who="chat", **kw):
        return C.plan_call(tools, _cfg(["~"], **kw), C.Principal(who))

    def test_read_is_never_bare_in_the_allowlist(self):
        # A bare `Read` allow rule auto-approves every path on the box. Verified
        # empirically; this is the assertion that keeps it from coming back.
        plan = self._plan(["Read", "Glob", "Grep", "WebSearch"])
        self.assertNotIn("Read", plan.allowed)
        self.assertNotIn("Glob", plan.allowed)
        self.assertNotIn("Grep", plan.allowed)
        self.assertIn("WebSearch", plan.allowed)

    def test_read_is_re_granted_scoped_to_each_root(self):
        plan = self._plan(["Read"])
        allow = json.loads(plan.settings)["permissions"]["allow"]
        self.assertTrue(allow, "Read must be re-granted, scoped — not dropped")
        for rule in allow:
            self.assertTrue(rule.startswith("Read(//"))
            self.assertTrue(rule.endswith("/**)"))
        docs = os.path.join(HOME, "Documents")
        if os.path.isdir(docs):
            self.assertIn(f"Read(//{docs.lstrip('/')}/**)", allow)

    def test_a_principal_without_private_data_loses_the_read_tools_entirely(self):
        # Bare deny removes the tool from the model's context — stronger than
        # merely leaving it un-allowlisted.
        plan = self._plan(["WebSearch", "WebFetch"], who="worldbrief")
        deny = json.loads(plan.settings)["permissions"]["deny"]
        for tool in C.SCOPED_READ_TOOLS:
            self.assertIn(tool, deny)
        self.assertNotIn("WebFetch", deny)

    def test_a_principal_without_network_denies_webfetch_in_settings_too(self):
        plan = self._plan(["Read", "WebSearch"], who="chat")
        deny = json.loads(plan.settings)["permissions"]["deny"]
        self.assertIn("WebFetch", deny)

    def test_ssrf_hosts_are_denied_on_every_call(self):
        # chat.py's _host_is_blocked intent, ported onto the live path: an
        # injected page cannot make the loop pivot to Ymir's own API or to a
        # cloud metadata endpoint.
        plan = self._plan(["WebSearch", "WebFetch"], who="markets")
        deny = json.loads(plan.settings)["permissions"]["deny"]
        for host in ("127.0.0.1", "localhost", "169.254.169.254"):
            self.assertIn(f"WebFetch(domain:{host})", deny)

    def test_egress_allowlist_scopes_webfetch_when_configured(self):
        # Off by default (a fixed domain list would break the briefs), but the
        # mechanism is real: with domains configured, WebFetch is granted only
        # for those hosts and every other host falls through to manual = denied.
        plan = C.plan_call(
            ["WebSearch", "WebFetch"],
            _cfg(["~"], egress=["reuters.com", "apnews.com"]),
            C.Principal("worldbrief"),
        )
        self.assertNotIn("WebFetch", plan.allowed)
        allow = json.loads(plan.settings)["permissions"]["allow"]
        self.assertIn("WebFetch(domain:reuters.com)", allow)
        self.assertIn("WebFetch(domain:apnews.com)", allow)

    def test_settings_is_valid_json(self):
        for who in ("chat", "worldbrief", "inbox", "facts"):
            plan = self._plan(["Read", "WebSearch", "WebFetch"], who=who)
            json.loads(plan.settings)   # raises if malformed

    def test_mail_principal_keeps_its_mcp_tools(self):
        plan = self._plan(["mcp__claude_ai_Gmail__get_thread"], who="inbox")
        self.assertIn("mcp__claude_ai_Gmail__get_thread", plan.allowed)
        deny = json.loads(plan.settings)["permissions"]["deny"]
        self.assertNotIn("mcp__*", deny)

    def test_non_mail_principal_denies_mcp_wholesale(self):
        plan = self._plan(["Read"], who="chat")
        deny = json.loads(plan.settings)["permissions"]["deny"]
        self.assertIn("mcp__*", deny)

    def test_plan_never_raises(self):
        plan = C.plan_call(["Read"], object(), C.Principal("chat"))
        self.assertIsInstance(plan.allowed, tuple)


class BrainArgvTest(unittest.TestCase):
    """What `brain._cc` actually hands the CLI."""

    def setUp(self):
        C.reset_cache()
        self._provider_tmp = tempfile.TemporaryDirectory()
        provider_health.reset_for_tests(
            Path(self._provider_tmp.name) / "provider-health.json"
        )

    def tearDown(self):
        C.reset_cache()
        provider_health.reset_for_tests()
        self._provider_tmp.cleanup()

    def _run(self, coro_factory):
        seen: dict = {}

        class _Proc:
            returncode = 0

            async def communicate(self):
                return (json.dumps({"result": "ok"}).encode(), b"")

        async def fake_exec(*cmd, **kw):
            seen["cmd"] = list(cmd)
            seen["cwd"] = kw.get("cwd")
            return _Proc()

        with mock.patch("ymir.brain._find_claude", return_value="/bin/true"), \
             mock.patch("asyncio.create_subprocess_exec", fake_exec):
            asyncio.run(coro_factory())
        return seen

    def _flag(self, cmd, name):
        return cmd[cmd.index(name) + 1] if name in cmd else None

    def test_cc_does_not_run_in_home(self):
        b = Brain(_cfg(["~"]))
        seen = self._run(lambda: b.chat("hi"))
        self.assertNotEqual(os.path.realpath(seen["cwd"]), HOME)

    def test_cc_passes_add_dir_and_settings(self):
        b = Brain(_cfg(["~"]))
        seen = self._run(lambda: b.chat("hi"))
        cmd = seen["cmd"]
        self.assertIn("--add-dir", cmd)
        self.assertIn("--settings", cmd)
        json.loads(self._flag(cmd, "--settings"))

    def test_cc_keeps_the_existing_lock_flags(self):
        # The manifest is ADDITIVE. permission-mode manual and the deny list are
        # untouched — the composition the whole design rests on.
        b = Brain(_cfg(["~"]))
        seen = self._run(lambda: b.chat("hi"))
        cmd = seen["cmd"]
        self.assertEqual(self._flag(cmd, "--permission-mode"), "manual")
        self.assertEqual(self._flag(cmd, "--disallowedTools"), _AGENT_DENY)

    def test_cc_preserves_oauth_while_ignoring_ambient_customizations(self):
        b = Brain(_cfg(["~"]))
        seen = self._run(lambda: b.chat("hi"))
        cmd = seen["cmd"]
        # `--bare` disables OAuth/keychain auth, so it is incompatible with
        # Ymir's Anthropic Max-plan backend. Safe mode keeps auth but disables
        # CLAUDE.md, plugins, hooks, skills, and MCP for an ordinary call.
        self.assertNotIn("--bare", cmd)
        self.assertIn("--safe-mode", cmd)
        self.assertIn("--strict-mcp-config", cmd)
        self.assertIn("--disable-slash-commands", cmd)
        self.assertIn("--no-session-persistence", cmd)

    def test_mail_call_uses_connector_compatible_isolated_profile(self):
        b = Brain(_cfg(["~"]))

        async def go():
            with C.principal_scope("inbox"):
                await b.agent(
                    "read the inbox",
                    tools=["mcp__claude_ai_Gmail__search_threads"],
                )

        seen = self._run(go)
        cmd = seen["cmd"]
        # Safe mode would remove the claude.ai Gmail connector. The connector
        # profile instead rejects all filesystem settings while keeping the
        # account connector and the capability-scoped MCP allowlist.
        self.assertNotIn("--bare", cmd)
        self.assertNotIn("--safe-mode", cmd)
        self.assertEqual(self._flag(cmd, "--setting-sources"), "")
        self.assertNotIn("--strict-mcp-config", cmd)
        self.assertIn("--disable-slash-commands", cmd)
        self.assertIn("--no-session-persistence", cmd)
        allowed = self._flag(cmd, "--allowedTools") or ""
        self.assertEqual(
            allowed,
            "mcp__claude_ai_Gmail__search_threads",
        )

    def test_chat_never_allowlists_a_bare_read(self):
        b = Brain(_cfg(["~"]))
        seen = self._run(lambda: b.chat("read my notes"))
        allowed = (self._flag(seen["cmd"], "--allowedTools") or "").split(",")
        self.assertNotIn("Read", allowed)
        self.assertIn("WebSearch", allowed)
        allow_rules = json.loads(self._flag(seen["cmd"], "--settings"))["permissions"]["allow"]
        self.assertTrue(any(r.startswith("Read(//") for r in allow_rules))

    def test_add_dir_entries_are_separate_argv_elements(self):
        # A root with a space (iCloud Drive) must survive; `--allowedTools`
        # splits on spaces, `--add-dir` does not.
        b = Brain(_cfg(["~", os.path.join(HOME, "Library/Mobile Documents/com~apple~CloudDocs")]))
        seen = self._run(lambda: b.chat("hi"))
        cmd = seen["cmd"]
        i = cmd.index("--add-dir")
        dirs = []
        for arg in cmd[i + 1:]:
            if arg.startswith("--"):
                break
            dirs.append(arg)
        self.assertTrue(dirs)
        for d in dirs:
            self.assertTrue(os.path.isabs(d))

    def test_undeclared_network_never_reaches_the_command_line(self):
        # End-to-end: a plugin that did not declare `network` passes WebFetch
        # explicitly and the CLI never sees it in --allowedTools, while
        # --disallowedTools does deny it.
        b = Brain(_cfg(["~"]))

        async def go():
            with C.principal_scope("studio"):
                await b.agent("x", tools=["Read", "WebFetch"])

        seen = self._run(go)
        cmd = seen["cmd"]
        allowed = self._flag(cmd, "--allowedTools") or ""
        self.assertNotIn("WebFetch", allowed)
        self.assertIn("WebFetch", self._flag(cmd, "--disallowedTools") or "")


if __name__ == "__main__":
    unittest.main()
